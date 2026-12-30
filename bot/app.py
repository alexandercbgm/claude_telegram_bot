"""Бот: принимает обновления Телеграма, выполняет команды, раздаёт сообщения по чатам."""

import asyncio
import hmac
import html
import json
import logging
import re

import httpx2

from .claude import Claude
from .money import MODELS, Limits, usd
from .render import TextFile, parse
from .send import Sender, keyboard
from .store import Store
from .talk import Talk
from .telegram import Place, Telegram, TelegramError

log = logging.getLogger("bot")

COMMANDS = {
    "new": "Новый чат",
    "chats": "Выбрать чат",
    "model": "Выбрать модель",
    "limit": "Расходы и лимиты",
    "stop": "Остановить ответ",
    "delete": "Удалить этот чат",
    "topics": "Чаты отдельными темами",
    "help": "Что умеет бот",
}
HELP = """Я Claude в вашем Телеграме. Пишите текст, присылайте фото и файлы до 20 МБ.

/new — новый чат
/chats — выбрать чат
/model — выбрать модель
/limit — расходы и лимиты
/stop — остановить ответ
/delete — удалить этот чат
/topics — чаты отдельными темами Телеграма
/test — проверить таблицу, страницу и файл в вашем Телеграме

Могу сделать страницу, график, Excel, Word или PDF. Картинку, которую надо изменить, присылайте файлом.
Чем длиннее чат, тем дороже каждый ответ, поэтому новый вопрос лучше начинать с /new."""
CANT_READ = ("voice", "audio", "video", "video_note", "animation", "sticker", "location", "contact", "poll")
PAGE = 8  # чатов на одной странице списка

