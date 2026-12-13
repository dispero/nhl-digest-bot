"""Reproduce the two keyword baselines on the saved, read-only snapshot."""

import json
import re
import sqlite3
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from time import perf_counter

PROJECT = Path(__file__).resolve().parents[1]
REPORT = Path(__file__).with_name("materials") / "Сравнение вариантов редактора NHL_Digest.md"
SNAPSHOT = PROJECT / "data" / "digest-full-screening-replay.sqlite3"
START = "2026-12-07T17:14:12+00:00"
END = "2026-12-08T17:14:12+00:00"

ORDINALS = (
    "перв", "втор", "треть", "четверт", "пят", "шест",
    "седьм", "восьм", "девят", "десят",
)
WORD_ORDINAL = re.compile(
    "(" + "|".join(ORDINALS) + r")(?:ый|ой|ий|ая|яя|ое|ее|ые|ие|"
    r"ого|его|ому|ему|ым|им|ом|ем|ую|юю|ых|их|ыми|ими|ей)"
)
NUMERIC_ORDINAL = re.compile(r"(\d+)[-–](?:й|я|е|го|му|м|ю|х|ми)")
TOKEN = re.compile(r"ordinal\d+|(?<!\w)[+−-]?\d+(?:[.,:]\d+)?|[a-zа-я]+")
BACKGROUND = re.compile(r"(?<=[.!?])\s+(?=ранее\b)")


def words(text):
    normalized = text.casefold().replace("ё", "е")
    normalized = NUMERIC_ORDINAL.sub(
        lambda match: " ordinal" + match[1] + " ", normalized,
    )
    result = []
    for token in TOKEN.findall(normalized):
        ordinal = WORD_ORDINAL.fullmatch(token)
        if ordinal:
            token = "ordinal" + str(ORDINALS.index(ordinal[1]) + 1)
        result.append(token)
    return tuple(result)


def headline(article):
    return words(BACKGROUND.split(article["title"].casefold(), maxsplit=1)[0])


def numbers(tokens):
    return tuple(token for token in tokens if any(char.isdigit() for char in token))


def same_news(left, right):
    left_title, right_title = headline(left), headline(right)
    if len(left_title) < 6 or len(right_title) < 6:
        return False
    if left_title == right_title:
        return True
    if numbers(left_title) != numbers(right_title):
        return False
    left_summary, right_summary = words(left["description"]), words(right["description"])
    return (
        len(left_summary) >= 12
        and left_summary == right_summary
        and SequenceMatcher(None, left_title, right_title, autojunk=False).ratio() >= 0.85
    )


def read_articles():
    with sqlite3.connect(SNAPSHOT.as_uri() + "?mode=ro", uri=True) as db:
        articles = [json.loads(payload) for payload, in db.execute("SELECT payload FROM articles")]
    return sorted(
        (article for article in articles if START <= article["published"] <= END),
        key=lambda article: (article["published"], article["id"]),
    )


def evaluate(candidates, facts, fact_count):
    occurrences = Counter(fact for number in candidates for fact in facts[number])
    matched = len(occurrences)
    total = sum(max(1, len(facts[number])) for number in candidates)
    return {
        "articles": len(candidates),
        "candidates": total,
        "matched_facts": matched,
        "precision": matched / total,
        "recall": matched / fact_count,
        "f1": 2 * matched / (total + fact_count),
        "repeats": sum(occurrences.values()) - matched,
        "facts": sorted(occurrences),
    }


def main():
    report = REPORT.read_text(encoding="utf-8")
    pattern = re.compile(
        report.split("### Регулярное выражение для сравнения по ключевым словам", 1)[1]
        .split("```text\n", 1)[1].splitlines()[0],
        re.IGNORECASE,
    )
    articles = read_articles()
    start = perf_counter()
    accepted = {
        number: article for number, article in enumerate(articles, 1)
        if pattern.search(article["title"] + " " + article["description"])
    }
    kept = {}
    removed = {}
    for number, article in accepted.items():
        original = next(
            (prior for prior, source in kept.items() if same_news(source, article)), None,
        )
        if original is None:
            kept[number] = article
        else:
            removed[number] = original
    elapsed = perf_counter() - start

    # The published mapping is used only for scoring, after all decisions are fixed.
    output = report.split("### Ключевые слова\n", 1)[1].split("### Один этап LLM", 1)[0]
    original_numbers = {
        int(card): int(article)
        for card, article in re.findall(r"^\| (\d+) \| (\d+) \|", output, re.MULTILINE)
    }
    assert len(articles) == 140 and list(accepted) == list(original_numbers.values())
    fact_table = report.split("## Сопоставление контрольных фактов с выдачей", 1)[1]
    fact_table = fact_table.split("### Ключевые слова\n", 1)[0]
    facts = {number: set() for number in accepted}
    fact_count = 0
    for fact, card_ids in re.findall(r"^\| (\d+[a-z]?) \| [^|]+ \| ([^|]+) \|", fact_table, re.MULTILINE):
        fact_count += 1
        for card in re.findall(r"\d+", card_ids):
            facts[original_numbers[int(card)]].add(fact)
    assert fact_count == 37

    baseline = evaluate(accepted, facts, fact_count)
    assert (baseline["candidates"], baseline["matched_facts"], baseline["repeats"]) == (56, 20, 12)
    dedup = evaluate(kept, facts, fact_count)
    print(json.dumps({
        "baseline": baseline,
        "deduplicated": dedup,
        "removed": [
            {"removed": number, "kept": original, "title": accepted[number]["title"],
             "kept_title": kept[original]["title"], "facts": sorted(facts[number])}
            for number, original in removed.items()
        ],
        "seconds": elapsed,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
