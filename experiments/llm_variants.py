import argparse
import json
import sqlite3
from collections import Counter
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from time import perf_counter

from nhl_digest.agent import (
    DUPLICATE_INSTRUCTIONS, REJECTION_CODES, UNANSWERED, VERIFY_INSTRUCTIONS,
    NewsEditor, compact, json_response, model_uri, packed, response_id,
    schema_object, team_ids, verified_text,
)
from nhl_digest.config import Config
from nhl_digest.domain import Article, Decision, Team, iso, parse_date
from nhl_digest.net import ServiceError, request
from nhl_digest.sources import RU

from . import llm_prompts as prompts
from .keyword_dedup import END, SNAPSHOT, START, words


BATCH_SIZE = 12
MODEL = "qwen3.6-35b-a3b"
TEXT = {"type": "string"}
NUMBER = {"type": "integer"}
BOOLEAN = {"type": "boolean"}
NULLABLE_TEXT = {"type": ["string", "null"]}
NULLABLE_NUMBER = {"type": ["integer", "null"]}
FACT = {
    "actor": TEXT, "action": TEXT, "target": TEXT, "kind": TEXT,
    "evidence_id": NULLABLE_NUMBER, "evidence": TEXT,
    "teams": {"type": "array", "items": TEXT}, "player": NULLABLE_TEXT,
}


def rows_schema(fields):
    return {"type": "array", "items": schema_object(fields)}


FORMATS = {
    "screen": ("decisions", {
        "decisions": rows_schema({
            "source": NUMBER, "has_fact": BOOLEAN, "code": NULLABLE_TEXT,
            "reason": NULLABLE_TEXT,
        }),
    }),
    "extract": ("cards", {
        "cards": rows_schema({
            "source": NUMBER, **FACT, "league_wide": BOOLEAN,
            "event_key": TEXT, "chain_key": TEXT,
        }),
        "rejected": rows_schema({
            "source": NUMBER, "code": TEXT, "reason": TEXT, "prior": NULLABLE_NUMBER,
        }),
    }),
    "duplicates": ("cards", {
        "cards": rows_schema({"id": NUMBER, "verdict": TEXT, "reason": TEXT}),
    }),
    "earlier_source": ("cards", {"cards": rows_schema({"id": NUMBER, **FACT})}),
}


class ExperimentClient:
    def __init__(self, cfg, model):
        self.cfg = cfg
        self.model = model
        self.usage = Counter(requests=0, input_tokens=0, output_tokens=0)

    def call(self, stage, payload):
        field, fields = FORMATS[stage]
        body = {
            "model": model_uri(self.cfg.folder, self.model),
            "input": json.dumps(payload, ensure_ascii=False),
            "instructions": getattr(prompts, stage.upper()).strip(),
            "max_output_tokens": 6000,
            "reasoning": {"effort": "none"},
            "text": {"format": {
                "type": "json_schema", "name": stage, "strict": True,
                "schema": schema_object(fields),
            }},
        }
        self.usage["requests"] += 1
        result = request(
            "https://ai.api.cloud.yandex.net/v1/responses", "Yandex", body,
            {"Authorization": "Bearer " + self.cfg.key, "OpenAI-Project": self.cfg.folder},
            timeout=60,
        )
        if not isinstance(result, dict):
            raise ServiceError("Yandex", "неверный ответ")
        for field_name in ("input_tokens", "output_tokens"):
            self.usage[field_name] += (result.get("usage") or {}).get(field_name) or 0
        if result.get("status") != "completed":
            raise ServiceError("Yandex", f"генерация не завершена ({result.get('status')})")
        return json_response(result, field=field)


def batches(rows):
    for offset in range(0, len(rows), BATCH_SIZE):
        yield dict(enumerate(rows[offset:offset + BATCH_SIZE], 1))


def load_articles(snapshot, since, until):
    history_start = iso(parse_date(since) - timedelta(hours=48))
    with sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True) as db:
        rows = [json.loads(payload) for payload, in db.execute(
            "SELECT payload FROM articles WHERE json_extract(payload, '$.published') BETWEEN ? AND ?",
            (history_start, until),
        )]
    for row in rows:
        row.pop("team_hint", None)
    return sorted((Article(**row) for row in rows), key=lambda article: (article.published, article.id))