TEST_TABLE = """## Таблица
| Проверка | Как должно быть |
|---|---|
| Таблица | две колонки с рамкой |
| Страница | кнопка прибавляет число |
| Файл | открывается в браузере |"""
TEST_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Проверка</title>
<style>body{color:var(--tg-theme-text-color,#222);font:16px system-ui}button{border:0;border-radius:10px;padding:12px 18px;
font:inherit;background:var(--tg-theme-button-color,#2a7);color:var(--tg-theme-button-text-color,#fff)}</style>
<button onclick="n.textContent=+n.textContent+1">Прибавить</button> <b id="n">0</b>"""


class BadToken(Exception):
    pass


class Bot:
    def __init__(self, config):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.store = Store(config.data_dir / "bot.db")
        self.limits = Limits(self.store, config)
        self.telegram = Telegram(config.telegram_token, config.telegram_api)
        self.send = Sender(self.telegram, config.data_dir)
        self.claude = Claude(config, self.store)
        self.talks: dict[int, Talk] = {}
        self.held: dict[int, list] = {}  # сообщения, пришедшие при исчерпанном лимите
        self.closing = False
        self.me: dict = {}
        self._background: set[asyncio.Task] = set()
        self._commands = {name: getattr(self, f"cmd_{name}") for name in (*COMMANDS, "start", "test")}

    # --- работа

    async def run(self) -> None:
        try:
            self.me = await self.telegram.call("getMe")
        except TelegramError as error:
            if error.code in (401, 404):
                raise BadToken from error
            raise
        await self.telegram.call("deleteWebhook")
        menu = [{"command": name, "description": text} for name, text in COMMANDS.items()]
        await self.telegram.call("setMyCommands", commands=menu)
        for chat in self.store.busy_chats():
            self.store.update_chat(chat["id"], busy=None)
            text = f"Бот перезапустился, ответ в чате «{html.escape(chat['title'])}» потерян. Напишите «ещё раз»."
            try:
                await self.send.say(Place(*json.loads(chat["busy"])), text)
            except TelegramError as error:
                log.warning("could not report a lost answer: %s", error)
        log.info("started as @%s", self.me.get("username"))
        await self._poll()

    async def close(self) -> None:
        """Обрывает недописанные ответы, отправляет их и закрывает соединения."""
        self.closing = True
        talks = list(self.talks.values())
        for talk in talks:
            talk.stop()
        if talks:
            await asyncio.wait([asyncio.ensure_future(talk.finished()) for talk in talks], timeout=15)
        await self.telegram.close()
        await self.claude.close()
        self.store.close()

    async def _poll(self) -> None:
        offset = self.store.get("offset", 0)
        kinds = ["message", "callback_query", "stopped_message_generation"]
        while True:
            try:
                updates = await self.telegram.call(
                    "getUpdates", attempts=1, offset=offset, timeout=50, allowed_updates=kinds
                )
            except TelegramError as error:
                if error.code == 401:
                    raise BadToken from error
                log.warning("%s", error)  # 409: с тем же токеном работает ещё один бот
                await asyncio.sleep(10)
                continue
            except httpx2.TransportError:
                await asyncio.sleep(3)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                self.store.set("offset", offset)
                try:
                    await self._on_update(update)
                except Exception:
                    log.exception("update failed")

    async def _on_update(self, update: dict) -> None:
        if message := update.get("message"):
            await self._on_message(message)
        elif query := update.get("callback_query"):
            await self._on_button(query)
        elif stopped := update.get("stopped_message_generation"):
            for talk in self.talks.values():
                if talk.draft_id == stopped["draft_id"]:
                    talk.stop()

    async def _on_message(self, message: dict) -> None:
        place, text = _place(message), message.get("text", "")
        owner = self.store.get("owner")
        if message["chat"]["type"] != "private":
            return
        if owner is None:
            await self._pair(place, text)
            return
        if place.chat != owner:
            return
        command = re.match(r"/([a-z]+)(?:@\w+)?(?:\s+(.*))?\Z", text, re.S)
        if command and command[1] in self._commands:
            await self._commands[command[1]](place, (command[2] or "").strip())
        elif any(kind in message for kind in CANT_READ):
            await self.send.say(place, "Голосовые, видео и стикеры не понимаю. Пришлите текст, фото или файл.")
        elif any(kind in message for kind in ("text", "photo", "document")):
            self._hand_over(place, message)

    async def _pair(self, place: Place, text: str) -> None:
        """Хозяином становится тот, кто открыл бота по ссылке с одноразовым кодом."""
        code = self.config.pair_code
        if code and hmac.compare_digest(text.encode(), f"/start {code}".encode()):
            self.store.set("owner", place.chat)
            log.info("the owner is set")
            await self.send.say(place, f"Готово, бот отвечает только вам.\n\n{HELP}")

    def _hand_over(self, place: Place, message: dict) -> None:
        self.talk(self._chat_for(place, message)).put(place, message)

    def talk(self, chat: int) -> Talk:
        return self.talks.setdefault(chat, Talk(self, chat))

    # --- чаты

    @property
    def topics(self) -> bool:
        return bool(self.me.get("has_topics_enabled"))

    def model(self) -> str:
        return self.store.get("model", self.config.model)

    def chat_at(self, place: Place):
        """Чат, открытый в этом месте: своя тема или выбранный в общей ленте."""
        if place.thread is not None:
            return self.store.chat_in(place.thread)
        return self.store.chat(self.store.get("active"))

    def _chat_for(self, place: Place, message: dict) -> int:
        if chat := self.chat_at(place):
            return chat["id"]
        words = (message.get("text") or message.get("caption") or "Файл").split()
        title = " ".join(words)[:40]
        chat = self.store.new_chat(title, self.model(), place.thread)
        if place.thread is None:
            self.store.set("active", chat)
        return chat

    async def rename_topic(self, thread: int | None, title: str) -> None:
        if thread is None or not self.topics:
            return
        try:
            chat = self.store.get("owner")
            await self.telegram.call("editForumTopic", chat_id=chat, message_thread_id=thread, name=title)
        except (TelegramError, httpx2.TransportError) as error:
            log.warning("could not rename a topic: %s", error)

    # --- команды

    async def cmd_start(self, place: Place, _: str) -> None:
        await self.send.say(place, HELP)

    cmd_help = cmd_start

    async def cmd_new(self, place: Place, text: str) -> None:
        home = Place(place.chat)
        if self.topics:
            try:
                topic = await self.telegram.call("createForumTopic", chat_id=place.chat, name="Новый чат")
                home = Place(place.chat, topic["message_thread_id"])
            except TelegramError as error:
                log.warning("could not create a topic: %s", error)
        if home.thread is None:
            self.store.set("active", None)
        else:
            await self.send.say(place, f"Открыл новую тему: {self._topic_link(home.thread)}")
        if text:
            self._hand_over(home, {"text": text})
        else:
            await self.send.say(home, "Новый чат. Пишите.")

    async def cmd_chats(self, place: Place, _: str) -> None:
        text, buttons = self._chat_list(0)
        await self.send.say(place, text, buttons)

    async def cmd_delete(self, place: Place, _: str) -> None:
        chat = self.chat_at(place)
        if chat is None:
            await self.send.say(place, "Здесь нет открытого чата. Выберите его: /chats")
            return
        await self.send.say(place, *self._ask_delete(chat))

    async def cmd_model(self, place: Place, _: str) -> None:
        await self.send.say(place, *self._model_menu(self._current_model(place)))

    async def cmd_limit(self, place: Place, text: str) -> None:
        if text:
            numbers = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", text)]
            if len(numbers) not in (1, 2) or min(numbers) <= 0:
                await self.send.say(place, "Напишите дневной и недельный лимит в долларах: <code>/limit 2 10</code>")
                return
            _, week = self.limits.state()
            self.limits.change(numbers[0], numbers[1] if len(numbers) == 2 else week.limit)
        points = ", ".join(f"{point}%" for point in self.limits.points)
        await self.send.say(
            place,
            f"{self.limits.table()}\n\nНапишу, когда расход дойдёт до {points}. "
            "На 100% перестаю отвечать до следующего дня или недели.\n"
            "Изменить лимиты на день и неделю: <code>/limit 2 10</code>",
        )
        if self.held and self.limits.left() > 0:
            held, self.held = self.held, {}
            for chat, batch in held.items():
                if self.store.chat(chat):
                    for where, message in batch:
                        self.talk(chat).put(where, message)

    async def cmd_stop(self, place: Place, _: str) -> None:
        chat = self.chat_at(place)
        if not (chat and self.talk(chat["id"]).stop()):
            await self.send.say(place, "Сейчас я ничего не пишу.")

    async def cmd_topics(self, place: Place, _: str) -> None:
        turn_on = not self.topics
        try:
            await self.telegram.call(
                "setMySettings",
                has_topics_enabled=turn_on,
                allows_users_to_create_topics=turn_on,
                has_topic_sidebar=turn_on,
            )
            self.me = await self.telegram.call("getMe")
        except TelegramError as error:
            await self.send.say(place, f"Телеграм не дал переключить темы: {html.escape(error.text)}")
            return
        if turn_on:
            await self.send.say(
                Place(place.chat),
                "Темы включены: каждый чат теперь отдельная тема, список открывается сбоку.\n"
                "На Android у них бывают сбои. Если ответов в теме не видно, отправьте /topics ещё раз: "
                "чаты снова будут в общей ленте и в /chats.",
            )
        else:
            await self.send.say(Place(place.chat), "Темы выключены. Чаты выбирайте командой /chats.")

    async def cmd_test(self, place: Place, _: str) -> None:
        """Показывает всё, что бот умеет присылать. Claude не вызывается, денег не стоит."""
        await self.send.write(place, TEST_TABLE)
        await self.send.text_file(place, TextFile("test.html", TEST_PAGE))
        await self.send.say(
            place,
            "Должны прийти таблица, страница с кнопкой и файл. Страницы нет? Обновите Телеграм до 13.2 или новее.",
        )

    # --- кнопки

    async def _on_button(self, query: dict) -> None:
        if query["from"]["id"] != self.store.get("owner") or "message" not in query:
            return
        message, place = query["message"], _place(query["message"])
        action, _, value = query.get("data", "").partition(":")
        text, buttons, hint = None, None, None
        if action == "page":
            text, buttons = self._chat_list(int(value))
        elif action == "new":
            self.store.set("active", None)
            text = "Новый чат. Пишите."
        elif action == "model" and value in MODELS:
            self.store.set("model", value)
            if chat := self.chat_at(place):
                self.store.update_chat(chat["id"], model=value)
            text, buttons = self._model_menu(value)
            hint = f"Отвечает {MODELS[value].name}"
        elif action in ("open", "ask", "drop"):
            chat = self.store.chat(int(value))
            if chat is None:
                text, buttons = self._chat_list(0)
                hint = "Этого чата уже нет"
            elif action == "open":
                self.store.set("active", chat["id"])
                text, buttons = self._opened(chat)
            elif action == "ask":
                text, buttons = self._ask_delete(chat)
            else:
                text = await self._delete(chat)
        await self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text=hint)
        if text:
            try:
                await self.telegram.call(
                    "editMessageText",
                    chat_id=place.chat,
                    message_id=message["message_id"],
                    text=text,
                    parse_mode="HTML",
                    **keyboard(buttons),
                )
            except TelegramError as error:
                if "not modified" not in error.text:
                    raise

    def _chat_list(self, page: int) -> tuple[str, list]:
        total = self.store.chats_count()
        page = max(0, min(page, (total - 1) // PAGE))
        active = self.store.get("active")
        buttons = []
        for chat in self.store.chats(PAGE, page * PAGE):
            label = f"● {chat['title']}" if chat["id"] == active else chat["title"]
            if self.topics and chat["thread"]:
                buttons.append([{"text": label, "url": self._topic_link(chat["thread"])}])
            else:
                buttons.append([{"text": label, "callback_data": f"open:{chat['id']}"}])
        turn = []
        if page > 0:
            turn.append({"text": "‹ Новее", "callback_data": f"page:{page - 1}"})
        if (page + 1) * PAGE < total:
            turn.append({"text": "Старше ›", "callback_data": f"page:{page + 1}"})
        if turn:
            buttons.append(turn)
        buttons.append([{"text": "＋ Новый чат", "callback_data": "new"}])
        return (f"Ваши чаты ({total}):" if total else "Чатов пока нет."), buttons

    def _opened(self, chat) -> tuple[str, list]:
        """Открытый чат: на чём остановились."""
        lines = [f"Открыт чат «{html.escape(chat['title'])}». Пишите."]
        last = {}
        for message in self.store.messages(chat["id"]):
            text = "\n".join(block["text"] for block in message["content"] if block["type"] == "text")
            text = re.sub(r"\A<time>.*?</time>\n?", "", text) if message["role"] == "user" else parse(text).text
            if text and not text.startswith("<bot>"):
                last[message["role"]] = text
        for role, name, size in (("user", "Вы", 200), ("assistant", "Claude", 500)):
            if text := last.get(role):
                short = text[:size].rstrip() + ("…" if len(text) > size else "")
                lines.append(f"<b>{name}:</b> {html.escape(short)}")
        buttons = [
            [
                {"text": "‹ Все чаты", "callback_data": "page:0"},
                {"text": "Удалить", "callback_data": f"ask:{chat['id']}"},
            ]
        ]
        return "\n\n".join(lines), buttons

    def _ask_delete(self, chat) -> tuple[str, list]:
        buttons = [
            [
                {"text": "Удалить", "callback_data": f"drop:{chat['id']}"},
                {"text": "Оставить", "callback_data": f"open:{chat['id']}"},
            ]
        ]
        return f"Удалить чат «{html.escape(chat['title'])}» со всей перепиской и файлами?", buttons

    async def _delete(self, chat) -> str:
        if talk := self.talks.pop(chat["id"], None):
            talk.stop()
        self.held.pop(chat["id"], None)
        files = self.store.delete_chat(chat["id"])
        if self.store.get("active") == chat["id"]:
            self.store.set("active", None)
        if chat["thread"] and self.topics:
            try:
                owner = self.store.get("owner")
                await self.telegram.call("deleteForumTopic", chat_id=owner, message_thread_id=chat["thread"])
            except TelegramError as error:
                log.warning("could not delete a topic: %s", error)
        task = asyncio.create_task(self.claude.forget(files))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return f"Чат «{html.escape(chat['title'])}» удалён."

    def _current_model(self, place: Place) -> str:
        chat = self.chat_at(place)
        return chat["model"] if chat else self.model()

    def _model_menu(self, current: str) -> tuple[str, list]:
        lines, buttons = ["Кто отвечает в этом чате и в новых. Рядом примерная цена обычного ответа."], []
        for model, about in MODELS.items():
            typical = (3000 * about.price.input + 700 * about.price.output) / 1e6
            lines.append(f"<b>{about.name}</b>: {about.note}, ≈{usd(typical)}")
            mark = "✓ " if model == current else ""
            buttons.append([{"text": f"{mark}{about.name}", "callback_data": f"model:{model}"}])
        return "\n".join(lines), buttons

    def _topic_link(self, thread: int) -> str:
        return f"https://t.me/{self.me['username']}/{thread}"


def _place(message: dict) -> Place:
    thread = message.get("message_thread_id") if message.get("is_topic_message") else None
    return Place(message["chat"]["id"], thread)
