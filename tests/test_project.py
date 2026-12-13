import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nhl_digest.agent import VERIFY_INSTRUCTIONS, NewsEditor, Yandex, json_response, verified_text
from nhl_digest.domain import Article, Card, Decision, Match, Team, iso
from nhl_digest.feeds import PublisherFeeds, dated, inspect_article, listing
from nhl_digest.net import ServiceError
from nhl_digest.service import Pipeline, digest
from nhl_digest.sources import NhlProvider
from nhl_digest.store import Store
from nhl_digest.telegram import Telegram, command, run, split_text


AT = datetime(2026, 12, 8, 17, tzinfo=timezone.utc)
PIT = Team("nhl:PIT", "PIT", "Питтсбург")
BOS = Team("nhl:BOS", "BOS", "Бостон")
DET = Team("nhl:DET", "DET", "Детройт")
CGY = Team("nhl:CGY", "CGY", "Калгари")
SPORTS = '<p class="one_news" data-news-dtime="2026-12-08 18:00:00+03"><a class="short-text" href="/hockey/1117469-first.html" title="Анонс">Новость</a></p>'


def article(key, age, title, source="sports.ru"):
    return Article("feed:" + key, title, f"https://www.{source}/hockey/{key}", iso(AT - timedelta(hours=age)),
                   source=source, inspected=True)


def fact(index, source, actor, action, target, *, kind="other", event="event", chain="chain",
         player="Андреас Энглунд", teams=("DET",), id_field="source"):
    return {id_field: index, "event_key": event, "chain_key": chain, "actor": actor,
            "action": action, "target": target, "kind": kind, "evidence": source,
            "teams": list(teams), "player": player}


class PublisherTests(unittest.TestCase):
    def test_championat_uses_rss_when_archive_page_contains_no_news(self):
        rss = """<rss><channel>
          <item><title>Новость НХЛ</title><link>https://www.championat.com/hockey/news-11.html</link>
          <pubDate>Tue, 08 Dec 2026 18:00:00 +0300</pubDate><description>Текст анонса</description>
          <category>НХЛ</category><category>Детройт</category></item>
          <item><title>Новость КХЛ</title><link>https://www.championat.com/hockey/news-12.html</link>
          <pubDate>Tue, 08 Dec 2026 18:00:00 +0300</pubDate><category>КХЛ</category></item>
        </channel></rss>"""
        with patch("nhl_digest.feeds.request", side_effect=[b"<html></html>", rss.encode()]) as fetch:
            rows, warning = listing("championat.com", AT)
        story, = rows
        self.assertEqual(story.title, "Новость НХЛ")
        self.assertEqual(story.description, "Текст анонса")
        self.assertEqual(story.teams, (DET.id,))
        self.assertTrue(all(call.kwargs["direct"] for call in fetch.call_args_list))
        self.assertIn("частично", warning)

    def test_extracts_all_archives_with_moscow_timestamps(self):
        express = (
            '<span class="se-material-preview-info__datetime se-news-list-page__item-date">8 дек 18:00</span>'
            '<a href="/hockey/nhl/news/first-12/#comment_form">1</a>'
            '<a href="/hockey/nhl/news/first-12/">Новость <strong>НХЛ</strong></a>'
        )
        championat = (
            '<div class="news-item__time">07:00</div><a class="news-item__title" href="/hockey/news-11.html">Пин</a>'
            '<div class="news-items__head">8 декабря 2026</div><div class="news-item__time">18:00</div>'
            '<a class="news-item__title" href="/hockey/news-12.html">Новость</a>'
        )
        for domain, html in zip(("sports.ru", "sport-express.ru", "championat.com"), (SPORTS, express, championat)):
            with self.subTest(domain=domain):
                with patch("nhl_digest.feeds.request", side_effect=[html.encode(), ServiceError(domain, "HTTP 404")]):
                    rows, warning = listing(domain, AT)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].published, "2026-12-08T15:00:00+00:00")
                self.assertTrue(rows[0].url.startswith("https://www." + domain))
                self.assertIn("частично", warning)

    def test_russian_may_date(self):
        spring = datetime(2026, 5, 15, tzinfo=timezone.utc)
        self.assertEqual(iso(dated("14 мая 2026 10:30", spring)), "2026-05-14T07:30:00+00:00")

    def test_extracts_publisher_tags_and_article_body(self):
        tags = {
            "sports.ru": '<a class="tags-list-item__link" href="/hockey/club/pittsburgh-penguins/" title="Питтсбург">Питтсбург</a>',
            "sport-express.ru": '<a class="se-tag" href="/tag/pittsburg-pingvinz-871/">ХК Питтсбург Пингвинз</a>',
            "championat.com": '<a class="tags__item" href="/tags/321-pittsburg/">Питтсбург Пингвинз</a>',
        }
        for source, tag in tags.items():
            html = '<meta property="og:description" content="Анонс"><article><div itemprop="articleBody"><p>Текст</p></div></article>' + tag
            if source == "sport-express.ru":
                html = html.replace('<article><div itemprop="articleBody">', '<section><div class="se-material-page__content">').replace("</article>", "</section>")
            with patch("nhl_digest.feeds.request", return_value=html.encode()):
                result = inspect_article(article("x", 4, "Заголовок", source), [PIT])
            self.assertEqual((result.description, result.body, result.teams, result.inspected),
                             ("Анонс", "Текст", (PIT.id,), True))

    def test_two_publishers_still_work_when_third_is_unavailable(self):
        first, second = article("first", 1, "Первая"), article("second", 2, "Вторая", "championat.com")
        outcomes = {first.source: ([first], ""), second.source: ([second], ""),
                    "sport-express.ru": ([], "sport-express.ru: лента недоступна.")}
        with patch("nhl_digest.feeds.listing", side_effect=lambda domain, at: outcomes[domain]):
            rows, warnings = PublisherFeeds().collect(AT, [], {})
        self.assertEqual({a.id for a in rows}, {first.id, second.id})
        self.assertEqual(warnings, [outcomes["sport-express.ru"][1]])

