"""Запросы к Claude: ответ по мере написания, учёт расхода, песочница, сжатие длинных чатов."""

import asyncio
import base64
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import anthropic
import httpx2

from .money import MODELS, cost, price_of, prompt_tokens
from .render import parse

log = logging.getLogger("bot.claude")

SYSTEM = (Path(__file__).parent / "prompt.md").read_text("utf-8")
TOOLS = [{"type": "code_execution_20260521", "name": "code_execution"}]
FALLBACK_BETA = "server-side-fallback-2026-07-01"
PROMPT_TOKENS = 2500  # указания модели и описание песочницы
BYTES_PER_TOKEN = 3.5  # в среднем для текста и кода
MAX_PAUSES = 6  # сколько раз продолжаем ответ, который API поставил на паузу

SHORTEN = """<bot>This conversation has become long. Everything above except the user's last {kept} message(s) \
and your replies to them will be removed from your memory and replaced by the summary you write now. Write it in the language \
of the conversation, up to 500 words: what the user wants, facts, numbers, decisions, the user's \
preferences, names of the files made and what is in them, what is unfinished. Reply with the summary \
only: no title, no files, no sandbox.</bot>"""


@dataclass
class Answer:
    """Ответ, который пишется прямо сейчас."""

    container: str | None = None
    text: str = ""
    doing: str = ""  # чем занят Claude, если не пишет текст
    stop: str = ""  # end_turn, max_tokens, refusal, stopped, budget, error
    error: Exception | None = None
    served_by: str = ""  # запасная модель, если основная отказалась
    usd: float = 0.0
    tokens: int = 0
    blocks: list[dict] = field(default_factory=list)  # всё, что прислал API

    def history(self) -> list[dict]:
        """Блоки для памяти чата: текст и завершённая работа в песочнице, без размышлений."""
        results = {b["tool_use_id"] for b in self.blocks if b["type"].endswith("_tool_result")}
        uses = {b["id"] for b in self.blocks if b["type"] == "server_tool_use"}
        kept = []
        for block in self.blocks:
            kind = block["type"]
            if kind == "text" and block["text"].strip():
                kept.append({"type": "text", "text": block["text"]})
            elif kind == "server_tool_use" and block["id"] in results:
                kept.append(block)
            elif kind.endswith("_tool_result") and block["tool_use_id"] in uses:
                kept.append(block)
        return kept

    def files(self) -> list[str]:
        """Файлы, которые Claude оставил для пользователя в песочнице."""
        found = []
        for block in self.blocks:
            if block["type"] == "bash_code_execution_tool_result":
                found += [item["file_id"] for item in block["content"].get("content") or []]
        return list(dict.fromkeys(found))


class Meter:
    """Оценка расхода по ходу ответа. Точные цифры API присылает только в самом конце."""

    THINKING_SPEED = 70  # токенов в секунду: текст размышлений API не показывает

    def __init__(self, hour_cache: bool):
        self.usage: dict = {}
        self.model = ""
        self._hour_cache = hour_cache
        self._bytes = 0
        self._tools = 0
        self._thinking = 0.0
        self._thinking_since: float | None = None

    def feed(self, event) -> None:
        kind = event.type
        if kind == "message_start":
            self.usage, self.model = event.message.usage.to_dict(), event.message.model
        elif kind == "content_block_start":
            self._tools += event.content_block.type == "server_tool_use"
            self._thinking_since = time.monotonic() if event.content_block.type == "thinking" else None
        elif kind == "content_block_stop" and self._thinking_since is not None:
            self._thinking += time.monotonic() - self._thinking_since
            self._thinking_since = None
        elif kind == "text":
            self._bytes += len(event.text.encode())
        elif kind == "input_json":
            self._bytes += len(event.partial_json.encode())

    def usd(self) -> float:
        thinking = self._thinking + (time.monotonic() - self._thinking_since if self._thinking_since else 0)
        output = self._bytes / BYTES_PER_TOKEN + thinking * self.THINKING_SPEED
        # После каждого запуска кода модель перечитывает разговор из кэша.
        size = prompt_tokens(self.usage)
        rereading = self._tools * size * price_of(self.model, size).read / 1e6
        usage = {**self.usage, "iterations": None, "output_tokens": output}
        return cost(usage, self.model, self._hour_cache) + rereading


