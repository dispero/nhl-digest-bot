import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from .domain import Article, HISTORY_WINDOW, NEWS_WINDOW, iso, parse_date
from .net import ServiceError, request
from .sources import RU, canonical, clean


log = logging.getLogger(__name__)
MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = "янв фев мар апр май июн июл авг сен окт ноя дек".split()
NEWS_URL = "https://www.sports.ru/hockey/tournament/nhl/news/"
EXPRESS = "https://www.sport-express.ru/hockey/nhl/materials/"
CHAMPIONAT = "https://www.championat.com/news/hockey/_nhl/"
CHAMPIONAT_RSS = "https://www.championat.com/rss/news/hockey/"
PUBLISHERS = ("sports.ru", "sport-express.ru", "championat.com")
ARTICLE_PATHS = {
    "sports.ru": r"/hockey/\d+[^/]*\.html",
    "sport-express.ru": r"/hockey/nhl/(?:news|articles|reviews|videoreports)/[^/]+-\d+/",
    "championat.com": r"/hockey/(?:news|article)-[^/]+\.html",
}


def article_url(domain, base, href):
    url = canonical(urljoin(base, href or ""))
    parts = urlsplit(url)
    if (parts.scheme == "https" and parts.netloc in {domain, "www." + domain}
            and re.fullmatch(ARTICLE_PATHS[domain], parts.path)):
        return "https://www." + domain + parts.path
    return ""


def dated(text, reference):
    match = re.fullmatch(r"(?:(\d{1,2})\s+([а-яё.]+)(?:\s+(\d{4}))?\s*)?(\d{1,2}):(\d{2})", text.lower())
    if not match:
        raise ValueError("unrecognized publication date")
    day, month, year, hour, minute = match.groups()
    reference = reference.astimezone(MOSCOW)
    if month:
        month = 5 if month == "мая" else MONTHS.index(month[:3]) + 1
        year = int(year) if year else reference.year - (month > reference.month)
        reference = datetime(year, month, int(day), tzinfo=MOSCOW)
    return reference.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)


class NewsList(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.published = None
        self.link = None
        self.description = ""
        self.title_parts = []
        self.entries = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "p" and "one_news" in classes:
            self.published = attrs.get("data-news-dtime")
        if tag == "a" and self.published and "short-text" in classes:
            self.link = canonical(urljoin(NEWS_URL, attrs.get("href") or ""))
            self.description = " ".join((attrs.get("title") or "").split())
            self.title_parts = []

    def handle_data(self, data):
        if self.link:
            self.title_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            link, self.link = self.link, None
            title = " ".join("".join(self.title_parts).split())
            u = urlsplit(link)
            if u.scheme != "https" or u.hostname != "www.sports.ru" or not u.path.startswith("/hockey/") or not u.path.endswith(".html") or not title:
                return
            try:
                published = datetime.fromisoformat(self.published)
            except (TypeError, ValueError):
                return
            if published.tzinfo is not None:
                self.entries.setdefault(link, (title, self.description, published))
        if tag == "p":
            self.published = None
            self.link = None


class ArchiveList(HTMLParser):
    def __init__(self, domain, at):
        super().__init__()
        self.domain = domain
        self.at = at
        self.day = ""
        self.clock = ""
        self.field = ""
        self.end_tag = ""
        self.parts = []
        self.url = ""
        self.entries = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if "news-items__head" in classes:
            self.capture("day", tag)
        elif "news-item__time" in classes or "se-news-list-page__item-date" in classes:
            self.capture("clock", tag)
        elif tag == "a" and self.clock:
            href = attrs.get("href") or ""
            if "#" in href:
                return
            if self.domain == "championat.com" and ("news-item__title" not in classes or not self.day):
                return
            base = EXPRESS if self.domain == "sport-express.ru" else CHAMPIONAT
            self.url = article_url(self.domain, base, href)
            if self.url:
                self.capture("title", tag)

    def capture(self, field, tag):
        self.field, self.end_tag, self.parts = field, tag, []

    def handle_data(self, data):
        if self.field:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if not self.field or tag != self.end_tag:
            return
        text = " ".join("".join(self.parts).split())
        field, self.field = self.field, ""
        if field == "day":
            self.day = text
            self.clock = ""
        elif field == "clock":
            self.clock = text
        else:
            clock, self.clock = self.clock, ""
            try:
                published = dated(f"{self.day} {clock}".strip(), self.at)
            except ValueError:
                return
            if text:
                self.entries.setdefault(self.url, (text, "", published))


def normalize_name(name):
    words = re.findall(r"[^\W\d_]+", name.casefold().replace("ё", "е"))
    return " ".join(w for w in words if w not in {"хк", "hc"})


def team_tags(labels, teams):
    names = {code: {normalize_name(name)} for code, name in RU.items()}
    names["NYR"].add("нью йорк рейнджерс")
    names["NYI"].add("нью йорк айлендерс")
    for team in teams:
        names.setdefault(team.code, set()).update(normalize_name(a) for a in team.aliases if a)
    return tuple(sorted({
        "nhl:" + code
        for href, label in labels
        for name in (normalize_name(label), normalize_name(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1]) if "/club/" in href else "")
        for code, aliases in names.items()
        if any(alias and (name == alias or name.startswith(alias + " ")) for alias in aliases)
    }))


