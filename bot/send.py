"""Отправка в Телеграм: сообщения бота, ответы Claude, страницы и файлы."""

import html
import logging
import mimetypes
import tempfile
from pathlib import Path

from .render import TextFile, plain, rich
from .telegram import Place, Telegram, TelegramError, Upload

log = logging.getLogger("bot.send")

PHOTOS = (".png", ".jpg", ".jpeg", ".webp")
PHOTO_LIMIT = 10 * 2**20
FILE_LIMIT = 50 * 2**20


class Sender:
    def __init__(self, telegram: Telegram, folder: Path):
        self._telegram = telegram
        self._folder = folder

    async def say(self, place: Place, text: str, buttons: list | None = None) -> None:
        """Сообщение от самого бота. Текст в HTML."""
        await self._telegram.send(place, "sendMessage", text=text, parse_mode="HTML", **keyboard(buttons))

    async def write(self, place: Place, markdown: str) -> None:
        """Текст Claude. Если Телеграм не принял оформление, отправляем проще."""
        try:
            parts = rich(markdown)
            for part in parts:
                await self._telegram.send(place, "sendRichMessage", rich_message=part)
            if parts:
                return
        except TelegramError as error:
            log.warning("rich message: %s", error)
        for part in plain(markdown):
            try:
                await self._telegram.send(place, "sendMessage", link_preview_options={"is_disabled": True}, **part)
            except TelegramError as error:
                if error.code != 400:
                    raise
                log.warning("formatting: %s", error)
                await self._telegram.send(place, "sendMessage", text=part["text"])

    async def text_file(self, place: Place, file: TextFile) -> None:
        """Файл из текста ответа. Небольшую страницу ещё и показывает прямо в чате."""
        if file.fits_widget:
            try:
                await self._telegram.send(place, "sendWidget", html=file.body)
            except TelegramError as error:
                log.warning("widget: %s", error)
        with tempfile.TemporaryDirectory(dir=self._folder) as folder:
            path = Path(folder) / "file"
            path.write_text(file.body, "utf-8")
            await self._document(place, path, file.name)

    async def file(self, place: Place, path: Path, name: str) -> None:
        """Готовый файл. Картинки приходят фотографиями, остальное документами."""
        size = path.stat().st_size
        if size > FILE_LIMIT:
            await self.say(place, f"Файл {html.escape(name)} больше 50 МБ, Телеграм такие не принимает.")
            return
        if name.lower().endswith(PHOTOS) and size <= PHOTO_LIMIT:
            try:
                await self._telegram.send(place, "sendPhoto", upload=_upload("photo", path, name))
                return
            except TelegramError as error:
                log.warning("photo: %s", error)
        await self._document(place, path, name)

    async def _document(self, place: Place, path: Path, name: str) -> None:
        await self._telegram.send(place, "sendDocument", upload=_upload("document", path, name))


def keyboard(buttons: list | None) -> dict:
    return {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}


def _upload(field: str, path: Path, name: str) -> Upload:
    return Upload(field, path, name, mimetypes.guess_type(name)[0] or "application/octet-stream")
