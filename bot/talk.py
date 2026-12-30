"""Один чат: собирает сообщения пользователя, получает ответ Claude и отправляет его в Телеграм."""

import asyncio
import html
import json
import logging
import random
import tempfile
import time
from pathlib import Path

import anthropic
import httpx2

from .claude import PROMPT_TOKENS, Answer, explain
from .money import MODELS, price_of, usd
from .render import Reply, draft, parse
from .telegram import Place, TelegramError

log = logging.getLogger("bot.talk")

QUIET = 0.7  # столько ждём продолжения: альбом и длинный текст приходят несколькими сообщениями
SHORTEN_COST = 0.15  # столько, с запасом, стоит сжатие длинного чата
CACHE_LIFE = 55 * 60  # пока кэш жив, старая часть разговора стоит в десятки раз дешевле
DOWNLOAD_LIMIT = 20 * 2**20  # больше Телеграм ботам не отдаёт
IMAGE_LIMIT = 5 * 2**20
INLINE_LIMIT = 30_000  # текстовые файлы до этого размера Claude видит целиком, большие идут в песочницу
IMAGES = ("image/jpeg", "image/png", "image/gif", "image/webp")
TEXT_FILES = tuple(
    ".txt .md .csv .tsv .json .xml .yaml .yml .toml .ini .cfg .conf .log .sql .py .js .ts .html .css "
    ".sh .java .kt .c .h .cpp .cs .go .rs .rb .php .r .tex .srt".split()
)


class Refused(Exception):
    """Сообщение нельзя передать Claude. Текст ошибки (HTML) показываем пользователю."""


