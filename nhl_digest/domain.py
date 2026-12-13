from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
NEWS_WINDOW = timedelta(hours=24)
HISTORY_WINDOW = timedelta(hours=72)
RESULTS_WINDOW = timedelta(hours=24)

def now():
    return datetime.now(UTC)

def iso(dt):
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()

def parse_date(s):
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        raise ValueError("timezone required")
    return d.astimezone(UTC)

@dataclass(frozen=True)
class Competition:
    id: str
    sport: str
    name: str
    kind: str = "league"

@dataclass(frozen=True)
class Team:
    id: str
    code: str
    name: str
    aliases: tuple = ()

@dataclass(frozen=True)
class Goal:
    team: str
    period: str
    time: str
    scorer: str
    assists: tuple[str, ...] = ()

@dataclass(frozen=True)
class Match:
    id: str
    competition: str
    season: str
    stage: str
    start: str
    away: str
    home: str
    away_score: int | None
    home_score: int | None
    status: str
    detail: str = ""
    goals: tuple[Goal, ...] | None = None

@dataclass(frozen=True)
class Article:
    id: str
    title: str
    url: str
    published: str
    description: str = ""
    source: str = ""
    body: str = ""
    teams: tuple[str, ...] = ()
    inspected: bool = False

@dataclass(frozen=True)
class Decision:
    status: str
    code: str
    reason: str | None = None
    duplicate_of: str | None = None


@dataclass(frozen=True)
class Card:
    id: str
    title: str
    summary: str
    published: str
    teams: tuple
    article_ids: tuple
    player: str | None = None
    event_key: str = ""
    chain_key: str = ""
    actor: str = ""
    action: str = ""
    target: str = ""
    kind: str = ""
    evidence: str = ""
    league_wide: bool = True