def article_words(article):
    return {word for word in words(f"{article.title} {article.description}") if len(word) >= 4}


def similar_earlier(article, earlier_articles, vocabulary, limit):
    tokens = vocabulary[article.id]
    matches = []
    for earlier in earlier_articles:
        if earlier.published >= article.published:
            continue
        other = vocabulary[earlier.id]
        common = len(tokens & other)
        if common >= 3 and common / min(len(tokens), len(other)) >= 0.35:
            matches.append((common / len(tokens | other), earlier))
    matches.sort(key=lambda match: (-match[0], match[1].published, match[1].id))
    return [earlier for _, earlier in matches[:limit]]


def screen(client, fresh, context, decisions):
    selected = []
    for indexed in batches(fresh):
        result = client.call("screen", {
            **context, "incoming": [dict(packed(article), id=index) for index, article in indexed.items()],
        })
        by_source = {}
        duplicates = set()
        for row in result["decisions"]:
            if isinstance(row, dict):
                source = response_id(row.get("source"))
                if source in by_source:
                    duplicates.add(source)
                by_source[source] = row
        for index, article in indexed.items():
            row = by_source.get(index, {}) if index not in duplicates else {}
            code, reason = row.get("code"), compact(row.get("reason"), 300)
            if row.get("has_fact") is True and code is None and row.get("reason") is None:
                selected.append(article)
            elif row.get("has_fact") is False and code in REJECTION_CODES and reason:
                decisions[article.id] = Decision("rejected", code, reason)
            else:
                decisions[article.id] = UNANSWERED
    return selected


class HistoricalEditorClient:

    def __init__(self, client, archive=(), candidates=None):
        self.client = client
        self.archive = dict(enumerate(archive, 1))
        self.candidates = candidates or {}
        self.historical = {}

    def call(self, input_text, instructions):
        payload = json.loads(input_text)
        if instructions == DUPLICATE_INSTRUCTIONS:
            result = self.client.call("duplicates", payload)
            return {"cards": [dict(row, preferred="earlier") for row in result["cards"]
                              if isinstance(row, dict)]}
        if instructions != VERIFY_INSTRUCTIONS:
            raise ValueError("Unexpected editor instructions")
        payload["archive"] = [dict(packed(article), id=index) for index, article in self.archive.items()]
        result = self.client.call("extract", payload)
        rejected = []
        extracted = {response_id(row.get("source")) for row in result["cards"] if isinstance(row, dict)}
        for row in result.get("rejected", []):
            if not isinstance(row, dict):
                continue
            if row.get("code") != "historical":
                rejected.append(row)
                continue
            source, prior = response_id(row.get("source")), response_id(row.get("prior"))
            reason = compact(row.get("reason"), 300)
            if (source not in extracted and prior in self.candidates.get(source, ())
                    and self.archive[prior].published < payload["since"] and reason):
                self.historical[source] = Decision("rejected", "historical", reason)
        return {"cards": result["cards"], "rejected": rejected}


def find_earlier_sources(client, cards, articles, vocabulary, teams, since):
    candidates = []
    all_articles = list(articles.values())
    codes = {team.code: team.id for team in teams}
    for card in cards:
        original = articles[card.article_ids[0]]
        for earlier in similar_earlier(original, all_articles, vocabulary, limit=2):
            candidates.append((card, earlier))
    confirmed = {}
    for indexed in batches(candidates):
        response = client.call("earlier_source", {"candidates": [
            {"id": index, "fact": card.summary, "alternative": packed(article)}
            for index, (card, article) in indexed.items()
        ]})
        for row in response["cards"]:
            if not isinstance(row, dict) or response_id(row.get("id")) not in indexed:
                continue
            card, article = indexed[response_id(row["id"])]
            fact = verified_text(row, article)
            if not fact or fact["kind"] != card.kind:
                continue
            current = confirmed.get(card.id)
            if current is None or (article.published, article.id) < (current[0].published, current[0].id):
                confirmed[card.id] = (article, fact, row)
    kept = []
    historical = {}
    for card in cards:
        match = confirmed.get(card.id)
        if match is None:
            kept.append(card)
            continue
        article, fact, row = match
        if article.published < since:
            historical[card.id] = article.id
            continue
        kept.append(replace(
            card, **fact, title=article.title, published=article.published, article_ids=(article.id,),
            teams=team_ids(row, codes) or card.teams, player=compact(row.get("player"), 80) or card.player,
        ))
    return kept, historical


