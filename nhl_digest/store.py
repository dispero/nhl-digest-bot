import json
import sqlite3
from pathlib import Path
from dataclasses import asdict, replace
from .domain import Team, Match, Goal, Article, Card, Decision, HISTORY_WINDOW, iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS matches(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS articles(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, zone TEXT NOT NULL DEFAULT 'UTC',
    hour INTEGER, last_sent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS subscriptions(user_id INTEGER NOT NULL REFERENCES users(id),
    target TEXT NOT NULL, PRIMARY KEY(user_id,target));
CREATE INDEX IF NOT EXISTS subscriptions_target ON subscriptions(target);
CREATE TABLE IF NOT EXISTS decisions(
    article_id TEXT PRIMARY KEY REFERENCES articles(id),
    status TEXT NOT NULL DEFAULT 'legacy',
    reason TEXT,
    code TEXT,
    duplicate_of TEXT
);
"""

class Store:
    def __init__(self,path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(path)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(decisions)")}
            if "status" not in columns:
                self.db.execute("ALTER TABLE decisions ADD COLUMN status TEXT NOT NULL DEFAULT 'legacy'")
            for column in ("reason", "code", "duplicate_of"):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT")

    def put(self, rows):
        with self.db:
            self._put(rows)

    def _put(self, rows):
        tables={Team:"teams", Match:"matches", Article:"articles", Card:"cards"}
        for row in rows:
            t=tables[type(row)]
            self.db.execute(f"INSERT INTO {t} VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                            (row.id,json.dumps(asdict(row),ensure_ascii=False)))

    def save_editorial_result(self, cards, processed, *, reasons=None, duplicates=None, known=()):
        reasons = dict(reasons or {})
        candidates = {card.id: card for card in (*known, *cards)}
        duplicates = duplicates or {}
        redirects = {}
        updated = {card.id for card in cards}
        for key, (winner, reason) in duplicates.items():
            visited = {key}
            while winner in duplicates and winner not in visited:
                visited.add(winner)
                winner = duplicates[winner][0]
            loser, original = candidates.get(key), candidates.get(winner)
            if not loser or not original or winner in visited:
                raise ValueError("A duplicate must refer to a retained card without a cycle")
            redirects[key] = winner
            teams = tuple(dict.fromkeys((*original.teams, *loser.teams)))
            league_wide = original.league_wide or loser.league_wide
            if teams != tuple(original.teams) or league_wide != original.league_wide:
                candidates[winner] = replace(original, teams=teams, league_wide=league_wide)
                updated.add(winner)
            for article_id in loser.article_ids:
                if reasons.get(article_id, Decision("", "")).status != "needs_review":
                    reasons[article_id] = Decision("duplicate", "same_fact", reason, winner)

        accepted = {article_id for key, card in candidates.items() if key not in redirects
                    for article_id in card.article_ids}
        affected = {article.id for article in processed}
        affected.update(article_id for key in redirects for article_id in candidates[key].article_ids)
        pending = Decision("needs_review", "missing_decision", "Нет окончательного решения по статье.")
        rows = []
        for key in affected:
            decision = reasons.get(key)
            if key in accepted and (decision is None or decision.status != "needs_review"):
                decision = Decision("accepted", "verified")
            elif decision is None:
                decision = pending
            rows.append((key, decision.status, decision.reason, decision.code, decision.duplicate_of))
        with self.db:
            self.db.executemany("DELETE FROM cards WHERE id = ?", ((key,) for key in redirects))
            self._put(card for key, card in candidates.items() if key in updated and key not in redirects)
            for winner in set(redirects.values()):
                if self.db.execute("SELECT id FROM cards WHERE id=?", (winner,)).fetchone() is None:
                    raise ValueError("The original card was not saved")
            self.db.executemany("UPDATE decisions SET duplicate_of=? WHERE duplicate_of=?",
                                ((winner, key) for key, winner in redirects.items()))
            self.db.executemany("""INSERT INTO decisions(article_id,status,reason,code,duplicate_of) VALUES(?,?,?,?,?)
                ON CONFLICT(article_id) DO UPDATE SET status=excluded.status, reason=excluded.reason,
                    code=excluded.code, duplicate_of=excluded.duplicate_of""", rows)

    def all(self, cls):
        t={Team:"teams", Match:"matches", Article:"articles", Card:"cards"}[cls]
        rows=[]
        for raw, in self.db.execute(f"SELECT payload FROM {t}"):
            data=json.loads(raw)
            if cls is Article:
                # Articles stored by older versions can still contain this field.
                data.pop("team_hint", None)
            if cls is Match and data.get("goals") is not None:
                data["goals"]=tuple(Goal(**{**goal,"assists":tuple(goal["assists"])}) for goal in data["goals"])
            rows.append(cls(**data))
        return rows

    def covered(self):
        return {r[0] for r in self.db.execute("SELECT article_id FROM decisions WHERE status <> 'needs_review'")}

    def expire_news(self, at):
        cutoff = iso(at - HISTORY_WINDOW)
        with self.db:
            self.db.execute("""DELETE FROM decisions WHERE article_id IN (
                SELECT id FROM articles WHERE id LIKE 'feed:%'
                AND json_extract(payload, '$.published') < ?)""", (cutoff,))
            for table, prefix in (("articles", "feed:"), ("cards", "editor:")):
                self.db.execute(f"""DELETE FROM {table} WHERE id LIKE ?
                    AND json_extract(payload, '$.published') < ?""", (prefix + "%", cutoff))
            self.db.execute("""UPDATE decisions SET status='needs_review', code='missing_original',
                reason='Исходная карточка вышла из архива.', duplicate_of=NULL
                WHERE duplicate_of IS NOT NULL AND NOT EXISTS
                (SELECT 1 FROM cards WHERE cards.id=decisions.duplicate_of)""")

    def user(self,id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)",(id,))
        return self.db.execute("SELECT zone,hour,last_sent FROM users WHERE id=?",(id,)).fetchone()

    def prefs(self,id):
        return {r[0] for r in self.db.execute("SELECT target FROM subscriptions WHERE user_id=?",(id,))}

    def configure(self,id, targets=None, zone=None, hour="unchanged"):
        self.user(id)
        with self.db:
            if targets is not None:
                self.db.execute("DELETE FROM subscriptions WHERE user_id=?",(id,))
                self.db.executemany("INSERT INTO subscriptions VALUES(?,?)",((id,t) for t in sorted(set(targets))))
            if zone is not None:
                self.db.execute("UPDATE users SET zone=? WHERE id=?",(zone,id))
            if hour != "unchanged":
                self.db.execute("UPDATE users SET hour=? WHERE id=?",(hour,id))

    def scheduled(self):
        return self.db.execute("SELECT id,zone,hour,last_sent FROM users WHERE hour IS NOT NULL").fetchall()

    def sent(self,id,day):
        with self.db:
            self.db.execute("UPDATE users SET last_sent=? WHERE id=?",(day,id))

