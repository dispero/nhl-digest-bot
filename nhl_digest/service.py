from dataclasses import replace
from datetime import timedelta
import logging
import re
from zoneinfo import ZoneInfo

from .domain import Article, Card, Decision, Team, Match, HISTORY_WINDOW, NEWS_WINDOW, RESULTS_WINDOW, iso, parse_date
from .feeds import PUBLISHERS
from .net import ServiceError
from .sources import NHL

log = logging.getLogger(__name__)


def player_key(name):
    return name.casefold().replace("ё", "е")


class Pipeline:
    def __init__(self, store, scores, feeds, editor):
        self.store = store
        self.scores = scores
        self.feeds = feeds
        self.editor = editor

    def refresh_matches(self, at, targets):
        warnings = []
        previous = {m.id: m for m in self.store.all(Match)}
        try:
            teams, matches = self.scores.collect(at)
            updated = []
            for match in matches:
                old = previous.get(match.id)
                if (old and old.status == match.status == "final" and match.goals is None
                        and (old.away_score, old.home_score) == (match.away_score, match.home_score)):
                    match = replace(match, goals=old.goals)
                updated.append(match)
            self.store.put([*teams, *updated])
            previous.update((m.id, m) for m in updated)
        except (ServiceError, KeyError, TypeError, ValueError) as exc:
            log.warning("Матчи: %s", exc)
            warnings.append("Матчи: источник недоступен, использованы сохранённые данные.")
        for match in previous.values():
            if (match.status != "final" or match.goals is not None
                    or not iso(at - RESULTS_WINDOW) <= match.start <= iso(at)
                    or (NHL.id not in targets and not targets.intersection((match.away, match.home)))):
                continue
            try:
                self.store.put([replace(match, goals=self.scores.collect_goals(match))])
            except (ServiceError, KeyError, TypeError, ValueError) as exc:
                log.warning("NHL API, протокол %s: %s", match.id, exc)
        return warnings

    def refresh(self, at, targets):
        warnings = self.refresh_matches(at, targets)
        self.store.expire_news(at)
        teams = self.store.all(Team)
        cached = {a.id: a for a in self.store.all(Article) if a.source in PUBLISHERS}
        articles, feed_warnings = self.feeds.collect(at, teams, cached)
        warnings.extend(feed_warnings)
        self.store.put(articles)
        cached.update((a.id, a) for a in articles)
        cutoff = iso(at - NEWS_WINDOW)
        covered = self.store.covered()
        fresh = sorted((a for a in cached.values() if cutoff <= a.published <= iso(at) and a.id not in covered),
                       key=lambda a: (a.published, a.id))
        known = [c for c in self.store.all(Card) if c.id.startswith("editor:")
                 and iso(at - HISTORY_WINDOW) <= c.published <= iso(at)]
        reasons = {}
        selected = []
        for offset in range(0, len(fresh), self.editor.batch_size):
            batch = fresh[offset:offset + self.editor.batch_size]
            try:
                selected.extend(self.editor.extract(batch, teams, at, reasons=reasons))
            except ServiceError as exc:
                log.warning("Извлечение и сверка фактов: %s", exc)
                for article in batch:
                    reasons[article.id] = Decision("needs_review", "verification_failed",
                                                   "Извлечение и сверка с источником не завершились.")
        if fresh:
            try:
                unresolved = set()
                duplicates = self.editor.deduplicate(selected, known, cached, cutoff=cutoff,
                                                     pending=unresolved) if selected else {}
                for card in selected:
                    if card.id in unresolved:
                        reasons[card.article_ids[0]] = Decision("needs_review", "deduplication_failed",
                                                                "Не получено решение по паре карточек.")
                selected = [card for card in selected if card.id not in unresolved]
            except ServiceError as exc:
                log.warning("Сверка дублей: %s", exc)
                for card in selected:
                    reasons[card.article_ids[0]] = Decision("needs_review", "deduplication_failed",
                                                            "Сверка дублей не завершилась.")
                selected, duplicates = [], {}
            self.store.save_editorial_result(selected, fresh, reasons=reasons, duplicates=duplicates, known=known)
            covered = self.store.covered()
            pending = sum(a.id not in covered for a in fresh)
            log.info("Итог: %d статей обработано, %d ожидают повторной проверки, %d фактов, %d дублей",
                     len(fresh) - pending, pending, sum(card.id not in duplicates for card in selected), len(duplicates))
            if pending:
                warnings.append(f"Часть статей ожидает повторной проверки ({pending}).")
        return warnings


