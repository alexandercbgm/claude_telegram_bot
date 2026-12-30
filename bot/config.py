"""Настройки из переменных окружения. На сервере их хранит /etc/claude-bot.env."""

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


def _points(text: str) -> tuple[int, ...]:
    points = {int(part) for part in text.split(",") if part.strip()} | {100}
    if min(points) < 1 or max(points) > 100:
        raise ValueError(text)
    return tuple(sorted(points))


def _money(text: str) -> float:
    amount = float(text)
    if not 0 < amount < 1_000_000:
        raise ValueError(text)
    return amount


@dataclass(frozen=True)
class Config:
    telegram_token: str
    anthropic_key: str
    pair_code: str = ""
    data_dir: Path = Path("data")
    utc_offset: float = 0.0
    day_usd: float = 1.0
    week_usd: float = 5.0
    points: tuple[int, ...] = (50, 80, 100)
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    max_tokens: int = 20_000
    context_tokens: int = 30_000
    telegram_api: str = "https://api.telegram.org"

    @classmethod
    def from_env(cls, env=os.environ) -> "Config":
        names = {
            "telegram_token": ("TELEGRAM_BOT_TOKEN", str),
            "anthropic_key": ("ANTHROPIC_API_KEY", str),
            "pair_code": ("PAIR_CODE", str),
            "data_dir": ("STATE_DIRECTORY", Path),
            "utc_offset": ("UTC_OFFSET", float),
            "day_usd": ("LIMIT_DAY_USD", _money),
            "week_usd": ("LIMIT_WEEK_USD", _money),
            "points": ("LIMIT_POINTS", _points),
            "model": ("MODEL", str),
            "effort": ("EFFORT", str),
            "max_tokens": ("MAX_TOKENS", int),
            "context_tokens": ("CONTEXT_TOKENS", int),
            "telegram_api": ("TELEGRAM_API", str),
        }
        values = {}
        for field, (name, kind) in names.items():
            raw = env.get(name, "").strip()
            if not raw:
                continue
            try:
                values[field] = kind(raw)
            except ValueError:
                raise ConfigError(f"{name}: bad value") from None
        for field in ("telegram_token", "anthropic_key"):
            if field not in values:
                raise ConfigError(f"{names[field][0]} is not set")
        return cls(**values)
