"""Деньги: цены моделей, стоимость ответа, дневной и недельный лимит."""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class Price:
    """Доллары за миллион токенов."""

    input: float
    output: float
    read: float  # чтение из кэша

    # Запись в кэш дороже обычного входа: на 5 минут в 1,25 раза, на час вдвое.


@dataclass(frozen=True)
class Model:
    name: str
    note: str
    price: Price
    long_price: Price | None = None  # если на входе больше 100 000 токенов
    fallback: bool = True  # умеет ли API сам передать отказ запасной модели


# Цены на декабрь 2026: https://platform.claude.com/docs/en/about-claude/pricing
MODELS = {
    "claude-opus-5-6": Model("Opus 5.6", "самая сильная", Price(4, 20, 0.20)),
    "claude-sonnet-5-6": Model("Sonnet 5.6", "вдвое дешевле", Price(2, 10, 0.10)),
    "claude-haiku-5-5": Model(
        "Haiku 5.5", "самая дешёвая", Price(0.10, 0.50, 0.01), Price(0.50, 2.50, 0.05), fallback=False
    ),
}
# Запасные модели, на которые API переводит отказы. Длинные имена раньше коротких.
OTHER_PRICES = {
    "claude-opus-5-5": Price(4, 20, 0.20),
    "claude-sonnet-5-5": Price(2, 10, 0.10),
    "claude-opus-4-8": Price(5, 25, 0.50),
    "claude-sonnet-5": Price(2, 10, 0.20),
    "claude-opus-5": Price(5, 25, 0.50),
}
UNKNOWN_PRICE = Price(10, 50, 1.0)  # незнакомую модель считаем по самой высокой цене


def price_of(model: str, prompt_tokens: int = 0) -> Price:
    for name, known in MODELS.items():
        if model.startswith(name):
            return known.long_price if known.long_price and prompt_tokens > 100_000 else known.price
    for name, price in OTHER_PRICES.items():
        if model.startswith(name):
            return price
    return UNKNOWN_PRICE


def prompt_tokens(usage: dict) -> int:
    names = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    return sum(usage.get(name) or 0 for name in names)


def _step_cost(usage: dict, model: str, hour_cache: bool) -> float:
    price = price_of(model, prompt_tokens(usage))
    written = usage.get("cache_creation_input_tokens") or 0
    parts = usage.get("cache_creation") or {}
    for_hour, short = parts.get("ephemeral_1h_input_tokens") or 0, parts.get("ephemeral_5m_input_tokens") or 0
    if for_hour + short != written:  # разбивка бывает неполной, тогда верим запросу
        for_hour, short = (written, 0) if hour_cache else (0, written)
    return (
        (usage.get("input_tokens") or 0) * price.input
        + (usage.get("cache_read_input_tokens") or 0) * price.read
        + short * price.input * 1.25
        + for_hour * price.input * 2
        + (usage.get("output_tokens") or 0) * price.output
    ) / 1e6


def cost(usage: dict, model: str, hour_cache: bool = True) -> float:
    """Стоимость ответа. В iterations лежат все шаги: работа в песочнице и отказавшая модель."""
    steps = sum(_step_cost(step, step.get("model") or model, hour_cache) for step in usage.get("iterations") or [])
    return max(_step_cost(usage, model, hour_cache), steps)


def usd(amount: float) -> str:
    return f"${amount:.2f}" if amount == 0 or amount >= 0.1 else f"${amount:.3f}"


@dataclass(frozen=True)
class Period:
    name: str  # day или week
    starts: datetime
    ends: datetime
    spent: float
    limit: float

    @property
    def percent(self) -> int:
        return math.floor(self.spent / self.limit * 100 + 1e-9)

    @property
    def over(self) -> bool:
        return self.spent >= self.limit

    @property
    def left(self) -> float:
        return self.limit - self.spent


class Limits:
    def __init__(self, store, config):
        self.store = store
        self.points = config.points
        self.zone = timezone(timedelta(hours=config.utc_offset))
        self._default = [config.day_usd, config.week_usd]

    def now(self) -> datetime:
        return datetime.now(self.zone)

    def state(self) -> tuple[Period, Period]:
        day_limit, week_limit = self.store.get("limits", self._default)
        today = self.now().replace(hour=0, minute=0, second=0, microsecond=0)
        monday = today - timedelta(days=today.weekday())
        return (
            Period("day", today, today + timedelta(days=1), self.store.spent(today.timestamp()), day_limit),
            Period("week", monday, monday + timedelta(days=7), self.store.spent(monday.timestamp()), week_limit),
        )

    def left(self) -> float:
        return min(period.left for period in self.state())

    def change(self, day: float, week: float) -> None:
        self.store.set("limits", [day, week])
        # Уже пройденные при новом лимите точки не повторяем: их видно в ответе на /limit.
        self.store.set("told", {p.name: [p.starts.isoformat(), self._reached(p)] for p in self.state()})

    def news(self) -> str:
        """Сообщение, если дневной или недельный расход прошёл новую точку. Иначе пустая строка."""
        told = self.store.get("told", {})
        fresh = []
        for period in self.state():
            start, point = told.get(period.name, ["", 0])
            reached = self._reached(period)
            if reached > (point if start == period.starts.isoformat() else 0):
                fresh.append((period, reached))
                told[period.name] = [period.starts.isoformat(), reached]
        if not fresh:
            return ""
        self.store.set("told", told)
        if any(point == 100 for _, point in fresh):
            return self.closed()
        names = {"day": "дневного", "week": "недельного"}
        parts = " и ".join(f"{point}% {names[period.name]}" for period, point in fresh)
        return f"🟡 Потрачено {parts} лимита.\n{self.table()}"

    def table(self) -> str:
        day, week = self.state()
        return (
            f"Сегодня: {usd(day.spent)} из {usd(day.limit)} ({day.percent}%)\n"
            f"Неделя с {week.starts:%d.%m}: {usd(week.spent)} из {usd(week.limit)} ({week.percent}%)"
        )

    def closed(self) -> str:
        """Сообщение о том, что лимит исчерпан и бот не отвечает до его обновления."""
        _, week = self.state()
        if week.over:
            head = f"🔴 Недельный лимит исчерпан. Отвечать начну в понедельник, {week.ends:%d.%m}."
        else:
            head = "🔴 Дневной лимит исчерпан. Отвечать начну после полуночи."
        return f"{head}\n{self.table()}\nПродолжить сейчас: {self.higher()}"

    def higher(self) -> str:
        """Команда, которая поднимает мешающий лимит."""
        day, week = self.state()
        least = min(day.left, week.left)
        raise_day, raise_week = (p.left == least or p.percent >= 80 for p in (day, week))
        new_day = math.ceil(max(day.limit, day.spent)) + 1 if raise_day else day.limit
        new_week = math.ceil(max(week.limit, week.spent)) + 5 if raise_week else week.limit
        return f"<code>/limit {new_day:g} {new_week:g}</code>"

    def _reached(self, period: Period) -> int:
        return max((point for point in self.points if period.percent >= point), default=0)