class Claude:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.api = anthropic.AsyncAnthropic(api_key=config.anthropic_key)

    async def close(self) -> None:
        await self.api.close()

    async def answer(self, chat, messages: list[dict], max_tokens: int, answer: Answer, budget: float) -> None:
        """Заполняет answer по мере написания. Отмена задачи означает «стоп» от пользователя."""
        request = self._request(chat, messages, max_tokens)
        try:
            for _ in range(MAX_PAUSES):
                message = await self._step_with_live_container(request, answer, chat["id"], budget)
                if message is None:
                    answer.stop = "budget"
                    break
                answer.stop = message.stop_reason or "end_turn"
                if answer.stop != "pause_turn":
                    break
                request["messages"] = [*request["messages"], {"role": "assistant", "content": message.content}]
                if answer.container:
                    request["container"] = answer.container
        except asyncio.CancelledError:
            answer.stop = "stopped"
        except (anthropic.APIError, httpx2.HTTPError) as error:
            answer.stop, answer.error = "error", error
        answer.doing = ""

    def _request(self, chat, messages: list[dict], max_tokens: int) -> dict:
        model = chat["model"]
        first = all(message["role"] == "user" for message in messages)
        request = {
            "model": model,
            "max_tokens": max_tokens,
            "system": SYSTEM,
            "tools": TOOLS,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "output_config": {"effort": self.config.effort},
            # Часовой кэш вдвое дороже при записи, но окупается, когда между сообщениями проходят минуты.
            "cache_control": {"type": "ephemeral"} if first else {"type": "ephemeral", "ttl": "1h"},
        }
        if chat["container"]:
            request["container"] = chat["container"]
        if model not in MODELS or MODELS[model].fallback:
            request |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        return request

    async def _step_with_live_container(self, request: dict, answer: Answer, chat: int, budget: float):
        try:
            return await self._step(request, answer, chat, budget)
        except anthropic.APIStatusError as error:
            # Песочница живёт 30 дней. Если её уже нет, начинаем с новой.
            if "container" not in request or "container" not in str(error).lower():
                raise
            log.info("container has expired, starting a new one")
            del request["container"]
            answer.container = None
            return await self._step(request, answer, chat, budget)

    async def _step(self, request: dict, answer: Answer, chat: int, budget: float):
        """Один запрос. Возвращает готовое сообщение или None, если ответ вышел за бюджет."""
        started = time.monotonic()
        hour_cache = "ttl" in request["cache_control"]
        meter, partial, final, row = Meter(hour_cache), None, None, None
        try:
            async with self.api.beta.messages.stream(**request) as stream:
                async for event in stream:
                    meter.feed(event)
                    partial = stream.current_message_snapshot
                    if event.type == "message_start":
                        row = self.store.add_spend(chat, meter.model, meter.usd())
                    self._show(event, answer)
                    if event.type == "content_block_stop" and answer.usd + meter.usd() > budget:
                        return None
                message = await stream.get_final_message()
                if message.stop_reason is None:
                    raise httpx2.RemoteProtocolError("the stream has ended early")
                final = message
                return final
        finally:
            if partial is not None:
                message = final or partial
                usage = message.usage.to_dict()
                spent = cost(usage, message.model, hour_cache) if final else meter.usd()
                self.store.update_spend(row, message.model, spent)
                self._collect(message, usage, spent, answer)
                log.info(
                    "chat %s: %s, prompt %s, output %s, $%.4f%s, %.1f s",
                    chat,
                    message.model,
                    prompt_tokens(usage),
                    usage.get("output_tokens"),
                    spent,
                    "" if final else " (estimate)",
                    time.monotonic() - started,
                )

    @staticmethod
    def _show(event, answer: Answer) -> None:
        if event.type == "text":
            answer.text += event.text
        elif event.type == "content_block_start":
            kind = event.content_block.type
            in_sandbox = kind == "server_tool_use" or kind.endswith("_tool_result")
            answer.doing = "⚙️ Работаю в песочнице…" if in_sandbox else ""
            if kind == "text" and answer.text:
                answer.text = answer.text.rstrip() + "\n\n"

    @staticmethod
    def _collect(message, usage: dict, spent: float, answer: Answer) -> None:
        answer.usd += spent
        answer.blocks += message.to_dict().get("content") or []
        if message.container:
            answer.container = message.container.id
        steps = usage.get("iterations") or [usage]
        answer.tokens = prompt_tokens(steps[-1]) + (steps[-1].get("output_tokens") or 0)
        for step in steps:
            if step.get("type") == "fallback_message":
                answer.served_by = step["model"]

    async def shorten(self, chat) -> bool:
        """Заменяет начало длинного разговора кратким содержанием, чтобы ответы не дорожали."""
        messages = self.store.messages(chat["id"])
        questions = [i for i, message in enumerate(messages) if message["role"] == "user"]
        for kept in (3, 2, 1):
            old = messages[: questions[-kept]] if len(questions) > kept else []
            size = max((message["total"] or 0 for message in old), default=0) - PROMPT_TOKENS
            # После сжатия разговор заново пишется в кэш. Это окупается, если убрать хотя бы половину.
            if size * 2 >= chat["tokens"]:
                break
        else:
            return False
        task = {"role": "user", "content": [{"type": "text", "text": SHORTEN.format(kept=kept)}]}
        answer = Answer(container=chat["container"])
        await self.answer(chat, [*messages, task], 6000, answer, budget=1.0)
        summary = parse(answer.text).text
        if answer.stop != "end_turn" or not summary:
            log.warning("could not shorten chat %s: %s", chat["id"], answer.error or answer.stop)
            return False
        text = f"<bot>The beginning of the conversation, shortened:</bot>\n{summary}"
        saved = size - int(len(text.encode()) / BYTES_PER_TOKEN)
        self.store.shorten(chat["id"], old[-1]["id"], [{"type": "text", "text": text}], saved)
        return True

    # --- файлы

    async def upload(self, chat: int, path: Path, name: str, mime: str) -> str:
        name = re.sub(r'[<>:"|?*\\/\x00-\x1f]', "_", name)[-200:]  # такие знаки в именах API не принимает
        with path.open("rb") as file:
            stored = await self.api.files.upload(file=(name, file, mime))
        self.store.add_file(chat, stored.id)
        return stored.id

    async def pdf_tokens(self, path: Path, model: str) -> int | None:
        """Сколько токенов займёт PDF целиком. None: Claude такой не прочитает, например из-за пароля."""
        data = base64.b64encode(path.read_bytes()).decode()
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}
        try:
            count = await self.api.messages.count_tokens(model=model, messages=[{"role": "user", "content": [block]}])
        except (anthropic.BadRequestError, anthropic.RequestTooLargeError) as error:
            log.info("a PDF goes to the sandbox only: %s", type(error).__name__)
            return None
        return count.input_tokens

    async def download(self, file_id: str, path: Path) -> str:
        """Скачивает файл из песочницы. Возвращает его имя."""
        info = await self.api.files.retrieve_metadata(file_id)
        async with self.api.files.with_streaming_response.download(file_id) as response:
            await response.stream_to_file(path)
        return Path(info.filename).name or "file"

    async def forget(self, files: list[str]) -> None:
        for file_id in files:
            try:
                await self.api.files.delete(file_id)
            except (anthropic.APIError, httpx2.HTTPError) as error:
                log.warning("could not delete a file: %s", type(error).__name__)


