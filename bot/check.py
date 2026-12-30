"""Проверка перед запуском: токен, ключ и всё, чем бот пользуется у Claude.

Печатает латиницей: консоль Windows показывает русские буквы не всегда.
"""

import json
import tempfile
from dataclasses import replace
from pathlib import Path

import anthropic
import httpx2

from .claude import Answer, Claude, explain
from .money import MODELS
from .store import Store
from .telegram import Telegram, TelegramError

OK, TELEGRAM_FAILED, KEY_REJECTED, NO_MONEY, CLAUDE_FAILED, FILES_FAILED = 0, 10, 20, 30, 40, 50


async def check(config) -> int:
    telegram = Telegram(config.telegram_token, config.telegram_api)
    try:
        me = await telegram.call("getMe")
    except (TelegramError, httpx2.TransportError) as error:
        print(f"Telegram: OSHIBKA. {getattr(error, 'text', type(error).__name__)}")
        return TELEGRAM_FAILED
    finally:
        await telegram.close()
    print(f"Telegram: OK, bot @{me['username']}")

    with tempfile.TemporaryDirectory() as folder:
        store = Store(":memory:")
        claude = Claude(replace(config, data_dir=Path(folder)), store)
        try:
            return await _check_claude(claude, store, config.model, Path(folder))
        finally:
            await claude.close()


async def _check_claude(claude: Claude, store: Store, model: str, folder: Path) -> int:
    name = MODELS[model].name if model in MODELS else model
    answer = await _ask(claude, store, model, [{"type": "text", "text": "Reply with one word: OK"}])
    if answer.stop != "end_turn":
        return _failed(f"Claude ({name})", answer)
    print(f"Claude: OK, {name}, ${answer.usd:.4f}")
    spent = answer.usd

    # Файлы и песочницу проверяем на самой дешёвой модели.
    source = folder / "numbers.csv"
    source.write_text("a,b\n1,2\n")
    try:
        stored = await claude.upload(0, source, "Числа.csv", "text/csv")
    except (anthropic.APIError, httpx2.HTTPError) as error:
        print(f"Fajly: OSHIBKA. {type(error).__name__}: {error}")
        return FILES_FAILED
    task = 'Copy the attached CSV file to "$OUTPUT_DIR/Итог.csv" with bash, then reply with one word: OK'
    answer = await _ask(
        claude,
        store,
        "claude-haiku-5-5",
        [{"type": "container_upload", "file_id": stored}, {"type": "text", "text": task}],
    )
    spent += answer.usd
    files, name = answer.files(), ""
    if files:
        name = await claude.download(files[0], folder / "result.csv")
    await claude.forget([stored, *files])
    if name != "Итог.csv" or (folder / "result.csv").read_bytes() != source.read_bytes():
        print(f"Pesochnica: OSHIBKA. {answer.error or answer.stop}, fajl {ascii(name)}")
        print(json.dumps(answer.history())[:1500])
        return FILES_FAILED
    print(f"Pesochnica i fajly: OK. Proverka stoila ${spent:.4f}")
    return OK


async def _ask(claude: Claude, store: Store, model: str, content: list[dict]) -> Answer:
    chat = store.chat(store.new_chat("check", model))
    answer = Answer()
    await claude.answer(chat, [{"role": "user", "content": content}], 4000, answer, budget=0.5)
    return answer


def _failed(what: str, answer: Answer) -> int:
    text = str(answer.error or answer.stop)
    print(f"{what}: OSHIBKA. {text}")
    if answer.error is None:
        return CLAUDE_FAILED
    if "деньги" in explain(answer.error)[0]:
        return NO_MONEY
    return KEY_REJECTED if getattr(answer.error, "status_code", 0) == 401 else CLAUDE_FAILED
