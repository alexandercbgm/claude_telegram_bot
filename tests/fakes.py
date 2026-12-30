"""Подставные серверы Телеграма и Claude. Строго проверяют запросы бота по документации."""

import base64
import json
import re
import threading
import time
import zlib
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BOT_API = json.loads((Path(__file__).parent / "bot_api.json").read_text())
TOKEN = "123456:TEST-token-0123456789-0123456789abc"
KEY = "sk-ant-test-0123456789-0123456789"


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, owner):
        super().__init__(("127.0.0.1", 0), Handler)
        self.owner = owner
        self.url = f"http://127.0.0.1:{self.server_port}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # бот вправе оборвать соединение: так работает «стоп»


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _handle(self):
        size = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(size)
        if len(body) == size:  # иначе бот передумал и закрыл соединение
            self.server.owner.handle(self, self.command, self.path, body)

    do_GET = do_POST = do_DELETE = _handle

    def answer(self, status: int, body: bytes, kind: str = "application/json"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def chunk(self, data: bytes):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def json(self, status: int, value):
        self.answer(status, json.dumps(value).encode())


def multipart(headers, body: bytes) -> tuple[dict, dict]:
    boundary = re.search(r'boundary="?([^";]+)', headers["content-type"])[1].encode()
    fields, files = {}, {}
    for part in body.split(b"--" + boundary)[1:-1]:
        head, _, data = part[2:-2].partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]*)"', head)[1].decode()
        filename = re.search(rb"filename\*?=(?:utf-8'')?\"?([^\"\r\n;]*)", head, re.I)
        if filename:
            files[name] = (filename[1].decode(), data)
        else:
            fields[name] = data.decode()
    return fields, files


