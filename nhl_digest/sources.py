import re
from datetime import datetime, timedelta
from html import unescape
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from .domain import Competition, Team, Match, Goal, iso
from .net import request

NHL = Competition("nhl", "hockey", "НХЛ")
NHL_BASE = "https://api-web.nhle.com/v1"
RU = dict(zip(
    "ANA BOS BUF CAR CBJ CGY CHI COL DAL DET EDM FLA LAK MIN MTL NJD NSH NYI NYR OTT PHI PIT SEA SJS STL TBL TOR UTA VAN VGK WPG WSH".split(),
    "Анахайм|Бостон|Баффало|Каролина|Коламбус|Калгари|Чикаго|Колорадо|Даллас|Детройт|Эдмонтон|Флорида|Лос-Анджелес|Миннесота|Монреаль|Нью-Джерси|Нэшвилл|Айлендерс|Рейнджерс|Оттава|Филадельфия|Питтсбург|Сиэтл|Сан-Хосе|Сент-Луис|Тампа|Торонто|Юта|Ванкувер|Вегас|Виннипег|Вашингтон".split("|")
))

def clean(s):
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", s or "")).split())

def canonical(url):
    try:
        p = urlsplit(url.strip())
        if p.scheme not in ("http","https") or not p.hostname or p.username or p.password:
            return ""
        q = urlencode(sorted((k,v) for k,v in parse_qsl(p.query) if not k.startswith("utm_") and k not in ("from","ref","fbclid")))
        return urlunsplit((p.scheme,p.netloc.lower(),p.path or "/",q,""))
    except ValueError:
        return ""

class NhlProvider:
    def collect(self,at):
        teams, matches = {}, {}
        for offset in (-7,0,7):
            day = (at + timedelta(days=offset)).date()
            bulk = request(f"{NHL_BASE}/schedule/{day}", "NHL API")
            for d in bulk.get("gameWeek", []):
                for game in d.get("games", []):
                    try:
                        a,h=(game[k] for k in ("awayTeam","homeTeam"))
                        for t in (a,h):
                            code=t["abbrev"]
                            ru=RU.get(code, code)
                            nick=t.get("commonName",{}).get("default","")
                            place=t.get("placeName",{}).get("default","")
                            eng=(place+" "+nick).strip()
                            teams[code]=Team("nhl:"+code,code,ru,tuple(dict.fromkeys(x for x in (ru,eng,nick) if x)))
                        state=game.get("gameState")
                        status={"OFF":"final","FINAL":"final","LIVE":"live","CRIT":"live","FUT":"scheduled","PRE":"scheduled"}.get(state,"unknown")
                        if game.get("gameScheduleState","OK") != "OK":
                            status="changed"
                        extra=game.get("gameOutcome") or game.get("periodDescriptor") or {}
                        detail={"OT":"ОТ","SO":"Б"}.get(extra.get("lastPeriodType",extra.get("periodType")),"")
                        m=Match("nhl:"+str(game["id"]), "nhl", str(game.get("season","")),
                            {1:"предсезонка",2:"регулярный сезон",3:"плей-офф"}.get(game.get("gameType"),""),
                            iso(datetime.fromisoformat(game["startTimeUTC"])), "nhl:"+a["abbrev"],"nhl:"+h["abbrev"],
                            a.get("score"),h.get("score"),status,detail)
                        matches[m.id]=m
                    except (KeyError,ValueError,TypeError):
                        continue
        for code, name in RU.items():
            teams.setdefault(code,Team("nhl:"+code,code,name,(name,)))
        return list(teams.values()),list(matches.values())

    def collect_goals(self, match):
        game_id=match.id.removeprefix("nhl:")
        data=request(f"{NHL_BASE}/gamecenter/{game_id}/landing","NHL API")
        goals=[]
        for period in data["summary"]["scoring"]:
            desc=period["periodDescriptor"]
            if desc.get("periodType")=="SO":
                continue
            number=desc["number"]
            label=f"{number}-й период"
            if desc.get("periodType")=="OT":
                label="ОТ" if number==4 else f"{number-3}-й ОТ"
            for entry in period["goals"]:
                goals.append(Goal(
                    entry["teamAbbrev"]["default"],label,entry["timeInPeriod"],
                    entry["name"]["default"],tuple(p["name"]["default"] for p in entry.get("assists",[]))
                ))
        return tuple(goals)
