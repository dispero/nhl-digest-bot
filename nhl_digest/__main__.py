import argparse
import logging

from .agent import NewsEditor, Yandex
from .config import Config
from .domain import Team, now
from .feeds import PublisherFeeds
from .net import ServiceError
from .service import Pipeline, digest
from .sources import NHL, NhlProvider, RU
from .store import Store
from .telegram import Telegram, run


def main():
    parser = argparse.ArgumentParser(description="Сводки НХЛ")
    parser.add_argument("mode", choices=("bot", "live"), nargs="?", default="bot")
    parser.add_argument("--team", nargs="+", help="Коды команд для вывода в консоль, например PIT WSH")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    cfg = Config.load()
    if not (cfg.key and cfg.folder):
        parser.error("В .env нужны YANDEX_API_KEY и YANDEX_FOLDER_ID")
    if args.mode == "bot" and not cfg.token:
        parser.error("В .env нужен TELEGRAM_BOT_TOKEN от BotFather")
    if any(code.upper() not in RU and code.upper() != "NHL" for code in args.team or ()):
        parser.error("Неизвестный код команды")
    store = Store(cfg.db)
    saved = {team.code for team in store.all(Team)}
    store.put(Team("nhl:" + code, code, name, (name,)) for code, name in RU.items() if code not in saved)
    pipeline = Pipeline(store, NhlProvider(), PublisherFeeds(), NewsEditor(Yandex(cfg)))
    if args.mode == "live":
        targets = {NHL.id if code.upper() == "NHL" else "nhl:" + code.upper() for code in args.team or ("NHL",)}
        at = now()
        warnings = pipeline.refresh(at, targets)
        print(digest(store, None, at, warnings=warnings, targets=targets, editor=pipeline.editor))
        return
    bot = Telegram(cfg.token)
    try:
        bot.register_commands()
    except ServiceError as exc:
        logging.warning("Не удалось обновить подсказки команд: %s", exc)
    run(bot, store, pipeline)


if __name__ == "__main__":
    main()