class Talk:
    def __init__(self, bot, chat: int):
        self.bot = bot
        self.chat = chat
        self.draft_id = 0
        self.writing = False
        self._inbox: list[tuple[Place, dict]] = []
        self._loop: asyncio.Task | None = None
        self._request: asyncio.Task | None = None
        self._stopped = False
        self._cached = ("", 0.0)  # какая модель и когда последний раз читала этот разговор

    def put(self, place: Place, message: dict) -> None:
        self._inbox.append((place, message))
        if self._loop is None or self._loop.done():
            self._loop = asyncio.create_task(self._run())

    def stop(self) -> bool:
        """Останавливает ответ, который пишется сейчас."""
        if not self.writing:
            return False
        self._stopped = True
        if self._request:
            self._request.cancel()
        return True

    async def finished(self) -> None:
        if self._loop:
            await asyncio.wait({self._loop})

    async def _run(self) -> None:
        while self._inbox:
            count = 0
            while count != len(self._inbox):
                count = len(self._inbox)
                await asyncio.sleep(QUIET)
            batch, self._inbox = self._inbox, []
            place = batch[-1][0]
            try:
                await self._reply(place, batch)
            except Exception as error:
                log.exception("chat %s: reply failed", self.chat)
                try:
                    await self.bot.send.say(place, f"Ошибка в самом боте: {type(error).__name__}. Напишите «ещё раз».")
                except (TelegramError, httpx2.TransportError):
                    log.error("chat %s: could not report the failure", self.chat)

    async def _reply(self, place: Place, batch: list[tuple[Place, dict]]) -> None:
        bot = self.bot
        chat = bot.store.chat(self.chat)
        if chat is None:
            return
        batch = bot.held.pop(self.chat, []) + batch
        if bot.limits.left() <= 0:
            bot.held[self.chat] = batch
            await bot.send.say(place, f"{bot.limits.closed()}\nКогда поднимете лимит, отвечу и на это сообщение.")
            return

        answer = Answer(container=chat["container"])
        self.writing, self._stopped = True, False
        bot.store.update_chat(self.chat, busy=json.dumps([place.chat, place.thread]), used=time.time())
        preview = asyncio.create_task(self._preview(place, answer))
        try:
            question, max_tokens = await self._ask(chat, batch, answer)
        except Refused as refusal:
            await self._end(preview)
            await bot.send.say(place, str(refusal))
            return
        finally:
            await self._end(preview)
        if bot.store.chat(self.chat) is None:  # чат удалили, пока писался ответ
            return

        self._remember(question, answer)
        await self._deliver(place, chat, answer, max_tokens)
        await self._tell_news(place)
        long = answer.stop == "end_turn" and answer.tokens > bot.config.context_tokens
        if long and bot.limits.left() > SHORTEN_COST:
            await self._shorten(place)

    async def _tell_news(self, place: Place) -> None:
        if news := self.bot.limits.news():
            await self.bot.send.say(place, news)

    async def _shorten(self, place: Place) -> None:
        """Сжимает начало длинного чата сразу после ответа, пока разговор в кэше и читать его дёшево."""
        bot = self.bot
        preview = asyncio.create_task(self._preview(place, Answer(doing="Сжимаю начало длинного чата…")))
        try:
            done = await bot.claude.shorten(bot.store.chat(self.chat))
        finally:
            await self._end(preview)
        if done:
            self._cached = ("", 0.0)
            await bot.send.say(place, "Чат стал длинным, поэтому его начало я сжал в краткое содержание.")
        await self._tell_news(place)

    async def _end(self, preview: asyncio.Task) -> None:
        preview.cancel()
        await asyncio.gather(preview, return_exceptions=True)
        self.writing = False
        self.bot.store.update_chat(self.chat, busy=None)

    # --- вопрос

    async def _ask(self, chat, batch: list, answer: Answer) -> tuple[int, int]:
        bot = self.bot
        content = await self._content([message for _, message in batch])
        question = bot.store.add_message(self.chat, "user", content)
        history = bot.store.messages(self.chat)
        try:
            max_tokens, budget = await self._afford(chat, history)
        except Refused:
            bot.store.delete_message(question)
            raise
        if self._stopped:
            answer.stop = "stopped"
            return question, max_tokens
        self._request = asyncio.create_task(bot.claude.answer(chat, history, max_tokens, answer, budget))
        try:
            await self._request
        finally:
            self._request = None
        return question, max_tokens

    async def _content(self, messages: list[dict]) -> list[dict]:
        """Сообщения Телеграма → блоки Messages API: сначала файлы, потом текст."""
        blocks, texts = [], []
        for message in messages:
            text = message.get("text") or message.get("caption") or ""
            if origin := message.get("forward_origin"):
                text = f"[Переслано: {_author(origin)}]\n{text}"
            if quoted := _quoted(message):
                text = "\n".join(f"> {line}" for line in quoted.split("\n")) + f"\n{text}"
            file = message.get("document") or (message.get("photo") or [None])[-1]
            if file:
                attached, note = await self._attach(file, is_photo="photo" in message)
                blocks += attached
                text = f"{text}\n{note}" if note else text
            if text.strip():
                # Телеграм режет длинный текст по 4096 знаков: такие куски склеиваем без разрыва.
                joint = "" if texts and len(messages) > 1 and len(texts[-1]) >= 4000 else "\n\n"
                texts += [joint if texts else "", text]
        now = self.bot.limits.now()
        blocks.append({"type": "text", "text": f"<time>{now:%Y-%m-%d %H:%M %A}</time>\n{''.join(texts)}".strip()})
        return blocks

    async def _attach(self, file: dict, is_photo: bool) -> tuple[list[dict], str]:
        """Передаёт файл в хранилище Claude. Возвращает блоки и пометку для текста."""
        bot = self.bot
        name = file.get("file_name") or ("photo.jpg" if is_photo else "file")
        mime = "image/jpeg" if is_photo else (file.get("mime_type") or "application/octet-stream")
        if (file.get("file_size") or 0) > DOWNLOAD_LIMIT:
            raise Refused(f"Файл {html.escape(name)} больше 20 МБ, а такие Телеграм ботам не отдаёт.")
        with tempfile.TemporaryDirectory(dir=bot.config.data_dir) as folder:
            path = Path(folder) / "file"
            try:
                await bot.telegram.download(file["file_id"], path)
                size = path.stat().st_size
                if name.lower().endswith(TEXT_FILES) and size <= INLINE_LIMIT:
                    if (text := _decode(path.read_bytes())) is not None:
                        return [], f'<file name="{name}">\n{text}\n</file>'
                stored = await bot.claude.upload(self.chat, path, name, mime)
            except (TelegramError, httpx2.HTTPError, anthropic.APIError) as error:
                log.warning("could not take a file: %s", type(error).__name__)
                raise Refused(
                    f"Не получилось передать файл {html.escape(name)}. Пришлите сообщение ещё раз."
                ) from error
        source = {"type": "file", "file_id": stored}
        in_sandbox = {"type": "container_upload", "file_id": stored}
        note = f"[Файл: {name}]"
        if is_photo:
            return [{"type": "image", "source": source}], ""
        if mime in IMAGES and size <= IMAGE_LIMIT:
            return [{"type": "image", "source": source}, in_sandbox], note
        if mime == "application/pdf":
            return [{"type": "document", "source": source, "title": name}, in_sandbox], note
        return [in_sandbox], note

    async def _afford(self, chat, history: list[dict]) -> tuple[int, float]:
        """Сколько токенов и долларов можно потратить на ответ, чтобы не уйти за лимит."""
        bot = self.bot
        question = history[-1]["content"]
        new = len(json.dumps(question, ensure_ascii=False).encode()) / 3.5
        total = new + (chat["tokens"] or PROMPT_TOKENS)
        if any(block["type"] != "text" for block in question):
            try:
                total = await bot.claude.count(chat, history)
            except anthropic.BadRequestError as error:
                raise Refused(html.escape(explain(error)[0])) from error
            except (anthropic.APIError, httpx2.HTTPError) as error:
                log.warning("could not count tokens: %s", type(error).__name__)
                total += 5000
        price = price_of(chat["model"], int(total))
        model, read_at = self._cached
        cached = chat["tokens"] if model == chat["model"] and time.time() - read_at < CACHE_LIFE else 0
        reading = ((total - cached) * price.input * 2 + cached * price.read) / 1e6
        left = bot.limits.left()
        if reading > left:
            size = f"{int(total):,}".replace(",", " ")
            raise Refused(
                f"Только прочитать этот чат (≈{size} токенов) стоит {usd(reading)}, а до лимита осталось {usd(left)}. "
                f"Начните новый чат: /new. Или поднимите лимит: {bot.limits.higher()}"
            )
        affordable = int((left - reading) / price.output * 1e6)
        max_tokens = min(bot.config.max_tokens, max(affordable, 4000))
        return max_tokens, left + 4000 * price.output / 1e6

    # --- ответ

    async def _preview(self, place: Place, answer: Answer) -> None:
        """Показывает ответ, пока он пишется. Черновик живёт 30 секунд, поэтому обновляем его и без изменений."""
        self.draft_id = random.randrange(1, 2**31)
        shown, shown_at, drafts_work = None, 0.0, True
        while True:
            view = draft(answer.text, answer.doing)
            age = time.monotonic() - shown_at
            try:
                if not drafts_work:
                    if age > 5:
                        await self.bot.telegram.send(place, "sendChatAction", attempts=1, action="typing")
                        shown_at = time.monotonic()
                elif view != shown or age > 20:
                    await self.bot.telegram.send(
                        place, "sendMessageDraft", attempts=1, draft_id=self.draft_id, can_stop=True, **view
                    )
                    shown, shown_at = view, time.monotonic()
            except TelegramError as error:
                log.warning("preview: %s", error)
                if error.code == 429:
                    await asyncio.sleep(10)
                else:
                    drafts_work = False
            except httpx2.TransportError:
                pass
            await asyncio.sleep(1)

    def _remember(self, question: int, answer: Answer) -> None:
        store = self.bot.store
        rejected = answer.stop == "refusal" or (answer.error is not None and explain(answer.error)[1])
        if rejected:
            store.delete_message(question)
        elif content := answer.history():
            store.add_message(self.chat, "assistant", content)
        for file_id in answer.files():
            store.add_file(self.chat, file_id)
        values = {"container": answer.container, "used": time.time()}
        if answer.tokens and not rejected:
            values["tokens"] = answer.tokens
            self._cached = (store.chat(self.chat)["model"], time.time())
        store.update_chat(self.chat, **values)

    async def _deliver(self, place: Place, chat, answer: Answer, max_tokens: int) -> None:
        bot = self.bot
        reply = Reply() if answer.stop == "refusal" else parse(answer.text)
        if reply.title and not chat["named"]:
            bot.store.update_chat(self.chat, title=reply.title, named=1)
            await bot.rename_topic(chat["thread"], reply.title)
        if reply.text:
            elsewhere = place.thread is None and bot.store.get("active") != self.chat
            title = reply.title or chat["title"]
            await bot.send.write(place, f"**Чат «{title}»**\n\n{reply.text}" if elsewhere else reply.text)
        for file in reply.files:
            await bot.send.text_file(place, file)
        files = [] if answer.stop == "refusal" else answer.files()
        for file_id in files:
            await self._forward(place, file_id)
        notes = self._notes(chat, reply, answer, max_tokens)
        if not (reply.text or reply.files or files or notes):
            notes = ["Claude прислал пустой ответ. Напишите «ещё раз»."]
        if notes:
            await bot.send.say(place, "\n".join(notes))

    def _notes(self, chat, reply: Reply, answer: Answer, max_tokens: int) -> list[str]:
        name = MODELS[chat["model"]].name if chat["model"] in MODELS else chat["model"]
        notes = []
        if reply.unfinished:
            notes.append(f"Файл {reply.unfinished.name} не дописан. Попросите сделать его короче.")
        if answer.stop == "stopped" and self.bot.closing:
            notes.append("Бот перезапускается, ответ оборван. Напишите «продолжай».")
        elif answer.stop == "stopped":
            notes.append("⏹ Остановлено.")
        elif answer.stop == "budget" or (answer.stop == "max_tokens" and max_tokens < self.bot.config.max_tokens):
            notes.append("Ответ оборван: на него не хватило денег в лимите.")
        elif answer.stop == "refusal":
            notes.append(f"{name} отказывается отвечать на это сообщение. В памяти чата его не будет.")
        elif answer.stop == "error":
            notes.append(html.escape(explain(answer.error)[0]))
        elif answer.stop != "end_turn":
            notes.append("Ответ вышел слишком длинным и оборвался. Напишите «продолжай».")
        if answer.served_by and answer.stop != "refusal":
            notes.append(f"Ответила запасная модель {answer.served_by}: {name} отказывается от этой темы.")
        return notes

    async def _forward(self, place: Place, file_id: str) -> None:
        """Файл из песочницы Claude → в чат."""
        bot = self.bot
        with tempfile.TemporaryDirectory(dir=bot.config.data_dir) as folder:
            path = Path(folder) / "file"
            try:
                name = await bot.claude.download(file_id, path)
            except (anthropic.APIError, httpx2.HTTPError) as error:
                log.warning("could not get a file: %s", type(error).__name__)
                text = "Не получилось забрать файл из песочницы. Попросите Claude прислать его ещё раз."
                await bot.send.say(place, text)
                return
            await bot.send.file(place, path, name)


def _author(origin: dict) -> str:
    chat = origin.get("chat") or origin.get("sender_chat") or {}
    user = origin.get("sender_user") or {}
    return chat.get("title") or origin.get("sender_user_name") or user.get("first_name") or "без автора"


def _quoted(message: dict) -> str:
    """Текст, на который пользователь отвечает: выделенная цитата или начало сообщения."""
    if quote := message.get("quote"):
        return quote["text"]
    replied = message.get("reply_to_message") or {}
    text = replied.get("text") or replied.get("caption") or ""
    return text[:500] + ("…" if len(text) > 500 else "")


def _decode(raw: bytes) -> str | None:
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None
