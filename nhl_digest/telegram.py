import logging
import re
import time
from html import escape
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .domain import Team, now
from .net import request, ServiceError
from .service import digest

log=logging.getLogger(__name__)

class Telegram:
    def __init__(self,token):
        if not token or ":" not in token or not token.split(":",1)[0].isdigit() or not all(c.isascii() and (c.isalnum() or c in "_-") for c in token.split(":",1)[1]):
            raise ValueError("Нужен корректный TELEGRAM_BOT_TOKEN")
        self.base=f"https://api.telegram.org/bot{token}/"

    def call(self,op,data):
        r=request(self.base+op,"Telegram",data,timeout=22)
        if not r.get("ok"):
            raise ServiceError("Telegram","операция не выполнена")
        return r["result"]

    def register_commands(self):
        entries=(
            ("digest","Показать сводку по подпискам"),
            ("follow","Выбрать команды, например /follow MTL PIT"),
            ("teams","Посмотреть коды команд НХЛ"),
            ("settings","Показать подписки и настройки"),
            ("timezone","Установить часовой пояс, например /timezone Europe/Moscow"),
            ("daily","Настроить рассылку, например /daily 9 или /daily off"),
            ("help","Открыть справку по командам"),
            ("start","Начать работу с ботом"),
        )
        self.call("setMyCommands",{
            "commands":[{"command":command,"description":description} for command,description in entries],
        })

    def send(self,id,text):
        for chunk in split_text(text):
            self.call("sendMessage",{
                "chat_id":id,"text":format_links(chunk),"parse_mode":"HTML",
                "link_preview_options":{"is_disabled":True},
            })


def format_links(text):
    lines=[]
    for line in text.split("\n"):
        title=re.fullmatch(r"\*\*(.+)\*\*",line)
        if title:
            lines.append(f"<b>{escape(title[1],quote=False)}</b>")
            continue
        if line.startswith(("https://","http://")) and not any(c.isspace() for c in line):
            try:
                host=urlsplit(line).hostname
            except ValueError:
                host=None
            if host:
                label=escape(host.removeprefix("www."))
                lines.append(f'<a href="{escape(line)}">{label}</a>')
                continue
        lines.append(escape(line,quote=False))
    return "\n".join(lines)

def split_text(text,max_len=1700):
    chunks=[]
    while len(text)>max_len:
        split=text.rfind("\n",0,max_len)
        if split<=0:
            split=max_len
        chunks.append(text[:split])
        text=text[split:].lstrip("\n")
    return chunks+([text] if text else [])

HELP="""Я собираю персональную сводку НХЛ.
/teams — коды команд
/settings — текущие настройки
/follow PIT WSH — выбрать команды (заменяет список)
/follow NHL — вся лига
/timezone Europe/Moscow — часовой пояс
/daily 9 — присылать сводку ежедневно в 09:00
/daily off — отключить рассылку
/digest — показать сводку"""

def command(store,id,text,at,warnings,*,editor=None):
    parts=text.strip().split()
    if not parts or not parts[0].startswith("/"):
        return None
    cmd=parts[0].split("@")[0].lower()
    args=parts[1:]
    if cmd=="/start" or cmd=="/help":
        store.user(id)
        return HELP
    if cmd=="/digest":
        return digest(store,id,at,warnings=warnings,editor=editor)
    if cmd=="/teams":
        return "\n".join(f"{t.code} — {t.name}" for t in sorted(store.all(Team),key=lambda t:t.code)) or "Справочник пока недоступен."
    if cmd=="/settings":
        zone,hour,_=store.user(id)
        return f"Подписки: {', '.join(sorted(store.prefs(id))) or 'вся НХЛ'}\nЧасовой пояс: {zone}\nРассылка: "+(f"{hour:02d}:00" if hour is not None else "отключена")
    if cmd=="/follow":
        mp={t.code.upper():t.id for t in store.all(Team)}
        codes=[a.upper() for a in args]
        if not codes or any(c not in mp and c!="NHL" for c in codes):
            return "Укажи коды из /teams, например /follow PIT WSH, или /follow NHL."
        store.configure(id,targets=["nhl" if c=="NHL" else mp[c] for c in codes])
        return "Подписки сохранены: "+", ".join(codes)
    if cmd=="/timezone":
        if len(args)!=1:
            return "Пример: /timezone Europe/Moscow"
        try:
            ZoneInfo(args[0])
        except (ValueError,ZoneInfoNotFoundError):
            return "Неизвестный часовой пояс. Пример: Europe/Moscow"
        store.configure(id,zone=args[0])
        return f"Часовой пояс: {args[0]}"
    if cmd=="/daily":
        if len(args)!=1 or (args[0]!="off" and args[0] not in {str(i) for i in range(24)}):
            return "Пример: /daily 9. Отключение: /daily off."
        store.configure(id,hour=None if args[0]=="off" else int(args[0]))
        return "Рассылка отключена." if args[0]=="off" else f"Сводка будет приходить в {int(args[0]):02d}:00 по твоему часовому поясу."
    return "Неизвестная команда. Список: /help"

def run(bot, store, pipeline):
    offset = None
    while True:
        try:
            updates = bot.call("getUpdates", {"offset": offset, "timeout": 15, "allowed_updates": ["message"]})
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message", {})
                chat = message.get("chat", {})
                text = message.get("text", "").strip()
                if chat.get("type") != "private" or not text:
                    continue
                user_id = chat["id"]
                at = now()
                warnings = []
                if text.split(maxsplit=1)[0].split("@")[0].lower() == "/digest":
                    warnings = pipeline.refresh(at, store.prefs(user_id) or {"nhl"})
                reply = command(store, user_id, text, at, warnings, editor=pipeline.editor)
                if reply:
                    try:
                        bot.send(user_id, reply)
                    except ServiceError as exc:
                        log.warning("%s", exc)
            at = now()
            due = []
            for user_id, zone, hour, sent in store.scheduled():
                local = at.astimezone(ZoneInfo(zone))
                day = local.date().isoformat()
                if local.hour == hour and sent != day:
                    due.append((user_id, day))
            if due:
                targets = set().union(*(store.prefs(user_id) or {"nhl"} for user_id, _ in due))
                warnings = pipeline.refresh(at, targets)
                for user_id, day in due:
                    try:
                        bot.send(user_id, digest(store, user_id, at, warnings=warnings, editor=pipeline.editor))
                        store.sent(user_id, day)
                    except ServiceError as exc:
                        log.warning("%s", exc)
        except ServiceError as exc:
            log.warning("%s", exc)
            time.sleep(5)