class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.put([DET, CGY, PIT, BOS])

    def pipeline(self, rows, model):
        client, feeds, scores = Mock(), Mock(), Mock()
        client.call.side_effect = model
        feeds.collect.return_value = rows, []
        scores.collect.return_value = [], []
        return Pipeline(self.store, scores, feeds, NewsEditor(client)), client

    def test_local_story_can_appear_once_for_its_clubs(self):
        practice = replace(article("practice", 3, "Детройт и Бостон изменили составы на тренировке"),
                           teams=(DET.id, BOS.id))
        rumor = replace(article("rumor", 2, "Журналист предположил смену тренера Детройта"),
                        teams=(DET.id,))
        practice_fact = fact(1, practice.title, "«Детройт» и «Бостон»", "изменили",
                             "составы на тренировке", player=None, teams=())
        rumor_fact = fact(2, rumor.title, "Журналист", "предположил",
                          "смену тренера Детройта", kind="rumor", player=None, teams=())
        pipe, _ = self.pipeline([practice, rumor], [
            {"cards": [{**practice_fact, "league_wide": False}, {**rumor_fact, "league_wide": False}]},
        ])
        self.assertEqual(pipe.refresh(AT, {"nhl"}), [])
        card, = self.store.all(Card)
        self.assertFalse(card.league_wide)
        self.assertEqual(set(card.teams), {DET.id, BOS.id})
        for targets in ({DET.id}, {BOS.id}, {DET.id, BOS.id}):
            output = digest(self.store, None, AT, targets=targets)
            self.assertEqual(output.count(practice.url), 1)
            self.assertNotIn(rumor.url, output)
        for targets in ({"nhl"}, {PIT.id}):
            self.assertNotIn(practice.url, digest(self.store, None, AT, targets=targets))

    def test_league_duplicate_keeps_earlier_source_and_promotes_its_visibility(self):
        older = article("local", 4, "Детройт изменил состав")
        later = article("league", 2, older.title, "sport-express.ru")
        row = fact(1, older.title, "«Детройт»", "изменил", "состав", player=None)
        pipe, model = self.pipeline([older], [{"cards": [{**row, "league_wide": False}]}])
        self.assertEqual(pipe.refresh(AT, {DET.id}), [])
        self.assertNotIn(older.url, digest(self.store, None, AT, targets={"nhl"}))
        pipe.feeds.collect.return_value = [later], []
        model.call.side_effect = [{"cards": [{**row, "league_wide": True}]}]
        self.assertEqual(pipe.refresh(AT, {"nhl"}), [])
        retained, = self.store.all(Card)
        self.assertTrue(retained.league_wide)
        self.assertEqual(list(retained.article_ids), [older.id])
        self.assertIn(older.url, digest(self.store, None, AT, targets={"nhl"}))

    def test_two_fresh_stages_make_one_news_story_and_one_link(self):
        older = article("start", 18, "Детройт выставил Энглунда на драфт отказов")
        update = article("claim", 3, "Калгари забрал Энглунда с драфта отказов", "sport-express.ru")
        a = fact(1, older.title, "«Детройт»", "выставил", "Андреаса Энглунда на драфт отказов",
                 kind="waived", event="englund-waived")
        b = fact(2, update.title, "«Калгари»", "забрал", "Андреаса Энглунда с драфта отказов",
                 kind="claimed", event="englund-claim", teams=("CGY", "DET"))
        pipe, client = self.pipeline([older, update], [
            {"cards": [a,b]}, {"cards": [{"id": 1, "verdict": "different", "preferred": None}]}])
        self.assertEqual(pipe.refresh(AT, {DET.id}), [])
        text=digest(self.store, None, AT, targets={DET.id})
        self.assertNotIn("• ", text)
        self.assertLess(text.index("выставил"), text.index("забрал"))
        self.assertNotIn(older.url, text)
        self.assertIn(update.url, text)
        pipe.refresh(AT, {DET.id})
        self.assertEqual(client.call.call_count, 2)

    def test_digest_composes_subscribed_facts_and_falls_back_on_incomplete_reply(self):
        first = article("first", 10, "Детройт выставил Энглунда на драфт отказов")
        second = article("second", 3, "Калгари забрал Энглунда с драфта отказов", "sport-express.ru")
        unrelated = article("unrelated", 2, "Питтсбург изменил состав")
        old = article("yesterday", 30, "Энглунд тренировался")
        cards = [
            Card(f"editor:{n}", story.title, story.title + ".", story.published, (team.id,), (story.id,),
                 chain_key=chain, evidence=story.title)
            for n, (story, team, chain) in enumerate(
                [(first, DET, "waivers"), (second, DET, "waivers"), (unrelated, PIT, "other"),
                 (old, DET, "waivers")], 1)
        ]
        self.store.put([first, second, unrelated, old, *cards])
        self.store.configure(42, [DET.id])
        model = Mock()
        editor = NewsEditor(model)
        summary = "«Детройт» выставил Энглунда на драфт отказов, после чего игрока забрал «Калгари»."
        row = {"id": 1, "fact_ids": ["editor:1", "editor:2"], "text": summary}
        model.call.side_effect = [{"paragraphs": [row]},
                                  {"paragraphs": [{**row, "fact_ids": ["editor:1"]}]},
                                  ServiceError("Yandex", "HTTP 429")]
        out = command(self.store, 42, "/digest", AT, (), editor=editor)
        self.assertIn(summary, out)
        self.assertIn(second.url, out)
        self.assertNotIn(first.url, out)
        request = json.loads(model.call.call_args.args[0])
        group, = request["groups"]
        self.assertEqual([entry["id"] for entry in group["facts"]], ["editor:1", "editor:2"])
        self.assertEqual(group["facts"][0]["evidence"], first.title)
        for _ in range(2):
            fallback = command(self.store, 42, "/digest", AT, (), editor=editor)
            self.assertIn(first.title + ". " + second.title + ".", fallback)
            self.assertIn(second.url, fallback)
            self.assertNotIn(summary, fallback)

    def test_extraction_does_not_send_archived_articles(self):
        older = article("archive", 31, "Детройт выставил Энглунда на драфт отказов")
        repeat = article("repeat", 10, "Энглунд выставлен на драфт отказов Детройтом")
        new = article("new", 1, "Калгари забрал Андреаса Энглунда с драфта отказов")
        claim = fact(2, new.title, "«Калгари»", "забрал", "Андреаса Энглунда с драфта отказов",
                     kind="claimed", event="eglund-claim", teams=("CGY",))
        def select(text, instructions):
            data = json.loads(text)
            self.assertEqual(instructions, VERIFY_INSTRUCTIONS)
            self.assertEqual([a["title"] for a in data["incoming"]], [repeat.title, new.title])
            self.assertNotIn("archive", data)
            self.assertIn("evidence_options", data["incoming"][0])
            return {"cards": [claim], "rejected": [{"source": 1, "code": "not_substantial", "reason": "Нет нового действия."}]}
        pipe, _ = self.pipeline([older, repeat, new], select)
        self.assertEqual(pipe.refresh(AT, {CGY.id}), [])
        text = digest(self.store, None, AT, targets={CGY.id})
        self.assertIn(new.url, text)
        self.assertNotIn(repeat.url, text)
        self.assertEqual(self.store.db.execute("SELECT status,code,reason FROM decisions WHERE article_id=?",
                         (repeat.id,)).fetchone(), ("rejected", "not_substantial", "Нет нового действия."))

    def test_missing_decision_is_retried_without_rechecking_resolved_articles(self):
        a = article("a", 16, "Матч закончился со счётом 4:3")
        b = article("b", 6, "Матч Вегаса начнётся в пять")
        pipe, model = self.pipeline([a,b], [
            {"cards": [], "rejected": [{"source": 1, "code": "match_recap", "reason": "Только счёт."}]},
            {"cards": [], "rejected": [{"source": 1, "code": "schedule", "reason": "Только расписание."}]}])
        self.assertTrue(pipe.refresh(AT, {PIT.id}))
        self.assertFalse(self.store.all(Card))
        self.assertEqual(self.store.covered(), {a.id})
        self.assertEqual(self.store.db.execute("SELECT status,code FROM decisions WHERE article_id=?", (b.id,)).fetchone(),
                         ("needs_review", "missing_decision"))
        self.assertEqual(pipe.refresh(AT, {PIT.id}), [])
        retry = json.loads(model.call.call_args.args[0])
        self.assertEqual([row["title"] for row in retry["incoming"]], [b.title])
        self.assertEqual(self.store.covered(), {a.id,b.id})

    def test_editor_failure_keeps_articles_for_retry(self):
        story = article("injury", 1, "Энглунд пропустит месяц")
        row = fact(1, story.title, "Андреас Энглунд", "пропустит", "месяц", kind="injury")
        pipe, _ = self.pipeline([story], [ServiceError("Yandex", "HTTP 429"), {"cards":[row]}])
        self.assertTrue(pipe.refresh(AT, {CGY.id}))
        self.assertEqual(self.store.covered(), set())
        self.assertEqual(pipe.refresh(AT, {CGY.id}), [])
        self.assertEqual(self.store.covered(), {story.id})

    def test_expiration_preserves_old_database_data_and_subscriptions(self):
        stale = article("old", 73, "Старый материал")
        recent = article("recent", 70, "Публикация из архива")
        legacy = Article("web:x", "Старая карточка", "https://nhl.com", stale.published, source="web")
        self.store.configure(3, [PIT.id], "Europe/Moscow", 9)
        self.store.put([stale, recent, legacy])
        self.store.db.execute(
            "UPDATE articles SET payload=json_set(payload, '$.team_hint', 'PIT') WHERE id=?",
            (legacy.id,),
        )
        self.store.save_editorial_result([], [stale, recent], reasons={
            a.id: Decision("rejected", "historical", "В архиве.") for a in (stale,recent)})
        self.store.expire_news(AT)
        self.assertEqual(self.store.covered(), {recent.id})
        loaded = {a.id: a for a in self.store.all(Article)}
        self.assertEqual(set(loaded), {recent.id, legacy.id})
        self.assertEqual(loaded[legacy.id].title, legacy.title)
        self.assertFalse(hasattr(loaded[legacy.id], "team_hint"))
        self.assertEqual(self.store.prefs(3), {PIT.id})

    def test_verifier_corrects_direction_and_rejects_an_unsupported_quote(self):
        story = article("subject", 1, "Детройт повторил оффершит Сиэтла и сохранил Эдвинссона")
        correction = fact("1", story.title, "«Детройт»", "повторил", "оффершит «Сиэтла»",
                          kind="offer_matched", player="Симон Эдвинссон")
        false = {**correction, "action": "отказался продлевать", "kind": "other"}
        invented = {**correction, "evidence": "Детройт отказался продлевать контракт"}
        client = Mock()
        client.call.side_effect = [{"cards":[false]}, {"cards":[invented]}, {"cards":[correction]}]
        editor=NewsEditor(client)
        for _ in range(2):
            outcomes={}
            self.assertEqual(editor.extract([story],[DET],AT,reasons=outcomes), [])
            self.assertEqual(outcomes[story.id].code, "unverified_evidence")
        outcomes={}
        retained=editor.extract([story],[DET],AT,reasons=outcomes)
        self.assertEqual(retained[0].summary, "«Детройт» повторил оффершит «Сиэтла».")
        self.assertEqual(retained[0].evidence, story.title)
        self.assertEqual(outcomes[story.id].code, "verified")

    def test_verifier_rejects_waiver_details_borrowed_from_another_article(self):
        basic = article("basic", 6, "Детройт выставил Энглунда на драфт отказов")
        detailed = article("detailed", 2, "Детройт выставил Энглунда на безусловный драфт отказов")
        output = fact(1, basic.title, "Детройт", "выставил", "Энглунда на безусловный драфт отказов",
                      kind="waived")
        self.assertIsNone(verified_text(output, basic))
        self.assertIn("на драфт отказов", verified_text({**output, "target": "Энглунда"}, basic)["summary"])
        retained = verified_text({**output, "evidence": detailed.title}, detailed)
        self.assertIn("безусловный", retained["summary"])

    def test_dedup_uses_earlier_card_when_equivalent(self):
        earlier = article("old", 20, "Вегас может подписать Кучерова")
        repeat = article("same", 11, "Интерес Вегаса к Кучерову", "sport-express.ru")
        recap = article("recap", 7, "Счёт матча")
        a=fact(1, earlier.title, "Лебрюн", "предположил", "интерес «Вегаса» к Кучерову",
               kind="rumor", event="rumour-first", player="Никита Кучеров", teams=())
        b=fact(2, repeat.title, "Лебрюн", "рассказал о", "возможном интересе к Кучерову",
               kind="rumor", event="rumour-second", player="Никита Кучеров", teams=())
        pipe,_=self.pipeline([earlier,repeat,recap], [
            {"cards": [a,b], "rejected": [{"source": 3, "code": "match_recap", "reason": "Только счёт."}]},
            {"cards": [{"id": 1, "verdict": "same_fact", "preferred": "equivalent",
                        "reason": "В источниках подтверждено то же заявление."}]}])
        self.assertEqual(pipe.refresh(AT, {"nhl"}), [])
        card,=self.store.all(Card)
        self.assertEqual(list(card.article_ids),[earlier.id])
        self.assertEqual(self.store.db.execute("SELECT status,code,duplicate_of FROM decisions WHERE article_id=?",
                         (repeat.id,)).fetchone(),("duplicate","same_fact", card.id))

    def test_later_more_complete_card_replaces_retained_card_and_updates_redirects(self):
        older = article("old", 20, "Детройт выставил Энглунда на драфт отказов")
        repeat = article("copy", 18, older.title, "sport-express.ru")
        later = article("details", 8, "Детройт выставил Энглунда на безусловный драфт отказов")
        first = fact(1, older.title, "«Детройт»", "выставил", "Андреаса Энглунда на драфт отказов",
                     kind="waived", event="englund-waived")
        fuller = fact(1, later.title, "«Детройт»", "выставил", "Андреаса Энглунда на безусловный драфт отказов",
                      kind="waived", event="englund-waived")
        pipe, model = self.pipeline([older, repeat], [{"cards": [first, {**first, "source": 2}]}])
        self.assertEqual(pipe.refresh(AT, {DET.id}), [])
        old_card, = self.store.all(Card)
        self.assertEqual(old_card.article_ids, [older.id])

        pipe.feeds.collect.return_value = [later], []
        model.call.side_effect = [
            {"cards": [fuller]},
            {"cards": [{"id": 1, "verdict": "same_fact", "preferred": "later",
                        "reason": "Поздняя карточка подтверждает тип драфта отказов."}]},
        ]
        self.assertEqual(pipe.refresh(AT, {DET.id}), [])
        retained, = self.store.all(Card)
        self.assertEqual(retained.article_ids, [later.id])
        self.assertEqual(retained.evidence, later.title)
        self.assertIn("безусловный", retained.summary)
        self.assertIn(later.url, digest(self.store, None, AT, targets={DET.id}))
        decisions = {article_id: (status, target) for article_id, status, target in self.store.db.execute(
            "SELECT article_id,status,duplicate_of FROM decisions")}
        self.assertEqual(decisions, {older.id: ("duplicate", retained.id),
                                     repeat.id: ("duplicate", retained.id),
                                     later.id: ("accepted", None)})
        self.assertEqual(model.call.call_count, 3)

    def test_archived_repeat_stays_out_of_digest(self):
        older = article("archive", 31, "Детройт выставил Энглунда на драфт отказов")
        repeat = article("repeat", 10, "Детройт выставил Энглунда на безусловный драфт отказов")
        known = Card("editor:archive", older.title, older.title, older.published, (DET.id,),
                     (older.id,), event_key="englund-waived", kind="waived", evidence=older.title)
        row = fact(1, repeat.title, "«Детройт»", "выставил", "Андреаса Энглунда на безусловный драфт отказов",
                   kind="waived", event="englund-waived")
        self.store.put([older, known])
        pipe, _ = self.pipeline([repeat], [
            {"cards": [row]},
            {"cards": [{"id": 1, "verdict": "same_fact", "preferred": "later",
                        "reason": "Поздняя карточка подробнее."}]},
        ])
        self.assertEqual(pipe.refresh(AT, {DET.id}), [])
        self.assertEqual([card.id for card in self.store.all(Card)], [known.id])
        self.assertNotIn(repeat.url, digest(self.store, None, AT, targets={DET.id}))

    def test_keeps_a_record_extracted_from_a_match_report(self):
        story=article("recap",5,"Клуб выиграл матч и повторил клубный рекорд")
        row=fact(1,story.title,"Клуб","повторил","клубный рекорд",kind="record",teams=(),player=None)
        pipe,_=self.pipeline([story],[{"cards":[row]}])
        self.assertEqual(pipe.refresh(AT,{"nhl"}),[])
        card,=self.store.all(Card)
        self.assertEqual(card.summary,"Клуб повторил клубный рекорд.")
        self.assertEqual(card.evidence,story.title)

    def test_unconfirmed_duplicate_does_not_discard_fact(self):
        story=article("claim",1,"Калгари забрал Энглунда с драфта отказов")
        row=fact(1, story.title, "«Калгари»","забрал","Андреаса Энглунда с драфта отказов",kind="claimed")
        pipe,_=self.pipeline([story],[
            {"cards":[],"rejected":[{"source":1,"code":"duplicate","reason":"Уже есть в черновике."}]},
            {"cards":[row]}])
        self.assertTrue(pipe.refresh(AT, {"nhl"}))
        self.assertNotIn(story.id,self.store.covered())
        self.assertEqual(pipe.refresh(AT, {"nhl"}),[])
        self.assertEqual(len(self.store.all(Card)),1)

    def test_retries_only_an_unanswered_duplicate_pair_and_keeps_unrelated_facts(self):
        older=article("before",16,"Вегас может побороться за Кучерова")
        repeat=article("repeat",5,"Вегас изучает возможность подписать Кучерова")
        unrelated=article("other",2,"Клуб объявил о травме вратаря")
        a=fact(1,older.title,"Лебрюн","предположил","интерес Вегаса к Кучерову",kind="rumor",
               player="Никита Кучеров",teams=())
        b=fact(2,repeat.title,"Лебрюн","сообщил","о возможном интересе Вегаса к Кучерову",kind="rumor",
               player="Никита Кучеров",teams=())
        c=fact(3,unrelated.title,"Клуб","объявил","о травме вратаря",kind="injury",chain="other",event="other",teams=(),player=None)
        pipe,model=self.pipeline([older,repeat,unrelated],[
            {"cards":[a,b,c]},{"cards":[]},{"cards":[]}])
        self.assertTrue(pipe.refresh(AT,{"nhl"}))
        self.assertEqual(self.store.covered(),{older.id,unrelated.id})
        self.assertEqual(len(self.store.all(Card)),2)
        self.assertEqual(len(json.loads(model.call.call_args.args[0])["pairs"]),1)
        self.assertEqual(self.store.db.execute("SELECT code FROM decisions WHERE article_id=?",
                         (repeat.id,)).fetchone(),("deduplication_failed",))

    def test_store_rejects_missing_or_circular_original(self):
        story=article("claim",1,"Калгари забрал Энглунда")
        card=Card("editor:claim",story.title,story.title,story.published,(),(story.id,))
        self.store.put([story,card])
        for redirects in ({card.id: ("missing","Повтор")},{card.id:(card.id,"Повтор")}):
            with self.assertRaises(ValueError):
                self.store.save_editorial_result([], [story], duplicates=redirects, known=[card])
        self.assertEqual(len(self.store.all(Card)),1)

    def test_uses_complete_summary_instead_of_joining_fact_fields(self):
        story = article("record", 1, "Джексон Лакомб обошёл Криса Пронгера по очкам")
        row = {"actor": "Джексон Лакомб", "action": "обошёл", "target": "обошёл Криса Пронгера по очкам",
               "kind": "record", "evidence_id": 1, "summary": story.title + "."}
        result = verified_text(row, story)
        self.assertEqual(result["summary"], story.title + ".")
        self.assertEqual(result["action"], "обошёл")

    def test_uses_exact_numbered_quotation_and_keeps_a_repeated_record(self):
        story=article("record",1,"Евангелиста повторил рекорд полезности")
        row={"actor":"Люк Евангелиста","action":"установил","target":"рекорд полезности","kind":"record",
             "evidence_id":1,"evidence":"","summary":"Люк Евангелиста установил рекорд полезности."}
        self.assertEqual(verified_text(row,story)["evidence"],story.title)
        self.assertEqual(verified_text(row,story)["summary"],"Люк Евангелиста повторил рекорд полезности.")
        self.assertIsNone(verified_text({**row,"evidence_id":99},story))

    def test_uses_duration_and_subject_from_exact_injury_sentence(self):
        story=Article("feed:x","Лиллеберг выбыл на шесть-восемь недель","https://sports.ru/hockey/x",
                      iso(AT),body="Защитник «Тампы» Эмиль Лиллеберг пропустит от шести до восьми недель, сообщает НХЛ.")
        row={"actor":"«Тампа»","action":"объявила","target":"о травме","kind":"injury",
             "player":"Эмиль Лиллеберг","evidence_id":90}
        result=verified_text(row,story)
        self.assertEqual(result["summary"],"Защитник «Тампы» Эмиль Лиллеберг пропустит от шести до восьми недель.")
        self.assertIn("сообщает НХЛ",result["evidence"])

    def test_disguised_duplicate_rejection_remains_pending(self):
        story=article("report",1,"Инсайдер сообщил о возможном переходе")
        model=Mock()
        model.call.return_value = {"cards": [], "rejected": [
            {"source": 1, "code": "match_recap", "reason": "Дублирует уже включённый черновик."}]}
        decisions = {}
        self.assertEqual(NewsEditor(model).extract([story], [], AT, reasons=decisions), [])
        self.assertEqual(decisions[story.id].status,"needs_review")

    def test_yandex_payload_has_no_external_tools(self):
        payload = {"status": "completed", "output": [{"type": "message", "content": [
            {"type": "output_text", "text": '{"rejected":[{"source":1,"code":"match_recap","reason":"пример,]",}],}'}
        ]}]}
        with patch("nhl_digest.agent.request", return_value=payload) as req:
            cfg = SimpleNamespace(folder="folder", key="secret", editor_model="yandexgpt-5.1")
            self.assertEqual(Yandex(cfg).call("data", VERIFY_INSTRUCTIONS),
                             {"cards": [], "rejected": [{"source": 1, "code": "match_recap", "reason": "пример,]"}]})
        body = req.call_args.args[2]
        self.assertEqual(body["model"], "gpt://folder/yandexgpt-5.1")
        self.assertNotIn("tools", body)
        self.assertNotIn("reasoning", body)
        fmt=req.call_args.args[2]["text"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["strict"])
        self.assertEqual(set(fmt["schema"]["properties"]), {"cards", "rejected"})
        with self.assertRaises(ServiceError):
            json_response({"output": []})

    def test_personalized_digest_and_timezone(self):
        self.store.put([Match("nhl:1","nhl","2026","",iso(AT-timedelta(hours=1)),BOS.id,PIT.id,2,3,"final","ОТ"),
                        Match("nhl:2","nhl","2026","",iso(AT+timedelta(hours=1)),PIT.id,BOS.id,None,None,"scheduled"),
                        Match("nhl:3","nhl","2026","",iso(AT+timedelta(hours=1)),BOS.id,"nhl:WSH",None,None,"scheduled")])
        command(self.store,1,"/follow PIT",AT,())
        command(self.store,1,"/timezone Europe/Moscow",AT,())
        txt=command(self.store,1,"/digest",AT,())
        self.assertIn("2:3 (ОТ)",txt)
        self.assertIn("21:00",txt)
        self.assertNotIn("nhl:WSH",txt)

    def test_digest_shows_goals_and_assists_for_recent_games(self):
        self.store.configure(3,[PIT.id])
        recent=Match("nhl:1","nhl","2026","",iso(AT-timedelta(hours=24)),BOS.id,PIT.id,0,1,"final","Б")
        older=Match("nhl:2","nhl","2026","",iso(AT-timedelta(hours=25)),"nhl:WSH",PIT.id,0,2,"final")
        schedule=SimpleNamespace(collect=lambda at: ([PIT,BOS],[recent,older]))
        goal={"teamAbbrev":{"default":"PIT"},"timeInPeriod":"05:42","name":{"default":"S. Crosby"},
              "assists":[{"name":{"default":"E. Malkin"}}]}
        protocol={"summary":{"scoring":[
            {"periodDescriptor":{"number":1,"periodType":"REG"},"goals":[goal]},
            {"periodDescriptor":{"number":3,"periodType":"REG"},
             "goals":[{**goal,"timeInPeriod":"03:27","assists":[]}]},
            {"periodDescriptor":{"number":4,"periodType":"OT"},
             "goals":[{**goal,"timeInPeriod":"03:53"}]},
            {"periodDescriptor":{"number":5,"periodType":"OT"},
             "goals":[{**goal,"timeInPeriod":"02:00"}]},
            {"periodDescriptor":{"number":5,"periodType":"SO"},"goals":[{}]},
        ]}}
        schedule.collect_goals = NhlProvider().collect_goals
        pipe=Pipeline(self.store,schedule,None,None)
        with patch("nhl_digest.sources.request",return_value=protocol) as fetch:
            pipe.refresh_matches(AT, {PIT.id})
            pipe.refresh_matches(AT, {PIT.id})
        fetch.assert_called_once_with("https://api-web.nhle.com/v1/gamecenter/1/landing","NHL API")
        self.store.put([
            Match("nhl:3","nhl","2026","",iso(AT-timedelta(hours=5)),PIT.id,BOS.id,3,2,"final"),
        ])
        reply=command(self.store,3,"/digest",AT,[])
        self.assertIn("Результаты за 24 часа",reply)
        self.assertIn("Результаты за 24 часа\n**Питтсбург — Бостон 3:2**\n\n**Бостон", reply)
        self.assertIn(
            "**Бостон — Питтсбург 0:1 (Б)**\n"
            "05:42  PIT  S. Crosby (E. Malkin)\n"
            "43:27  PIT  S. Crosby\n"
            "63:53  PIT  S. Crosby (E. Malkin)\n"
            "82:00  PIT  S. Crosby (E. Malkin)",
            reply,
        )
        self.assertNotIn("nhl:WSH",reply)

    def test_upcoming_matches_follow_subscription_limits(self):
        extra_teams = ["nhl:SEA", "nhl:SJS", "nhl:MTL", "nhl:BUF"]
        rows = [
            (1, PIT.id, BOS.id),
            (2, PIT.id, "nhl:OPP-2"),
            (3, BOS.id, "nhl:OPP-3"),
            (4, "nhl:SEA", "nhl:OPP-4"),
            (6, "nhl:WSH", "nhl:OPP-6"),
            (24, "nhl:SJS", "nhl:OPP-24"),
            (25, "nhl:MTL", "nhl:OPP-25"),
            (26, PIT.id, "nhl:OPP-26"),
            (27, PIT.id, "nhl:OPP-27"),
        ]
        self.store.put([
            Match(f"nhl:schedule-{hour}", "nhl", "2026", "", iso(AT + timedelta(hours=hour)),
                  away, home, None, None, "scheduled")
            for hour, away, home in rows
        ])
        for targets, expected in (
            ({PIT.id}, [1, 2, 26]),
            ({PIT.id, BOS.id}, [1, 2, 3]),
            ({PIT.id, BOS.id, *extra_teams[:1]}, [1, 4]),
            ({PIT.id, BOS.id, *extra_teams[:3]}, [1, 4, 24, 25]),
            ({PIT.id, BOS.id, *extra_teams}, [1, 2, 3, 4, 24]),
            ({"nhl"}, [1, 2, 3, 4, 6, 24]),
            (set(), [1, 2, 3, 4, 6, 24]),
        ):
            with self.subTest(targets=targets):
                reply = digest(self.store, None, AT, targets=targets)
                upcoming = reply.split("Ближайшие матчи\n", 1)[1].split("\n\n", 1)[0].splitlines()
                times = [(AT + timedelta(hours=hour + 3)).strftime("%d.%m %H:%M") for hour in expected]
                self.assertEqual([line.removeprefix("• ").split("  ", 1)[0] for line in upcoming], times)

    def test_scheduler_records_last_delivery(self):
        command(self.store,42,"/daily 9",AT,())
        self.store.sent(42,"2026-12-06")
        self.assertEqual(self.store.scheduled(),[(42,"UTC",9,"2026-12-06")])
        command(self.store,42,"/daily off",AT,())
        self.assertEqual(self.store.scheduled(),[])

    def test_telegram_registers_command_suggestions(self):
        bot=Telegram("123:dummy")
        with patch.object(bot,"call") as call:
            bot.register_commands()
        call.assert_called_once()
        operation,payload=call.call_args.args
        self.assertEqual(operation,"setMyCommands")
        self.assertEqual([entry["command"] for entry in payload["commands"]],
                         ["digest","follow","teams","settings","timezone","daily","help","start"])
        self.assertTrue(all(entry["description"] for entry in payload["commands"]))

    def test_telegram_send_mock(self):
        with patch("nhl_digest.telegram.request", return_value={"ok":True,"result":{}}) as req:
            Telegram("123:dummy").send(
                17,"**Сиэтл — Сан-Хосе 4:5 (ОТ)**\n"
                "<пример> & текст\nhttps://www.nhl.com/news/story?a=1&b=2",
            )
        self.assertEqual(req.call_args.args[2]["chat_id"],17)
        self.assertEqual(req.call_args.args[2]["parse_mode"],"HTML")
        self.assertEqual(req.call_args.args[2]["text"],
                         '<b>Сиэтл — Сан-Хосе 4:5 (ОТ)</b>\n'
                         '&lt;пример&gt; &amp; текст\n<a href="https://www.nhl.com/news/story?a=1&amp;b=2">nhl.com</a>')
        self.assertEqual(split_text("abcd\nefgh",5),["abcd","efgh"])


    def test_each_digest_command_waits_for_refresh(self):
        self.store.configure(3, [PIT.id])
        updates = [{"update_id": index, "message": {"chat": {"type": "private", "id": 3},
                                                   "text": "/digest@bot"}} for index in (1, 2)]
        bot = Mock()
        bot.call.side_effect = [updates, StopIteration]
        order = []
        bot.send.side_effect = lambda *args: order.append("reply")
        pipeline = Mock()
        pipeline.refresh.side_effect = lambda at, targets: order.append("refresh") or []
        with patch("nhl_digest.telegram.now", return_value=AT), self.assertRaises(StopIteration):
            run(bot, self.store, pipeline)
        self.assertEqual(order, ["refresh", "reply", "refresh", "reply"])
        self.assertEqual(pipeline.refresh.call_args.args, (AT, {PIT.id}))


if __name__ == "__main__":
    unittest.main()
