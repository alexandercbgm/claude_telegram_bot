"""Память бота в SQLite: чаты, переписка, расходы, настройки."""

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    thread    INTEGER UNIQUE,               -- тема Телеграма, если чат живёт в теме
    title     TEXT NOT NULL,
    named     INTEGER NOT NULL DEFAULT 0,   -- 1: название уже дала модель
    model     TEXT NOT NULL,
    container TEXT,                         -- песочница Claude этого чата
    tokens    INTEGER NOT NULL DEFAULT 0,   -- размер разговора после последнего ответа
    used      REAL NOT NULL,                -- когда чатом пользовались
    busy      TEXT                          -- куда отвечаем прямо сейчас
);
CREATE TABLE IF NOT EXISTS messages (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    chat    INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,                  -- блоки Messages API
    total   INTEGER                         -- у ответов: размер разговора вместе с ним, токенов
);
CREATE INDEX IF NOT EXISTS messages_by_chat ON messages(chat, id);
CREATE TABLE IF NOT EXISTS files (          -- файлы чата в хранилище Claude
    id   TEXT PRIMARY KEY,
    chat INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    at    REAL NOT NULL,
    chat  INTEGER,
    model TEXT NOT NULL,
    usd   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS spend_by_time ON spend(at);
"""


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # --- настройки

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    # --- чаты

    def new_chat(self, title: str, model: str, thread: int | None = None) -> int:
        return self.db.execute(
            "INSERT INTO chats (thread, title, model, used) VALUES (?, ?, ?, ?)",
            (thread, title, model, time.time()),
        ).lastrowid

    def chat(self, chat: int | None) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM chats WHERE id = ?", (chat,)).fetchone()

    def chat_in(self, thread: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM chats WHERE thread = ?", (thread,)).fetchone()

    def chats(self, limit: int, offset: int = 0) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM chats ORDER BY used DESC, id DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def chats_count(self) -> int:
        return self.db.execute("SELECT count(*) FROM chats").fetchone()[0]

    def busy_chats(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM chats WHERE busy IS NOT NULL").fetchall()

    def update_chat(self, chat: int, **values) -> None:
        names = ", ".join(f"{name} = ?" for name in values)
        self.db.execute(f"UPDATE chats SET {names} WHERE id = ?", (*values.values(), chat))

    def delete_chat(self, chat: int) -> list[str]:
        """Удаляет чат с перепиской. Возвращает номера его файлов в хранилище Claude."""
        files = [row["id"] for row in self.db.execute("SELECT id FROM files WHERE chat = ?", (chat,))]
        self.db.execute("DELETE FROM files WHERE chat = ?", (chat,))
        self.db.execute("DELETE FROM chats WHERE id = ?", (chat,))
        return files

    def add_file(self, chat: int, file: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO files VALUES (?, ?)", (file, chat))

    # --- переписка

    def add_message(self, chat: int, role: str, content: list[dict], total: int | None = None) -> int:
        return self.db.execute(
            "INSERT INTO messages (chat, role, content, total) VALUES (?, ?, ?, ?)",
            (chat, role, json.dumps(content, ensure_ascii=False), total),
        ).lastrowid

    def delete_message(self, message: int) -> None:
        self.db.execute("DELETE FROM messages WHERE id = ?", (message,))

    def messages(self, chat: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM messages WHERE chat = ? ORDER BY id", (chat,))
        return [dict(row) | {"content": json.loads(row["content"])} for row in rows]

    def shorten(self, chat: int, last: int, content: list[dict], saved: int) -> None:
        """Заменяет начало переписки, по сообщение last включительно, одним сообщением. saved: сколько это токенов."""
        self.db.execute("DELETE FROM messages WHERE chat = ? AND id < ?", (chat, last))
        self.db.execute("UPDATE messages SET total = total - ? WHERE chat = ?", (saved, chat))
        self.db.execute("UPDATE chats SET tokens = tokens - ? WHERE id = ?", (saved, chat))
        self.db.execute(
            "UPDATE messages SET role = 'user', content = ?, total = NULL WHERE id = ?",
            (json.dumps(content, ensure_ascii=False), last),
        )

    # --- расходы

    def add_spend(self, chat: int | None, model: str, usd: float) -> int:
        return self.db.execute(
            "INSERT INTO spend (at, chat, model, usd) VALUES (?, ?, ?, ?)", (time.time(), chat, model, usd)
        ).lastrowid

    def update_spend(self, row: int, model: str, usd: float) -> None:
        self.db.execute("UPDATE spend SET model = ?, usd = ? WHERE id = ?", (model, usd, row))

    def spent(self, since: float) -> float:
        return self.db.execute("SELECT total(usd) FROM spend WHERE at >= ?", (since,)).fetchone()[0]