class Telegram:
    """Телеграм глазами бота. Сообщения пользователя кладёт push(), ответы бота лежат в calls."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.problems: list[str] = []
        self.files: dict[str, bytes] = {}
        self.fail: dict[str, tuple] = {}  # метод → (код, текст) или (код, текст, сколько раз)
        self.dead_threads: set[int] = set()
        self.topics = False
        self._updates: list[dict] = []
        self._new = threading.Condition()
        self._next = 100
        self.server = Server(self)

    # --- действия пользователя

    def number(self) -> int:
        self._next += 1
        return self._next

    def push(self, kind: str, value: dict) -> None:
        with self._new:
            self._updates.append({"update_id": self.number(), kind: value})
            self._new.notify_all()

    def message(self, user: int = 7, thread: int | None = None, **content) -> int:
        number = self.number()
        topic = {"message_thread_id": thread, "is_topic_message": True} if thread else {}
        person = {"id": user, "is_bot": False, "first_name": "Имя"}
        chat = {"id": user, "type": "private"}
        self.push("message", {"message_id": number, "date": 0, "from": person, "chat": chat, **topic, **content})
        return number

    def press(self, data: str, user: int = 7, message: int = 50) -> None:
        person = {"id": user, "is_bot": False, "first_name": "Имя"}
        source = {"message_id": message, "date": 0, "chat": {"id": user, "type": "private"}}
        self.push("callback_query", {"id": str(self.number()), "from": person, "message": source, "data": data})

    def file(self, body: bytes, name: str | None = None, mime: str | None = None) -> dict:
        file_id = f"tg{self.number()}"
        self.files[file_id] = body
        info = {"file_id": file_id, "file_unique_id": file_id, "file_size": len(body)}
        return info | ({"file_name": name, "mime_type": mime} if name else {"width": 90, "height": 90})

    # --- проверки

    def sent(self, *methods: str) -> list[dict]:
        return [params for method, params in self.calls if method in methods]

    def texts(self) -> list[str]:
        """Всё, что бот написал в чат, по порядку."""
        found = []
        for method, params in list(self.calls):
            if method in ("sendMessage", "editMessageText"):
                found.append(params["text"])
            elif method == "sendRichMessage":
                found.append(params["rich_message"]["html"])
        return found

    def wait(self, check, seconds: float = 10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if result := check():
                return result
            time.sleep(0.02)
        raise AssertionError(f"не дождались; бот прислал: {self.texts()[-6:]}")

    def wait_text(self, part: str, seconds: float = 10) -> str:
        return self.wait(lambda: next((t for t in self.texts() if part in t), None), seconds)

    # --- сервер

    def handle(self, http: Handler, verb: str, path: str, body: bytes) -> None:
        if path.startswith(f"/file/bot{TOKEN}/"):
            file = self.files.get(path.rsplit("/", 1)[1])
            return http.answer(200 if file is not None else 404, file or b"")
        prefix = f"/bot{TOKEN}/"
        if not path.startswith(prefix):
            return http.json(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        method, files = path[len(prefix) :], {}
        if "multipart" in (http.headers.get("content-type") or ""):
            fields, files = multipart(http.headers, body)
            params = {k: json.loads(v) if k != "caption" else v for k, v in fields.items()}
        else:
            params = json.loads(body or b"{}")
        if method == "getUpdates":
            return http.json(200, {"ok": True, "result": self._poll(params)})
        self._validate(method, params, files)
        failure = self.fail.get(method)
        if failure:
            code, text, *times = failure
            if times:
                self.fail[method] = (code, text, times[0] - 1)
                if times[0] <= 1:
                    del self.fail[method]
            extra = {"parameters": {"retry_after": 1}} if code == 429 else {}
            return http.json(code, {"ok": False, "error_code": code, "description": text, **extra})
        if params.get("message_thread_id") in self.dead_threads:
            text = "Bad Request: message thread not found"
            return http.json(400, {"ok": False, "error_code": 400, "description": text})
        for name, (filename, data) in files.items():
            params[name] = {"name": filename, "data": data}
        self.calls.append((method, params))
        http.json(200, {"ok": True, "result": self._result(method, params)})

    def _poll(self, params: dict) -> list[dict]:
        wanted = lambda: [u for u in self._updates if u["update_id"] >= params.get("offset", 0)]
        with self._new:
            self._updates = wanted()
            if not self._updates:
                self._new.wait(min(params.get("timeout", 0), 2))
            return list(self._updates)

    def _result(self, method: str, params: dict):
        if method == "getMe":
            return {
                "id": 1,
                "is_bot": True,
                "first_name": "Бот",
                "username": "my_bot",
                "has_topics_enabled": self.topics,
            }
        if method == "setMySettings":
            self.topics = params["has_topics_enabled"]
        if method == "getFile":
            return {"file_id": params["file_id"], "file_path": f"documents/{params['file_id']}"}
        if method == "createForumTopic":
            return {"message_thread_id": self.number(), "name": params["name"], "icon_color": 1}
        if method.startswith("send") and method not in ("sendMessageDraft", "sendChatAction"):
            return {"message_id": self.number(), "date": 0, "chat": {"id": params["chat_id"], "type": "private"}}
        return True

    def _validate(self, method: str, params: dict, files: dict) -> None:
        def need(condition, text):
            if not condition:
                self.problems.append(f"{method}: {text}: {json.dumps(params, ensure_ascii=False)[:300]}")

        spec = BOT_API.get(method)
        need(spec, "неизвестный метод")
        if not spec:
            return
        given = set(params) | set(files)
        need(given <= {*spec["required"], *spec["optional"]}, "неизвестный параметр")
        need(set(spec["required"]) <= given, "нет обязательного параметра")
        text = params.get("text")
        if method in ("sendMessage", "editMessageText"):
            need(text and text.strip() and _units(text) <= 4096, "длина текста")
        if method == "sendMessageDraft":
            need(_units(text or "") <= 4096 and params["draft_id"] != 0, "черновик")
        for mark in params.get("entities", []):
            need(0 <= mark["offset"] and mark["length"] > 0, "разметка")
            need(mark["offset"] + mark["length"] <= _units(text), "разметка за концом текста")
        if params.get("parse_mode") == "HTML":
            need(_good_html(text, {"b", "i", "code", "pre", "a"}), "HTML")
        if method == "sendRichMessage":
            message = params["rich_message"]
            need(set(message) == {"html"} and len(message["html"].encode()) <= 32768, "оформленное сообщение")
            tags = "p br b i u s code pre a h1 h2 h3 h4 h5 h6 ul ol li input blockquote table tr th td hr img".split()
            need(_good_html(message["html"], {*tags, "tg-math", "tg-math-block"}), "HTML оформленного сообщения")
        if method == "sendWidget":
            raw = params["html"].encode()
            need(len(raw) <= 32768 and len(zlib.compress(raw, 9)) <= 4096, "размер виджета")
        for row in params.get("reply_markup", {}).get("inline_keyboard", []):
            for button in row:
                need(button["text"] and len(set(button) - {"text"}) == 1, "кнопка")
                need(len(button.get("callback_data", "").encode()) <= 64, "данные кнопки")


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _good_html(text: str, allowed: set[str]) -> bool:
    stack, good = [], [True]

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            good[0] &= tag in allowed
            if tag not in ("br", "hr", "img", "input"):
                stack.append(tag)

        def handle_endtag(self, tag):
            good[0] &= bool(stack) and stack.pop() == tag

    Parser().feed(text)
    return good[0] and not stack


class Claude:
    """API Claude. Ответ на вопрос выбирает script: словарь «часть вопроса → функция(запрос)»."""

    def __init__(self):
        self.requests: list[dict] = []
        self.problems: list[str] = []
        self.files: dict[str, dict] = {}
        self.containers: set[str] = set()
        self.deleted: list[str] = []
        self.script: dict[str, object] = {}
        self.count = 1000
        self._systems: set[str] = set()
        self._next = 0
        self.server = Server(self)

    def number(self) -> int:
        self._next += 1
        return self._next

    def add_file(self, name: str, body: bytes, made_by_claude: bool = True) -> str:
        file_id = f"file_{self.number()}"
        self.files[file_id] = {"name": name, "body": body, "downloadable": made_by_claude}
        return file_id

    def handle(self, http: Handler, verb: str, path: str, body: bytes) -> None:
        route = urlparse(path).path
        if http.headers.get("authorization") != f"Bearer {KEY}":
            return http.json(401, _error("authentication_error", "invalid bearer token"))
        if verb == "POST" and route == "/v1/files":
            _, files = multipart(http.headers, body)
            name, data = files["file"]
            if not re.fullmatch(r'[^<>:"|?*\\/\x00-\x1f]{1,255}', name):
                return http.json(400, _error("invalid_request_error", "Invalid file name"))
            return http.json(200, self._about(self.add_file(name, data, made_by_claude=False)))
        if route.startswith("/v1/files/"):
            return self._file(http, verb, route.split("/"))
        request = json.loads(body)
        if route == "/v1/messages/count_tokens":
            return self._count(http, request)
        self._validate(request, http.headers.get("anthropic-beta") or "")
        self.requests.append(request)
        question = _last_text(request["messages"])
        reply = next((reply for part, reply in self.script.items() if part in question), text("Ответ"))
        reply(self, http, request)

    def _count(self, http: Handler, request: dict) -> None:
        """Подсчёт не принимает песочницу и файлы из хранилища, только содержимое в самом запросе."""
        blocks = [block for message in request["messages"] for block in message["content"]]
        sources = [block["source"]["type"] for block in blocks if "source" in block]
        if request.get("tools") or any(b["type"] == "container_upload" for b in blocks) or {"file", "url"} & {*sources}:
            self.problems.append("подсчёт токенов с песочницей или файлом")
            return http.json(400, _error("invalid_request_error", "not supported by token counting"))
        if any(b"/Encrypt" in base64.b64decode(block["source"]["data"]) for block in blocks if "source" in block):
            return http.json(400, _error("invalid_request_error", "The PDF specified is password protected."))
        http.json(200, {"input_tokens": self.count})

    def _about(self, file_id: str) -> dict:
        file = self.files[file_id]
        return {
            "id": file_id,
            "type": "file",
            "filename": file["name"],
            "mime_type": "application/octet-stream",
            "size_bytes": len(file["body"]),
            "created_at": "2026-12-30T00:00:00Z",
            "downloadable": file["downloadable"],
        }

    def _file(self, http: Handler, verb: str, route: list[str]) -> None:
        file_id = route[3]
        if file_id not in self.files:
            return http.json(404, _error("not_found_error", "File not found"))
        if verb == "DELETE":
            del self.files[file_id]
            self.deleted.append(file_id)
            return http.json(200, {"id": file_id, "type": "file_deleted"})
        if route[-1] != "content":
            return http.json(200, self._about(file_id))
        if not self.files[file_id]["downloadable"]:
            return http.json(400, _error("invalid_request_error", "File is not downloadable"))
        http.answer(200, self.files[file_id]["body"], "application/octet-stream")

    def _validate(self, request: dict, beta: str) -> None:
        def need(condition, why):
            if not condition:
                self.problems.append(f"{why}: {json.dumps(request, ensure_ascii=False)[:400]}")

        model = request["model"]
        need(model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"), "модель")
        self._systems.add(request["system"])
        need(len(self._systems) == 1, "указания модели меняются между запросами: кэш не сработает")
        need(request["tools"] == [{"type": "code_execution_20260521", "name": "code_execution"}], "инструменты")
        allowed = {"model", "max_tokens", "system", "tools", "messages", "output_config", "cache_control"}
        allowed |= {"container", "fallbacks", "stream"}
        need(set(request) <= allowed, "лишнее поле")
        need(1 <= request["max_tokens"] <= 128_000 and request["stream"] is True, "max_tokens или stream")
        need(request["output_config"] in [{"effort": e} for e in ("low", "medium", "high")], "effort")
        good_cache = [{"type": "ephemeral"}, {"type": "ephemeral", "ttl": "1h"}]
        need(request["cache_control"] in good_cache, "cache_control")
        with_fallback = request.get("fallbacks") == "default"
        need(with_fallback == ("server-side-fallback-2026-07-01" in beta), "fallbacks без заголовка")
        need(with_fallback != (model == "claude-haiku-5-5"), "у Haiku нет запасной модели на сервере")
        messages = request["messages"]
        paused = any(b["type"] == "server_tool_use" for b in messages[-1]["content"])
        need(messages[0]["role"] == "user", "первое сообщение не от пользователя")
        need(messages[-1]["role"] == "user" or paused, "последнее сообщение не от пользователя")
        for position, message in enumerate(messages):
            blocks = message["content"]
            need(message["role"] in ("user", "assistant") and isinstance(blocks, list) and blocks, "сообщение")
            uses = {b["id"] for b in blocks if b["type"] == "server_tool_use"}
            results = {b["tool_use_id"] for b in blocks if b["type"].endswith("_tool_result")}
            last = position == len(messages) - 1
            need(uses == results or (last and results < uses), "запуск кода без результата")
            for block in blocks:
                kind = block["type"]
                if kind == "text":
                    need(block["text"].strip(), "пустой текст")
                elif kind in ("image", "document"):
                    need(block["source"]["type"] == "file" and block["source"]["file_id"] in self.files, "файл")
                elif kind == "container_upload":
                    need(block["file_id"] in self.files, "файл для песочницы")
                elif kind == "thinking":
                    need(last, "размышления в старых сообщениях")
                else:
                    need(kind in ("server_tool_use", "bash_code_execution_tool_result"), f"блок {kind}")


def _last_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message["role"] == "user":
            return "\n".join(b["text"] for b in message["content"] if b["type"] == "text")
    return ""


def _error(kind: str, text_: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": text_}, "request_id": "req_1"}


# --- ответы Claude


def fails(status: int, kind: str, message: str, times: int = 10**9):
    left = [times]

    def reply(claude, http, request):
        if left[0] <= 0:
            return text("После ошибки")(claude, http, request)
        left[0] -= 1
        http.json(status, _error(kind, message))

    return reply


def usage(fresh=100, written=0, read=0, output=1, hour=True, **more) -> dict:
    parts = {"ephemeral_5m_input_tokens": 0 if hour else written, "ephemeral_1h_input_tokens": written if hour else 0}
    return {
        "input_tokens": fresh,
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": read,
        "cache_creation": parts,
        "output_tokens": output,
        **more,
    }


def stream(blocks, stop="end_turn", start=None, end=None, model=None, container=None, pause=0.0, cut=""):
    """Ответ потоком. Текст уходит кусками по 40 знаков. cut: оборвать связь (broken), молча закончить (quiet), ошибка (error)."""

    def reply(claude, http, request):
        http.send_response(200)
        http.send_header("content-type", "text/event-stream")
        http.send_header("transfer-encoding", "chunked")
        http.end_headers()

        def send(kind, **data):
            http.chunk(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())

        opening = {
            "id": f"msg_{claude.number()}",
            "type": "message",
            "role": "assistant",
            "model": model or request["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": start or usage(),
        }
        send("message_start", message=opening)
        send("ping")
        ready = blocks(claude, request) if callable(blocks) else blocks
        for index, block in enumerate(ready):
            kind = block["type"]
            if kind == "text":
                send("content_block_start", index=index, content_block={"type": "text", "text": ""})
                for at in range(0, len(block["text"]), 40):
                    delta = {"type": "text_delta", "text": block["text"][at : at + 40]}
                    send("content_block_delta", index=index, delta=delta)
                    time.sleep(pause)
            elif kind == "thinking":
                empty = {"type": "thinking", "thinking": "", "signature": ""}
                send("content_block_start", index=index, content_block=empty)
                time.sleep(pause)
                delta = {"type": "signature_delta", "signature": block["signature"]}
                send("content_block_delta", index=index, delta=delta)
            elif kind == "server_tool_use":
                send("content_block_start", index=index, content_block={**block, "input": {}})
                delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                send("content_block_delta", index=index, delta=delta)
            else:
                send("content_block_start", index=index, content_block=block)
            send("content_block_stop", index=index)
        if cut:
            if cut == "error":
                send("error", error={"type": "overloaded_error", "message": "Overloaded"})
            if cut == "quiet":
                http.chunk(b"")
            http.close_connection = True
            return
        about = {"id": container, "expires_at": "2026-12-31T00:00:00Z"} if container else None
        if container:
            claude.containers.add(container)
        send(
            "message_delta",
            delta={"stop_reason": stop, "stop_sequence": None, "container": about},
            usage=end or {"output_tokens": 50},
        )
        send("message_stop")
        http.chunk(b"")

    return reply


THINKING = {"type": "thinking", "signature": "c2lnbmF0dXJl"}


def text(words: str, **options):
    return stream([THINKING, {"type": "text", "text": words}], **options)


def code(claude, files: list[str], number: int = 1) -> list[dict]:
    """Запуск команды в песочнице, после которого остались файлы."""
    use = f"srvtoolu_{claude.number()}_{number}"
    result = {
        "type": "bash_code_execution_result",
        "stdout": "",
        "stderr": "",
        "return_code": 0,
        "content": [{"type": "bash_code_execution_output", "file_id": f} for f in files],
    }
    return [
        {"type": "server_tool_use", "id": use, "name": "bash_code_execution", "input": {"command": "python make.py"}},
        {"type": "bash_code_execution_tool_result", "tool_use_id": use, "content": result},
    ]