def explain(error: Exception) -> tuple[str, bool]:
    """Что сказать пользователю об ошибке и надо ли убрать его сообщение из памяти чата."""
    body = getattr(error, "body", None)
    about = body.get("error") if isinstance(body, dict) else None
    kind, detail = (about.get("type"), about.get("message")) if isinstance(about, dict) else ("", "")
    detail = str(detail or getattr(error, "message", "") or error)[:300]
    if "credit balance" in detail:
        return "На счёте Claude API кончились деньги. Пополните его на platform.claude.com и напишите «ещё раз».", False
    if "usage limits" in detail:
        return f"Достигнут предел расходов, который задан в консоли API: {detail}", False
    if isinstance(error, anthropic.AuthenticationError):
        return "Claude не принял ключ API. Создайте новый на platform.claude.com и впишите его на сервере.", False
    if kind == "rate_limit_error":
        return f"Claude просит подождать: {detail}\nНапишите «ещё раз» через минуту.", False
    if isinstance(error, (anthropic.BadRequestError, anthropic.RequestTooLargeError)):
        return f"Claude не принял это сообщение, в памяти чата его не будет. Причина: {detail}", True
    if isinstance(error, anthropic.APIStatusError) and 400 <= error.status_code < 500:
        return f"Claude вернул ошибку {error.status_code}: {detail}", False
    if isinstance(error, anthropic.APIStatusError):  # в том числе ошибка посреди ответа, у неё код 200
        return "Claude сейчас перегружен или недоступен. Напишите «ещё раз» через минуту.", False
    return "Связь с Claude оборвалась. Напишите «ещё раз».", False