def run_variant(mode, client, articles, since, until):
    started = perf_counter()
    teams = [Team(f"nhl:{code}", code, name, (name,)) for code, name in RU.items()]
    fresh = [article for article in articles if since <= article.published <= until]
    history = [article for article in articles if article.published < since]
    by_id = {article.id: article for article in articles}
    decisions = {}
    context = {"since": since, "until": until, "team_codes": {team.code: [team.name] for team in teams}}
    selected = screen(client, fresh, context, decisions) if mode != "one-stage" else fresh
    full = mode == "full"
    vocabulary = {article.id: article_words(article) for article in articles} if full else {}
    cards = []
    for indexed in batches(selected):
        references = {
            index: similar_earlier(article, history, vocabulary, limit=3)
            for index, article in indexed.items()
        } if full else {}
        archive = list({article.id: article for rows in references.values() for article in rows}.values())
        archive_ids = {article.id: index for index, article in enumerate(archive, 1)}
        adapter = HistoricalEditorClient(client, archive, {
            index: {archive_ids[article.id] for article in rows} for index, rows in references.items()
        })
        cards.extend(NewsEditor(adapter).extract(
            list(indexed.values()), teams, parse_date(until), reasons=decisions,
        ))
        for source, decision in adapter.historical.items():
            decisions[indexed[source].id] = decision
        history.extend(indexed.values())
    duplicates = {}
    historical = {}
    pending = set()
    if full:
        cards, historical = find_earlier_sources(client, cards, by_id, vocabulary, teams, since)
        duplicates = NewsEditor(HistoricalEditorClient(client)).deduplicate(
            cards, (), by_id, cutoff=since, pending=pending,
        )
        cards = [card for card in cards if card.id not in duplicates and card.id not in pending]
    return {
        "variant": mode, "since": since, "until": until,
        "articles": len(fresh), "selected_for_extraction": len(selected),
        "card_count": len(cards), "cards": [asdict(card) for card in cards],
        "decisions": {key: asdict(value) for key, value in decisions.items()},
        "duplicates": duplicates, "historical_cards": historical,
        "pending_comparison": sorted(pending),
        "seconds": perf_counter() - started,
    }


def main():
    parser = argparse.ArgumentParser(description="Сравнение трёх ранних LLM-вариантов редактора НХЛ")
    parser.add_argument("variant", choices=("one-stage", "two-stage", "full"))
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT, help="Снимок SQLite с таблицей articles")
    parser.add_argument("--model", default=MODEL, help="Имя модели или URI gpt://")
    parser.add_argument("--until", default=END, help="Конец суточного окна в ISO 8601 с часовым поясом")
    args = parser.parse_args()
    cfg = Config.load()
    if not (cfg.key and cfg.folder):
        parser.error("Нужны YANDEX_API_KEY и YANDEX_FOLDER_ID")
    try:
        until = iso(parse_date(args.until))
        since = START if until == END else iso(parse_date(until) - timedelta(hours=24))
        articles = load_articles(args.snapshot, since, until)
        if not any(since <= article.published <= until for article in articles):
            parser.error("В снимке нет публикаций за выбранные сутки")
        client = ExperimentClient(cfg, args.model)
        result = run_variant(args.variant, client, articles, since, until)
    except (OSError, sqlite3.Error, ValueError, ServiceError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps({**result, "model": args.model, "usage": dict(client.usage)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