def news_paragraphs(store, prefs, cutoff, end, *, editor=None):
    items = {a.id: a for a in store.all(Article) if a.source in PUBLISHERS}
    chains = {}
    league_view = NHL.id in prefs
    for card in sorted(store.all(Card), key=lambda c: (c.published, c.id)):
        if not card.id.startswith("editor:") or not cutoff <= card.published <= end or not card.summary.strip():
            continue
        if league_view and not card.league_wide:
            continue
        if not league_view and not card.league_wide and not prefs.intersection(card.teams):
            continue
        source = next((items[i] for i in card.article_ids if i in items
                       and cutoff <= items[i].published <= end), None)
        if source is not None:
            chains.setdefault(card.chain_key or card.id, []).append((card, source))
    grouped = {}
    for key, stages in sorted(chains.items(), key=lambda entry: entry[1][-1][0].published, reverse=True):
        if not league_view and not any(set(card.teams) & prefs for card, _ in stages):
            continue
        player = next((card.player for card, _ in reversed(stages) if card.player), None)
        group = ("player", player_key(player)) if player else ("chain", key)
        facts, links = grouped.setdefault(group, ([], {}))
        for card, _ in stages:
            description = " ".join(card.summary.split())
            if card.player:
                surname = player_key(card.player.split()[-1]).removesuffix("ь")
                if not re.search(rf"\b{re.escape(surname)}[а-я]{{0,3}}\b", player_key(description)):
                    description = f"{card.player} — {description[0].lower()}{description[1:]}"
            if description.rstrip('»”"')[-1:] not in ".!?…":
                description += "."
            facts.append({"id": card.id, "published": card.published, "description": description,
                          "evidence": card.evidence})
        links[stages[-1][1].url] = None
    groups = {number: facts for number, (facts, _) in enumerate(grouped.values(), 1) if len(facts) > 1}
    composed = {}
    if editor is not None and groups:
        try:
            composed = editor.compose(groups)
        except ServiceError as exc:
            log.warning("Оформление новостных абзацев: %s", exc)
    return [composed.get(number, " ".join(fact["description"] for fact in facts)) + "\n" + "\n".join(links)
            for number, (facts, links) in enumerate(grouped.values(), 1)]


def digest(store, user_id, at, competitions=(NHL,), warnings=(), *, targets=None, editor=None):
    zone = ZoneInfo(store.user(user_id)[0] if user_id is not None else "Europe/Moscow")
    names = {t.id: t.name for t in store.all(Team)}
    prefs = targets or (store.prefs(user_id) if user_id is not None else set()) or {NHL.id}
    selected_leagues = {c.id for c in competitions} & prefs
    start = iso(at)
    matches = [m for m in store.all(Match) if m.competition in selected_leagues or {m.away, m.home} & prefs]
    score_cutoff = iso(at - RESULTS_WINDOW)
    last = sorted((m for m in matches if m.status == "final" and score_cutoff <= m.start <= start),
                  key=lambda m: m.start, reverse=True)
    scheduled = sorted((m for m in matches if m.status == "scheduled" and m.start > start),
                       key=lambda m: (m.start, m.id))
    next_day_only = bool(selected_leagues) or len(prefs) > 5
    if next_day_only:
        cutoff = iso(at + timedelta(hours=24))
        upcoming = [m for m in scheduled if m.start <= cutoff]
        no_upcoming = "Нет запланированных матчей на ближайшие 24 часа."
    else:
        per_team = {1: 3, 2: 2}.get(len(prefs), 1)
        selected_ids = set()
        for team in prefs:
            team_matches = [m for m in scheduled if team in (m.away, m.home)]
            selected_ids.update(m.id for m in team_matches[:per_team])
        upcoming = [m for m in scheduled if m.id in selected_ids]
        no_upcoming = "Нет запланированных матчей."

    def fixture(match):
        left, right = names.get(match.away, match.away), names.get(match.home, match.home)
        score = f" {match.away_score}:{match.home_score}" if match.away_score is not None and match.home_score is not None else ""
        title = f"{left} — {right}{score}"
        if match.status != "final":
            when = parse_date(match.start).astimezone(zone).strftime("%d.%m %H:%M")
            return f"• {when}  {title}"
        if match.detail and score:
            title += f" ({match.detail})"
        lines = [f"**{title}**"]
        for goal in match.goals or ():
            minutes, seconds = goal.time.split(":")
            period = 4 if goal.period == "ОТ" else int(goal.period.split("-", 1)[0])
            if goal.period.endswith("-й ОТ"):
                period += 3
            elapsed = (period - 1) * 20 + int(minutes)
            assists = ", ".join(goal.assists)
            detail = f" ({assists})" if assists else ""
            lines.append(f"{elapsed:02d}:{seconds}  {goal.team}  {goal.scorer}{detail}")
        return "\n".join(lines)

    cards = news_paragraphs(store, prefs, iso(at - NEWS_WINDOW), start, editor=editor)
    labels = ", ".join(sorted(names.get(x, next((c.name for c in competitions if c.id == x), x)) for x in prefs))
    sections = [
        f"🏒 Спортивная сводка · {labels}",
        "Результаты за 24 часа\n" + ("\n\n".join(map(fixture, last)) or "Нет завершённых матчей за 24 часа."),
        "Новости за 24 часа\n" + ("\n".join(cards) or "Нет свежих новостей по подписке."),
        "Ближайшие матчи\n" + ("\n".join(map(fixture, upcoming)) or no_upcoming),
        f"Часовой пояс: {zone.key}",
    ]
    if warnings:
        sections.append("\n".join(warnings))
    return "\n\n".join(sections)
