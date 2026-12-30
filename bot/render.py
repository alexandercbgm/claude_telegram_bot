"""Ответ Claude превращается в сообщения Телеграма: разметка, страницы, нарезка длинного текста."""

import re
import zlib
from dataclasses import dataclass, field

from telegramify_markdown import convert, split_entities, utf16_len
from telegramify_markdown.config import get_runtime_config
from telegramify_markdown.rich import telegramify_rich

_symbols = get_runtime_config().markdown_symbol
for _level in range(1, 7):
    setattr(_symbols, f"heading_level_{_level}", "")
_symbols.unordered_list_item = "•"

MESSAGE_LIMIT = 4096

_TITLE = re.compile(r"^[ \t]*<title>\s*([^\n]{1,200}?)\s*</title>[ \t]*\n?", re.M)
_OPEN_TITLE = re.compile(r"^[ \t]*<title>[^\n]*\Z", re.M)
_FILE = re.compile(r"(?:```\w*[ \t]*\n)?<artifact\b([^>]*)>(.*?)</artifact>(?:[ \t]*\n```)?", re.S)
_OPEN_FILE = re.compile(r"(?:```\w*[ \t]*\n)?<artifact\b([^>]*)>(.*)\Z", re.S)
_OPEN_TAG = re.compile(r"(?:```\w*[ \t]*\n)?<artifact\b[^>]*\Z")
_FENCE = re.compile(r"\A\s*```\w*[ \t]*\n(.*?)\n?```\s*\Z", re.S)
_NAME = re.compile(r"""name\s*=\s*["']([^"']+)["']""")
_CODE = re.compile(r"(```.*?(?:```|\Z)|`[^`\n]*`)", re.S)
_BREAK = re.compile(r"<br\s*/?>", re.I)

# Чего в виджете Телеграма нет: поля ввода он вырезает, сеть запрещена, высота экрана неизвестна.
_NOT_FOR_WIDGET = re.compile(
    r"<(?:input|select|textarea|form|label|iframe|video|audio)\b"
    r"|<(?:script|link|img)\b[^>]*(?:src|href)\s*=\s*[\"']?(?:https?:)?//"
    r"|\bfetch\s*\(|XMLHttpRequest|WebSocket|@import\b|\d(?:d|s|l)?vh\b",
    re.I,
)


@dataclass(frozen=True)
class TextFile:
    """Страница или другой текстовый файл, который Claude написал в ответе."""

    name: str
    body: str

    @property
    def is_page(self) -> bool:
        return self.name.lower().endswith((".html", ".htm"))

    @property
    def fits_widget(self) -> bool:
        raw = self.body.encode()
        return (
            self.is_page
            and 0 < len(raw) <= 32_768
            and len(zlib.compress(raw, 9)) <= 4096
            and not _NOT_FOR_WIDGET.search(self.body)
        )


@dataclass
class Reply:
    title: str = ""
    text: str = ""
    files: list[TextFile] = field(default_factory=list)
    unfinished: TextFile | None = None  # ответ оборвался посреди файла


def _text_file(attributes: str, body: str) -> TextFile:
    found = _NAME.search(attributes)
    name = re.sub(r"[^\w.\- ]+", "_", found[1] if found else "").strip(" ._")[:60]
    fenced = _FENCE.match(body)
    body = (fenced[1] if fenced else body).strip("\n")
    if "." not in name:
        name = (name or "page") + (".html" if re.search(r"<!doctype|<html|<body|<div", body, re.I) else ".txt")
    return TextFile(name, body)


def parse(raw: str) -> Reply:
    """Отделяет от текста название чата и файлы."""
    reply = Reply()

    def cut(match: re.Match) -> str:
        reply.files.append(_text_file(match[1], match[2]))
        return "\n"

    text = _FILE.sub(cut, raw)
    tail = _OPEN_FILE.search(text)
    if tail:
        reply.unfinished = _text_file(tail[1], tail[2])
        text = text[: tail.start()]
    pieces = _CODE.split(text)
    for i in range(0, len(pieces), 2):  # название ищем только вне кода
        title = _TITLE.search(pieces[i])
        if title:
            reply.title = re.sub(r"\s+", " ", title[1])[:60]
            pieces[i] = pieces[i][: title.start()] + pieces[i][title.end() :]
            break
    reply.text = re.sub(r"\n{3,}", "\n\n", "".join(pieces)).strip()
    return reply


def _literal_tags(markdown: str) -> str:
    """Теги вне кода показываем как текст, иначе «List<String>» превратилось бы в «List»."""
    pieces = _CODE.split(markdown)
    for i in range(0, len(pieces), 2):
        rows = [_BREAK.sub(" " if row.lstrip().startswith("|") else "\n", row) for row in pieces[i].split("\n")]
        pieces[i] = re.sub(r"<(?=[A-Za-z/!?])", "&lt;", "\n".join(rows))
    return "".join(pieces)


def plain(markdown: str) -> list[dict]:
    """Обычные сообщения с разметкой, каждое не длиннее 4096 знаков."""
    text, entities = convert(_literal_tags(markdown))
    parts = split_entities(text, entities, MESSAGE_LIMIT)
    return [{"text": t, "entities": [e.to_dict() for e in marks]} for t, marks in parts if t.strip()]


def rich(markdown: str) -> list[dict]:
    """Сообщения с таблицами, заголовками и формулами. Пустой список: хватит обычных."""
    parts = [part.to_dict() for part in telegramify_rich(_literal_tags(markdown))]
    html = "".join(part["html"] for part in parts)
    needed = re.search(r"<(?:table|h[1-6]|tg-math)", html) or len(html) > MESSAGE_LIMIT
    return parts if needed else []


def _without_loose_end(text: str) -> str:
    """Убирает хвост вроде «<artif» или «<title>Назв»: тег ещё не дописан."""
    for pattern in (_OPEN_TAG, _OPEN_TITLE):
        if tag := pattern.search(text):
            return text[: tag.start()].rstrip()
    start = text.rfind("<")
    if start >= 0 and any(tag.startswith(text[start:]) for tag in ("<artifact", "<title>")):
        return text[:start].rstrip()
    return text


def draft(raw: str, doing: str) -> dict:
    """Недописанный ответ для показа на ходу: последние строки и чем Claude сейчас занят."""
    reply = parse(raw)
    text = _without_loose_end(reply.text)
    if reply.unfinished:
        size = len(reply.unfinished.body.encode()) / 1024
        doing = f"📄 Пишу {reply.unfinished.name}: {size:.1f} КБ"
    if len(text) > 3500:
        cut = text.find("\n", len(text) - 3000) + 1 or len(text) - 3000
        open_code = text[:cut].count("```") % 2
        text = "…\n" + ("```\n" if open_code else "") + text[cut:]
    shown = "\n\n".join(part for part in (text, doing) if part)
    if not shown:
        return {"text": ""}
    shown, entities = convert(_literal_tags(shown))
    if utf16_len(shown) > MESSAGE_LIMIT:
        return {"text": shown[-2000:]}
    return {"text": shown, "entities": [e.to_dict() for e in entities]}