TAG_CLASSES = {
    "sports.ru": "tags-list-item__link",
    "sport-express.ru": "se-tag",
    "championat.com": "tags__item",
}


class PublisherTags(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.source = source
        self.active = None
        self.labels = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag != "a" or TAG_CLASSES[self.source] not in (attrs.get("class") or "").split():
            return
        href = attrs.get("href") or ""
        path = urlsplit(href).path
        prefix = {"sports.ru": "/hockey/club/", "sport-express.ru": "/tag/", "championat.com": "/tags/"}[self.source]
        if path.startswith(prefix):
            self.active = href, [attrs["title"]] if attrs.get("title") else []

    def handle_data(self, data):
        if self.active is not None:
            self.active[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.active is not None:
            href, parts = self.active
            self.labels.append((href, " ".join(parts)))
            self.active = None


def inspect_article(article, teams):
    html = request(article.url, article.source, raw=True, timeout=9, direct=True).decode("utf-8", "replace")
    if article.source == "championat.com" and "/static/auth/_script.js" in html:
        raise ServiceError(article.source, "сайт вернул страницу входа")
    metadata, text, tags = Metadata(), ArticleText(), PublisherTags(article.source)
    for parser in (metadata, text, tags):
        parser.feed(html)
        parser.close()
    schema = next(article_schema(metadata.json_docs), {})
    description = clean(metadata.meta.get("og:description") or schema.get("description")
                        or metadata.meta.get("description") or article.description)[:700]
    body = schema.get("articleBody")
    if not isinstance(body, str) or not body:
        body = text.text()
    return replace(article, description=description, body=clean(body)[:4500],
                   teams=team_tags(tags.labels, teams) or article.teams, inspected=True)


def list_url(domain, page):
    if domain == "championat.com":
        return f"{CHAMPIONAT}{page}.html"
    base = NEWS_URL if domain == "sports.ru" else EXPRESS
    return base if page == 1 else f"{base}page{page}/"


def championat_rss(at):
    domain = "championat.com"
    raw = request(CHAMPIONAT_RSS, domain, raw=True, timeout=12, direct=True)
    entries = ElementTree.fromstring(raw).findall("./channel/item")
    if not entries:
        raise ServiceError(domain, "публичная RSS не содержит публикаций")
    cutoff = at - HISTORY_WINDOW
    articles = {}
    dates = []
    for item in entries:
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
        except ValueError:
            continue
        if published.tzinfo is None:
            continue
        dates.append(published)
        categories = [clean(node.text or "") for node in item.findall("category")]
        if "НХЛ" not in categories or not cutoff <= published <= at:
            continue
        url = article_url(domain, CHAMPIONAT_RSS, item.findtext("link", ""))
        title = clean(item.findtext("title", ""))
        if url and title:
            key = "feed:" + hashlib.sha256(url.encode()).hexdigest()[:24]
            articles.setdefault(key, Article(key, title[:300], url, iso(published),
                                             clean(item.findtext("description", ""))[:700], domain,
                                             teams=team_tags([("", label) for label in categories], ())))
    warning = f"{domain}: история загружена частично из RSS." if not dates or min(dates) > cutoff else ""
    return list(articles.values()), warning


def listing(domain, at):
    articles = {}
    cutoff = at - HISTORY_WINDOW
    warning = ""
    for page in range(1, 21):
        try:
            html = request(list_url(domain, page), domain, raw=True, timeout=12,
                           direct=True).decode("utf-8", "replace")
            parser = NewsList() if domain == "sports.ru" else ArchiveList(domain, at)
            parser.feed(html)
            parser.close()
            entries = parser.entries
            if not entries:
                raise ServiceError(domain, "публикации с датами не найдены")
        except (ServiceError, ValueError) as exc:
            log.warning("%s, страница %d: %s", domain, page, exc)
            if domain == "championat.com" and not articles:
                try:
                    return championat_rss(at)
                except (ServiceError, ElementTree.ParseError) as rss_error:
                    log.warning("%s, RSS: %s", domain, rss_error)
            warning = f"{domain}: {'история загружена частично' if articles else 'лента недоступна'}."
            break
        for href, (title, description, published) in entries.items():
            url = article_url(domain, list_url(domain, page), href)
            if url and cutoff <= published <= at:
                key = "feed:" + hashlib.sha256(url.encode()).hexdigest()[:24]
                articles.setdefault(key, Article(key, clean(title)[:300], url, iso(published),
                                                 clean(description)[:700], domain))
        if min(entry[2] for entry in entries.values()) <= cutoff:
            break
    else:
        warning = f"{domain}: история загружена частично."
    log.info("%s: %d статей за последние 72 часа", domain, len(articles))
    return list(articles.values()), warning


class PublisherFeeds:
    def collect(self, at, teams, cached):
        with ThreadPoolExecutor(max_workers=3) as pool:
            lists = list(pool.map(lambda domain: listing(domain, at), PUBLISHERS))
        articles = [a for rows, _ in lists for a in rows if a.id not in cached]
        eligible = {a.id: a for a in (*cached.values(), *articles)
                    if a.published >= iso(at - NEWS_WINDOW) and not a.inspected}
        def enrich(article):
            try:
                return inspect_article(article, teams)
            except (ServiceError, ValueError) as exc:
                log.info("%s: подробности статьи недоступны (%s)", article.id, exc)
                return article
        with ThreadPoolExecutor(max_workers=12) as pool:
            inspected = list(pool.map(enrich, eligible.values()))
        updated = {a.id: a for a in articles}
        updated.update((a.id, a) for a in inspected)
        return list(updated.values()), [warning for _, warning in lists if warning]



class Metadata(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta={}
        self.in_json=False
        self.json_chunks=[]
        self.json_docs=[]

    def handle_starttag(self,tag,attrs):
        x=dict(attrs)
        if tag=="meta":
            key=(x.get("property") or x.get("name") or x.get("itemprop") or "").lower()
            if key and x.get("content"):
                self.meta.setdefault(key,x["content"])
        if tag=="script" and x.get("type","").lower()=="application/ld+json":
            self.in_json=True
            self.json_chunks=[]

    def handle_endtag(self,tag):
        if tag=="script" and self.in_json:
            self.in_json=False
            try:
                self.json_docs.append(json.loads("".join(self.json_chunks)))
            except ValueError:
                pass

    def handle_data(self,data):
        if self.in_json:
            self.json_chunks.append(data)

def article_schema(nodes):
    for node in nodes:
        if isinstance(node,list):
            yield from article_schema(node)
        elif isinstance(node,dict):
            kind=node.get("@type",[])
            if isinstance(kind,str):
                kind=[kind]
            if isinstance(kind,list) and any(isinstance(k,str) and k.endswith(("Article","BlogPosting")) for k in kind):
                yield node
            graph=node.get("@graph",[])
            if isinstance(graph,list):
                yield from article_schema(graph)

class ArticleText(HTMLParser):
    """Собирает абзацы из семантической разметки статьи."""

    void_tags={"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    excluded_tags={"aside","footer","form","header","nav","noscript","script","style","template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack=[]
        self.paragraphs=[]
        self.explicit_paragraphs=[]

    def handle_starttag(self,tag,attrs):
        if tag in self.void_tags:
            return
        _,section,paragraph=self.stack[-1] if self.stack else (None,0,None)
        attributes=dict(attrs)
        if tag in self.excluded_tags or "hidden" in attributes or attributes.get("aria-hidden")=="true":
            section=-1
        elif section>=0:
            classes = (attributes.get("class") or "").split()
            if ("articleBody" in (attributes.get("itemprop") or "").split()
                    or "se-material-page__content" in classes):
                section=2
            elif tag=="article" and section==0:
                section=1
        if tag=="p" and section>0:
            paragraph=[]
            target=self.explicit_paragraphs if section==2 else self.paragraphs
            target.append(paragraph)
        self.stack.append((tag,section,paragraph))

    def handle_endtag(self,tag):
        for index in range(len(self.stack)-1,-1,-1):
            if self.stack[index][0]==tag:
                del self.stack[index:]
                return

    def handle_data(self,data):
        if self.stack:
            _,section,paragraph=self.stack[-1]
            if section>0 and paragraph is not None:
                paragraph.append(data)

    def text(self):
        for paragraphs in (self.explicit_paragraphs,self.paragraphs):
            values=[" ".join("".join(parts).split()) for parts in paragraphs]
            text="\n\n".join(filter(None,values))
            if text:
                return text
        return ""

