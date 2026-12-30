"""Bot API Телеграма: только то, что нужно этому боту."""

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx2

log = logging.getLogger("bot.telegram")


@dataclass(frozen=True)
class Place:
    """Куда отвечать: личный чат и, если включены темы, тема в нём."""

    chat: int
    thread: int | None = None


@dataclass(frozen=True)
class Upload:
    field: str
    path: Path
    name: str
    mime: str


class TelegramError(Exception):
    def __init__(self, method: str, code: int, text: str):
        super().__init__(f"{method}: {code} {text}")
        self.code = code
        self.text = text

    @property
    def about_topic(self) -> bool:
        return self.code == 400 and any(word in self.text.lower() for word in ("topic", "thread"))


class Telegram:
    def __init__(self, token: str, api: str):
        self._methods = f"{api}/bot{token}"
        self._files = f"{api}/file/bot{token}"
        self._http = httpx2.AsyncClient(timeout=httpx2.Timeout(60, connect=15))

    async def close(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, *, upload: Upload | None = None, attempts: int = 4, **params):
        params = {name: value for name, value in params.items() if value is not None}
        attempt = 0
        while True:
            attempt += 1
            try:
                body = await self._post(method, params, upload)
            except httpx2.TransportError as error:
                # В тексте ошибки может быть адрес с токеном, поэтому пишем только её вид.
                log.warning("%s: no connection (%s)", method, type(error).__name__)
                if attempt >= attempts:
                    raise
                await asyncio.sleep(2**attempt)
                continue
            if body.get("ok"):
                return body["result"]
            code, text = body.get("error_code", 0), body.get("description", "")
            wait = (body.get("parameters") or {}).get("retry_after", 2**attempt if code >= 500 else 0)
            if attempt >= attempts or not 0 < wait <= 60:
                raise TelegramError(method, code, text)
            log.warning("%s: %s %s, waiting %s s", method, code, text, wait)
            await asyncio.sleep(wait)

    async def _post(self, method: str, params: dict, upload: Upload | None) -> dict:
        url = f"{self._methods}/{method}"
        if upload:
            fields = {name: v if isinstance(v, str) else json.dumps(v) for name, v in params.items()}
            with upload.path.open("rb") as file:
                files = {upload.field: (upload.name, file, upload.mime)}
                response = await self._http.post(url, data=fields, files=files)
        else:
            response = await self._http.post(url, json=params)
        try:
            return response.json()
        except ValueError:
            return {"error_code": response.status_code, "description": "not a JSON answer"}

    async def send(self, place: Place, method: str, **params):
        """Отправка в место разговора. Если тема недоступна, то же самое без темы."""
        try:
            return await self.call(method, chat_id=place.chat, message_thread_id=place.thread, **params)
        except TelegramError as error:
            if place.thread is None or not error.about_topic:
                raise
            log.warning("%s; sending outside the topic", error)
            return await self.call(method, chat_id=place.chat, **params)

    async def download(self, file_id: str, path: Path) -> None:
        info = await self.call("getFile", file_id=file_id)
        async with self._http.stream("GET", f"{self._files}/{info['file_path']}") as response:
            if response.status_code != 200:
                raise TelegramError("download", response.status_code, "file is not available")
            with path.open("wb") as file:
                async for chunk in response.aiter_bytes():
                    file.write(chunk)
