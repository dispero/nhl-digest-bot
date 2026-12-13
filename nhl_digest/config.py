from dataclasses import dataclass
from os import environ
from pathlib import Path


@dataclass(frozen=True)
class Config:
    db: str
    key: str
    folder: str
    token: str
    editor_model: str

    @classmethod
    def load(cls):
        values = {}
        if Path(".env").exists():
            for line in Path(".env").read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip('"').strip("'")
        values.update(environ)
        return cls(values.get("DB_PATH", "data/digest.sqlite3"), values.get("YANDEX_API_KEY", ""),
                   values.get("YANDEX_FOLDER_ID", ""), values.get("TELEGRAM_BOT_TOKEN", ""),
                   values.get("EDITOR_MODEL", "yandexgpt-5.1"))
