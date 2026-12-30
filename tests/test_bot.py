"""Бот целиком против подставных серверов: python -m unittest."""

import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from bot import talk
from bot.app import Bot
from bot.config import Config
from bot.money import Limits
from bot.store import Store

from . import fakes
from .fakes import THINKING, code, fails, stream, text, usage

os.environ["NO_PROXY"] = "127.0.0.1"
talk.QUIET = 0.15

PAGE = '<artifact name="counter.html">\n<!doctype html><button onclick="n.textContent++">+</button><b id=n>0</b>\n</artifact>'


class BotCase(unittest.TestCase):
    settings: dict = {}

    def setUp(self):
        self.telegram, self.claude = fakes.Telegram(), fakes.Claude()
        os.environ["ANTHROPIC_BASE_URL"] = self.claude.server.url
        self._folder = tempfile.TemporaryDirectory()
        self.config = Config(
            telegram_token=fakes.TOKEN,
            anthropic_key=fakes.KEY,
            pair_code="code",
            data_dir=Path(self._folder.name),
            utc_offset=7,
            telegram_api=self.telegram.server.url,
            **self.settings,
        )
        self.start()
        self.telegram.message(text="/start code")
        self.telegram.wait_text("отвечает только вам")

    def tearDown(self):
        self.stop()
        self._folder.cleanup()
        self.assertEqual(self.telegram.problems, [])
        self.assertEqual(self.claude.problems, [])

    def start(self):
        ready = threading.Event()

        def work():
            async def main():
                self.bot, self._loop, self._task = Bot(self.config), asyncio.get_running_loop(), asyncio.current_task()
                ready.set()
                try:
                    await self.bot.run()
                except asyncio.CancelledError:
                    pass
                finally:
                    await self.bot.close()

            asyncio.run(main())

        self._thread = threading.Thread(target=work)
        self._thread.start()
        ready.wait()

    def stop(self):
        self._loop.call_soon_threadsafe(self._task.cancel)
        self._thread.join(20)
        self.assertFalse(self._thread.is_alive())

    def rows(self, query: str, *values) -> list[tuple]:
        with closing(sqlite3.connect(self.config.data_dir / "bot.db", isolation_level=None)) as db:
            return db.execute(query, values).fetchall()

    def ask(self, question: str, expect: str = "Ответ", **more) -> str:
        """Задаёт вопрос и ждёт ответ, которого ещё не было."""
        before = len(self.telegram.texts())
        self.telegram.message(text=question, **more)
        return self.telegram.wait(lambda: next((t for t in self.telegram.texts()[before:] if expect in t), None))

    def settle(self):
        """Ждёт, пока бот закончит с текущим сообщением."""
        self.telegram.wait(lambda: all(t._loop is None or t._loop.done() for t in list(self.bot.talks.values())))


class Basics(BotCase):
    def test_owner_only(self):
        self.telegram.message(user=8, text="/start code")
        self.telegram.message(user=8, text="привет")
        self.ask("привет")
        self.settle()
        self.assertEqual({c["chat_id"] for _, c in self.telegram.calls if "chat_id" in c}, {7})
        self.assertEqual(len(self.claude.requests), 1)

    def test_conversation(self):
        self.claude.script["столица"] = text("<title>Столица Перу</title>\n**Лима**, цена $5 и $6, List<String>.")
        answer = self.ask("столица Перу?", "Лима")
        self.assertEqual(answer, "Лима, цена $5 и $6, List<String>.")
        self.settle()
        self.ask("а население?")
        self.settle()
        first, second = self.claude.requests
        asked = first["messages"][0]["content"][0]["text"]
        self.assertRegex(asked, r"^<time>\d{4}-\d\d-\d\d \d\d:\d\d \w+</time>\nстолица Перу\?$")
        self.assertEqual(first["model"], "claude-opus-5-6")
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        self.assertEqual(second["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual([m["role"] for m in second["messages"]], ["user", "assistant", "user"])
        self.assertEqual(second["messages"][:1], first["messages"])
        self.assertEqual([b["type"] for b in second["messages"][1]["content"]], ["text"])
        self.telegram.message(text="/chats")
        self.telegram.wait_text("Ваши чаты (1)")
        menu = self.telegram.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(menu[0][0]["text"], "● Столица Перу")

    def test_table_is_rich_with_plain_fallback(self):
        self.claude.script["таблица"] = text("## Итог\n| a | b |\n|---|---|\n| 1 | <x> |")
        self.assertIn("<table>", self.ask("таблица", "<table>"))
        self.settle()
        self.telegram.fail["sendRichMessage"] = (400, "Bad Request: can't parse")
        self.assertIn("a | b", self.ask("таблица", "a | b"))

    def test_long_answer_is_whole(self):
        words = "\n\n".join(f"Абзац {i}. " + "слово " * 40 for i in range(60))
        self.claude.script["длинный"] = text(words)
        self.telegram.fail["sendRichMessage"] = (400, "Bad Request")
        self.ask("длинный", "Абзац 59")
        joined = "\n".join(self.telegram.texts())
        self.assertTrue(all(f"Абзац {i}." in joined for i in range(60)))

    def test_preview_and_stop_button(self):
        self.claude.script["сказка"] = text("Жили-были дед и баба. " * 200, pause=0.05)
        self.telegram.message(text="сказка")
        shown = self.telegram.wait(lambda: [d for d in self.telegram.sent("sendMessageDraft") if "Жили" in d["text"]])
        self.assertTrue(shown[-1]["can_stop"])
        self.telegram.push("stopped_message_generation", {"chat": {"id": 7}, "draft_id": shown[-1]["draft_id"]})
        self.telegram.wait_text("Остановлено")
        partial = next(t for t in self.telegram.texts() if "Жили" in t)
        self.assertLess(len(partial), 3000)
        self.settle()
        self.assertGreater(self.rows("SELECT usd FROM spend")[0][0], 0.0004)
        self.ask("дальше")
        self.assertIn("Жили", self.claude.requests[-1]["messages"][1]["content"][0]["text"])

    def test_stop_command(self):
        self.telegram.message(text="/stop")
        self.telegram.wait_text("ничего не пишу")
        self.claude.script["долго"] = text("слово " * 500, pause=0.05)
        self.telegram.message(text="долго")
        self.telegram.wait(lambda: self.claude.requests)
        self.telegram.message(text="/stop")
        self.telegram.wait_text("Остановлено")

    def test_drafts_not_supported(self):
        self.telegram.fail["sendMessageDraft"] = (400, "Bad Request: not supported")
        self.claude.script["вопрос"] = text("Готово " * 60, pause=0.1)
        self.ask("вопрос", "Готово")
        self.assertTrue(self.telegram.sent("sendChatAction"))

    def test_split_message_and_queue(self):
        long = "я" * 4096
        self.telegram.message(text=long)
        self.telegram.message(text="конец")
        self.telegram.wait_text("Ответ")
        self.assertIn(long + "конец", self.claude.requests[0]["messages"][0]["content"][0]["text"])
        self.claude.script["первый"] = text("Раз", pause=0.6)
        self.telegram.message(text="первый")
        self.telegram.wait(lambda: len(self.claude.requests) == 2)
        self.telegram.message(text="второй")
        self.telegram.wait(lambda: len(self.claude.requests) == 3)
        self.assertEqual([m["role"] for m in self.claude.requests[2]["messages"]][-2:], ["assistant", "user"])

    def test_forward_and_quote(self):
        origin = {"type": "channel", "chat": {"id": 1, "type": "channel", "title": "Новости"}, "message_id": 5}
        self.telegram.message(text="что думаешь?")
        self.telegram.message(text="Курс вырос", forward_origin=origin)
        self.telegram.wait_text("Ответ")
        sent = self.claude.requests[0]["messages"][0]["content"][0]["text"]
        self.assertIn("что думаешь?\n\n[Переслано: Новости]\nКурс вырос", sent)
        self.settle()
        self.telegram.message(text="почему?", reply_to_message={"message_id": 3, "text": "Ответ"})
        self.telegram.wait(lambda: len(self.claude.requests) == 2)
        self.assertIn("> Ответ\nпочему?", self.claude.requests[1]["messages"][-1]["content"][0]["text"])

    def test_voice(self):
        self.telegram.message(voice={"file_id": "x", "duration": 3})
        self.telegram.wait_text("Голосовые")
        self.assertEqual(self.claude.requests, [])


class Files(BotCase):
    def test_small_page_is_widget_and_file(self):
        self.claude.script["счётчик"] = text(f"<title>Счётчик</title>\nГотово.\n\n{PAGE}")
        self.assertEqual(self.ask("счётчик", "Готово"), "Готово.")
        document = self.telegram.wait(lambda: self.telegram.sent("sendDocument"))[0]["document"]
        self.assertEqual(document["name"], "counter.html")
        self.assertTrue(document["data"].startswith(b"<!doctype html>"))
        self.assertEqual(self.telegram.sent("sendWidget")[0]["html"].encode(), document["data"])

    def test_big_or_form_page_is_only_file(self):
        big = "".join(f"<p>{i * 7919 % 100003}{i * 104729 % 1000003}</p>" for i in range(3000))
        self.claude.script["большая"] = text(f'Вот. <artifact name="big.html"><!doctype html>{big}</artifact>')
        self.claude.script["форма"] = text('Вот. <artifact name="form.html"><!doctype html><input id=a></artifact>')
        self.ask("большая", "Вот")
        self.settle()
        self.ask("форма", "Вот")
        self.telegram.wait(lambda: len(self.telegram.sent("sendDocument")) == 2)
        self.assertEqual(self.telegram.sent("sendWidget"), [])

    def test_widget_not_supported(self):
        self.telegram.fail["sendWidget"] = (404, "Not Found")
        self.claude.script["счётчик"] = text(PAGE)
        self.telegram.message(text="счётчик")
        self.telegram.wait(lambda: self.telegram.sent("sendDocument"))

    def test_unfinished_page(self):
        self.claude.script["страница"] = text('Делаю.\n<artifact name="a.html"><!doctype html><p>', stop="max_tokens")
        self.ask("страница", "Делаю")
        note = self.telegram.wait_text("не дописан")
        self.assertIn("Файл a.html не дописан", note)
        self.assertIn("слишком длинным", note)

    def test_sandbox_files_and_container(self):
        def report(claude, request):
            files = [claude.add_file("chart.png", b"\x89PNG" + b"0" * 100), claude.add_file("отчёт.xlsx", b"PK" * 50)]
            return [THINKING, *code(claude, files), THINKING, {"type": "text", "text": "Готов отчёт."}]

        self.claude.script["отчёт"] = stream(report, container="container_1")
        self.ask("отчёт", "Готов отчёт")
        self.settle()
        self.assertEqual(self.telegram.sent("sendPhoto")[0]["photo"]["name"], "chart.png")
        self.assertEqual(self.telegram.sent("sendDocument")[0]["document"]["data"], b"PK" * 50)
        self.ask("ещё")
        self.assertEqual(self.claude.requests[1]["container"], "container_1")
        kinds = [b["type"] for b in self.claude.requests[1]["messages"][1]["content"]]
        self.assertEqual(kinds, ["server_tool_use", "bash_code_execution_tool_result", "text"])
        self.settle()
        gone = fails(400, "invalid_request_error", "container_1: container has expired", times=1)
        self.claude.script["после"] = gone
        self.ask("после", "После ошибки")
        self.settle()
        self.assertNotIn("container", self.claude.requests[-1])
        self.assertEqual(self.rows("SELECT container FROM chats"), [(None,)])

    def test_sandbox_file_is_lost(self):
        self.claude.script["отчёт"] = stream(lambda c, r: [*code(c, ["file_gone"]), {"type": "text", "text": "Вот."}])
        self.ask("отчёт", "Вот")
        self.telegram.wait_text("Не получилось забрать файл")

    def test_photo_album(self):
        for caption in ("что тут?", None):
            sizes = [self.telegram.file(b"small"), self.telegram.file(b"large")]
            self.telegram.message(photo=sizes, media_group_id="1", **({"caption": caption} if caption else {}))
        self.telegram.wait_text("Ответ")
        content = self.claude.requests[0]["messages"][0]["content"]
        self.assertEqual([b["type"] for b in content], ["image", "image", "text"])
        self.assertEqual({f["body"] for f in self.claude.files.values()}, {b"large"})
        self.assertTrue(content[2]["text"].endswith("что тут?"))

    def test_documents(self):
        cases = [
            ("a.pdf", "application/pdf", b"%PDF-1.7", ["document", "container_upload", "text"]),
            ("a.png", "image/png", b"\x89PNG", ["image", "container_upload", "text"]),
            ("a.xlsx", "application/zip", b"PK", ["container_upload", "text"]),
            ("a.csv", "text/csv", "дата;цена".encode("cp1251"), ["text"]),
            ("b.csv", "text/csv", b"1,2\n" * 10_000, ["container_upload", "text"]),
        ]
        for name, mime, body, kinds in cases:
            with self.subTest(name):
                self.ask("/new", "Новый чат")
                count = len(self.claude.requests)
                self.telegram.message(document=self.telegram.file(body, name, mime), caption="смотри")
                self.telegram.wait(lambda: len(self.claude.requests) > count)
                content = self.claude.requests[-1]["messages"][0]["content"]
                self.assertEqual([b["type"] for b in content], kinds)
                self.settle()
        texts = [r["messages"][0]["content"][-1]["text"] for r in self.claude.requests]
        self.assertIn('<file name="a.csv">\nдата;цена\n</file>', texts[3])
        self.assertIn("[Файл: a.xlsx]", texts[2])

    def test_too_big_file(self):
        file = self.telegram.file(b"x", "film.mkv", "video/x-matroska") | {"file_size": 30 * 2**20}
        self.telegram.message(document=file)
        self.telegram.wait_text("больше 20 МБ")
        self.assertEqual(self.claude.requests, [])
        self.settle()
        self.assertEqual(self.rows("SELECT count(*) FROM messages"), [(0,)])

    def test_long_or_locked_pdf_is_only_in_the_sandbox(self):
        for size, body in ((21_000, b"%PDF"), (100, b"%PDF /Encrypt")):
            with self.subTest(size=size, body=body):
                self.claude.count = size
                self.ask("/new", "Новый чат")
                self.telegram.message(document=self.telegram.file(body, "Отчёт: май?.pdf", "application/pdf"))
                self.telegram.wait_text("Ответ")
                self.settle()
                content = self.claude.requests[-1]["messages"][0]["content"]
                self.assertEqual([b["type"] for b in content], ["container_upload", "text"])
                self.assertIn("[Файл: Отчёт: май?.pdf]", content[1]["text"])
        self.assertEqual({f["name"] for f in self.claude.files.values()}, {"Отчёт_ май_.pdf"})


def priced(words: str, dollars: float, **more):
    """Ответ Opus 5.6 ровно на такую сумму: выходные токены по $20 за миллион."""
    return text(words, start=usage(fresh=0), end={"output_tokens": round(dollars / 20 * 1e6)}, **more)


class Money(BotCase):
    settings = {"day_usd": 1.0, "week_usd": 2.0}

    def notices(self) -> list[str]:
        return [t for t in self.telegram.texts() if t.startswith(("🟡", "🔴"))]

    def test_key_points(self):
        for cents in (10, 45, 5, 30, 20):
            self.claude.script[f"на {cents}"] = priced(f"Ответ за {cents}", cents / 100)
        self.ask("на 10", "за 10")
        self.settle()
        self.assertEqual(self.notices(), [])
        self.ask("на 45", "за 45")
        self.settle()
        self.assertEqual(len(self.notices()), 1)
        first = self.notices()[0]
        self.assertIn("Потрачено 50% дневного лимита", first)
        self.assertIn("Сегодня: $0.55 из $1.00 (55%)", first)
        self.assertRegex(first, r"Неделя с \d\d\.\d\d: \$0\.55 из \$2\.00 \(27%\)")
        self.ask("на 5", "за 5")
        self.settle()
        self.assertEqual(len(self.notices()), 1, "одна точка показана дважды")
        self.ask("на 30", "за 30")
        self.settle()
        self.assertIn("Потрачено 80% дневного лимита", self.notices()[1])
        self.ask("на 20", "за 20")
        self.settle()
        self.assertEqual(len(self.notices()), 3)
        last = self.notices()[2]
        self.assertIn("Дневной лимит исчерпан", last)
        self.assertIn("Сегодня: $1.10 из $1.00 (110%)", last)
        self.assertIn("<code>/limit 3 2</code>", last)

        count = len(self.claude.requests)
        self.telegram.message(text="ещё вопрос")
        self.telegram.wait_text("Когда поднимете лимит, отвечу и на это сообщение")
        self.settle()
        self.assertEqual(len(self.claude.requests), count, "при исчерпанном лимите запрос всё равно ушёл")

        self.telegram.message(text="и ещё один")
        self.telegram.wait(lambda: len([t for t in self.telegram.texts() if "Когда поднимете" in t]) == 2)
        self.settle()

        self.telegram.message(text="/limit 3,5 10")
        self.telegram.wait_text("Сегодня: $1.10 из $3.50 (31%)")
        self.telegram.wait(lambda: len(self.claude.requests) == count + 1)
        self.assertIn("ещё вопрос\n\nи ещё один", self.claude.requests[-1]["messages"][-1]["content"][0]["text"])

    def test_week_and_new_day(self):
        self.claude.script["дорого"] = priced("Дорого", 0.9)
        self.ask("дорого", "Дорого")
        self.settle()
        now = Limits.now
        try:
            Limits.now = lambda limits: now(limits) + timedelta(days=1)
            monday = self.bot.limits.now().weekday() == 0
            self.telegram.message(text="/limit")
            self.telegram.wait_text("Сегодня: $0.00 из $1.00 (0%)")
            if monday:
                self.skipTest("завтра начинается новая неделя")
            self.ask("дорого", "Дорого")
            self.settle()
        finally:
            Limits.now = now
        self.assertIn("80% недельного лимита", self.notices()[-1])

    def test_held_message_is_answered_next_day(self):
        self.claude.script["дорого"] = priced("Дорого", 1.0)
        self.ask("дорого", "Дорого")
        self.settle()
        self.telegram.message(text="вечерний вопрос")
        self.telegram.wait_text("Когда поднимете лимит")
        self.settle()
        now = Limits.now
        self.addCleanup(setattr, Limits, "now", now)
        Limits.now = lambda limits: now(limits) + timedelta(days=1)
        self.ask("доброе утро")
        self.assertIn("вечерний вопрос\n\nдоброе утро", self.claude.requests[-1]["messages"][-1]["content"][0]["text"])

    def test_advice_raises_the_tight_limit(self):
        cases = [((1, 5), 0.5, "2 5"), ((1, 5), 4.5, "6 10"), ((3, 2), 1.5, "3 7"), ((1, 9), 1.4, "3 9")]
        for (day, week), spent, expected in cases:
            with self.subTest(day=day, week=week, spent=spent):
                limits = Limits(Store(":memory:"), replace(self.config, day_usd=day, week_usd=week))
                limits.store.add_spend(None, "", spent)
                self.assertEqual(limits.higher(), f"<code>/limit {expected}</code>")
                limits.store.close()

    def test_costs_add_up(self):
        step = usage(fresh=100, written=2000, read=0, output=300, hour=False, type="message", model="claude-opus-5-6")
        again = usage(fresh=50, written=500, read=2100, output=200, hour=False, type="message", model="claude-opus-5-6")
        end = {"output_tokens": 500, "input_tokens": 150, "cache_creation_input_tokens": 2500}
        end |= {"cache_read_input_tokens": 2100, "iterations": [step, again]}
        self.claude.script["код"] = text("Посчитал", start=usage(100, 2000, hour=False), end=end)
        self.ask("код", "Посчитал")
        self.settle()
        expected = (150 * 4 + 2500 * 5 + 2100 * 0.2 + 500 * 20) / 1e6
        self.assertAlmostEqual(self.rows("SELECT usd FROM spend")[0][0], expected, places=9)

    def test_no_money_for_long_chat(self):
        self.ask("привет")
        self.settle()
        self.stop()
        self.rows("UPDATE chats SET tokens = 200000")
        self.start()
        self.telegram.message(text="вопрос")
        self.assertIn("/new", self.telegram.wait_text("Только прочитать этот чат"))
        self.settle()
        self.assertEqual(len(self.claude.requests), 1)
        self.assertEqual(self.rows("SELECT count(*) FROM messages"), [(2,)])

    def test_answer_is_cut_near_the_limit(self):
        self.claude.script["почти"] = priced("Почти всё", 0.95)
        self.ask("почти", "Почти")
        self.settle()
        self.claude.script["много"] = text("слово " * 100, stop="max_tokens")
        self.ask("много", "слово")
        self.assertEqual(self.claude.requests[-1]["max_tokens"], 4000)
        self.telegram.wait_text("не хватило денег")

    def test_runaway_answer_is_stopped(self):
        self.claude.script["почти"] = priced("Почти всё", 0.95)
        self.ask("почти", "Почти")
        self.settle()
        endless = [{"type": "text", "text": "абвгд " * 5000} for _ in range(20)]
        self.claude.script["бесконечно"] = stream(endless)
        self.telegram.message(text="бесконечно")
        self.telegram.wait_text("не хватило денег", 20)
        self.settle()
        self.assertLess(self.rows("SELECT max(usd) FROM spend WHERE id = 2")[0][0], 0.5)

    def test_wrong_limit(self):
        self.telegram.message(text="/limit много")
        self.telegram.wait_text("Напишите дневной и недельный лимит")
        self.telegram.message(text="/limit 0 5")
        self.telegram.wait(lambda: len([t for t in self.telegram.texts() if "Напишите дневной" in t]) == 2)


class Trouble(BotCase):
    def test_errors_are_explained(self):
        cases = [
            (fails(401, "authentication_error", "invalid x-api-key"), "не принял ключ", 1),
            (fails(400, "invalid_request_error", "Your credit balance is too low to access"), "кончились деньги", 1),
            (fails(400, "invalid_request_error", "You have reached your specified API usage limits"), "в консоли", 1),
            (fails(400, "invalid_request_error", "image <too> large"), "Причина: image &lt;too&gt; large", 0),
            (fails(429, "rate_limit_error", "slow down"), "просит подождать", 1),
            (fails(529, "overloaded_error", "Overloaded"), "перегружен", 1),
        ]
        for number, (reply, expected, kept) in enumerate(cases):
            with self.subTest(expected):
                self.ask("/new", "Новый чат")
                self.claude.script[f"случай {number}"] = reply
                self.telegram.message(text=f"случай {number}")
                self.telegram.wait_text(expected, 20)
                self.settle()
                chat = self.rows("SELECT max(id) FROM chats")[0][0]
                self.assertEqual(self.rows("SELECT count(*) FROM messages WHERE chat = ?", chat), [(kept,)])

    def test_connection_is_cut(self):
        cases = {"broken": "Связь с Claude оборвалась", "quiet": "Связь с Claude оборвалась", "error": "перегружен"}
        for cut, note in cases.items():
            with self.subTest(cut):
                self.ask("/new", "Новый чат")
                self.claude.script["обрыв"] = text("Начало ответа. " * 10, cut=cut)
                self.ask("обрыв", "Начало ответа")
                self.telegram.wait(lambda: note in self.telegram.texts()[-1])
                self.settle()
                self.ask("ещё раз")
                roles = [m["role"] for m in self.claude.requests[-1]["messages"]]
                self.assertEqual(roles, ["user", "assistant", "user"])
                self.settle()
        self.assertGreater(min(usd for (usd,) in self.rows("SELECT usd FROM spend")), 0.0003)

    def test_refusal(self):
        self.claude.script["плохое"] = text("Нач", stop="refusal")
        self.telegram.message(text="плохое")
        self.telegram.wait_text("Opus 5.6 отказывается отвечать")
        self.settle()
        self.assertFalse(any(t.startswith("Нач") for t in self.telegram.texts()))
        self.ask("хорошее")
        self.assertEqual(len(self.claude.requests[-1]["messages"]), 1)

    def test_fallback_model(self):
        declined = usage(1000, output=0, type="message", model="claude-opus-5-6")
        served = usage(1000, output=100, type="fallback_message", model="claude-opus-4-8")
        blocks = [
            {"type": "fallback", "from": {"model": "claude-opus-5-6"}, "to": {"model": "claude-opus-4-8"}},
            {"type": "text", "text": "Ответ запасной"},
        ]
        end = {"output_tokens": 100, "input_tokens": 1000, "iterations": [declined, served]}
        self.claude.script["тема"] = stream(blocks, end=end, model="claude-opus-4-8")
        self.ask("тема", "Ответ запасной")
        self.telegram.wait_text("запасная модель claude-opus-4-8")
        self.settle()
        spent = self.rows("SELECT usd FROM spend")[0][0]
        self.assertAlmostEqual(spent, (1000 * 4 + 1000 * 5 + 100 * 25) / 1e6, places=9)
        self.ask("дальше")
        self.assertEqual([b["type"] for b in self.claude.requests[-1]["messages"][1]["content"]], ["text"])

    def test_pause_turn(self):
        def first(claude, http, request):
            if request["messages"][-1]["role"] == "assistant":
                return text("Досчитал", container="container_9")(claude, http, request)
            start = lambda c, r: [THINKING, *code(c, []), {"type": "text", "text": "Считаю."}]
            return stream(start, stop="pause_turn", container="container_9")(claude, http, request)

        self.claude.script["долго считать"] = first
        self.assertEqual(self.ask("долго считать", "Досчитал"), "Считаю.\n\nДосчитал")
        second = self.claude.requests[1]
        self.assertEqual(second["container"], "container_9")
        self.assertEqual(second["messages"][-1]["content"][0]["type"], "thinking")

    def test_telegram_asks_to_wait(self):
        self.telegram.fail["sendMessage"] = (429, "Too Many Requests", 1)
        self.ask("привет")

    def test_restart(self):
        self.claude.script["долго"] = text("слово " * 400, pause=0.05)
        self.telegram.message(text="долго")
        self.telegram.wait(lambda: any("слово" in d["text"] for d in self.telegram.sent("sendMessageDraft")))
        self.stop()
        self.assertTrue(any("Бот перезапускается" in t for t in self.telegram.texts()))
        self.rows("UPDATE chats SET busy = '[7, null]'")  # как после внезапной остановки
        self.start()
        self.telegram.wait_text("Бот перезапустился, ответ в чате «долго» потерян")
        self.ask("продолжай")
        self.assertEqual(len(self.claude.requests), 2)


class Chats(BotCase):
    def buttons(self) -> list[dict]:
        keyboards = [c["reply_markup"] for _, c in self.telegram.calls if "reply_markup" in c]
        return [button for row in keyboards[-1]["inline_keyboard"] for button in row]

    def press(self, label: str):
        button = next(b for b in self.buttons() if label in b["text"])
        self.telegram.press(button["callback_data"])

    def test_switch_and_delete(self):
        self.claude.script["про котов"] = text("<title>Коты</title>\nМурчат.")
        self.claude.script["про собак"] = text("<title>Собаки</title>\nЛают.")
        self.ask("про котов", "Мурчат")
        self.settle()
        self.ask("/new", "Новый чат")
        self.ask("про собак", "Лают")
        self.settle()
        self.assertEqual(len(self.claude.requests[-1]["messages"]), 1, "переписка чатов смешалась")
        self.ask("/chats", "Ваши чаты (2)")
        self.assertEqual([b["text"] for b in self.buttons()], ["● Собаки", "Коты", "＋ Новый чат"])
        self.press("Коты")
        opened = self.telegram.wait_text("Открыт чат «Коты»")
        self.assertIn("<b>Вы:</b> про котов", opened)
        self.assertIn("<b>Claude:</b> Мурчат.", opened)
        self.ask("ещё")
        self.settle()
        self.assertIn("про котов", self.claude.requests[-1]["messages"][0]["content"][0]["text"])
        self.ask("/delete", "Удалить чат «Коты»")
        self.press("Удалить")
        self.telegram.wait_text("Чат «Коты» удалён")
        self.assertEqual(self.rows("SELECT title FROM chats"), [("Собаки",)])
        self.assertEqual(self.rows("SELECT count(*) FROM messages"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM spend"), [(3,)], "расходы удалились вместе с чатом")

    def test_delete_removes_files_and_stops_answer(self):
        self.claude.script["долго"] = text("слово " * 400, pause=0.05)
        self.telegram.message(document=self.telegram.file(b"PK", "a.xlsx", "x/y"), caption="долго")
        self.telegram.wait(lambda: self.claude.requests)
        self.ask("/delete", "Удалить чат")
        self.press("Удалить")
        self.telegram.wait_text("удалён")
        self.telegram.wait(lambda: self.claude.deleted)
        time.sleep(0.5)
        self.assertFalse([t for t in self.telegram.texts() if "слово" in t or "Остановлено" in t])

    def test_answer_for_another_chat_is_marked(self):
        self.claude.script["медленно"] = text("<title>Медленный</title>\nСделано", pause=0.8)
        self.telegram.message(text="медленно")
        self.telegram.wait(lambda: self.claude.requests)
        self.ask("/new", "Новый чат")
        self.assertEqual(self.telegram.wait_text("Сделано"), "Чат «Медленный»\n\nСделано")

    def test_many_chats(self):
        for number in range(20):
            self.ask("/new", "Новый чат")
            self.ask(f"чат номер {number}")
            self.settle()
        self.ask("/chats", "Ваши чаты (20)")
        self.assertEqual(len(self.buttons()), 8 + 1 + 1)
        self.press("Старше")
        self.telegram.wait(lambda: any("номер 11" in b["text"] for b in self.buttons()))
        self.press("Старше")
        self.telegram.wait(lambda: any("номер 0" in b["text"] for b in self.buttons()))
        self.assertFalse(any("Старше" in b["text"] for b in self.buttons()))

    def test_new_with_text(self):
        self.ask("привет")
        self.settle()
        self.ask("/new сколько будет 2+2")
        self.assertIn("сколько будет 2+2", self.claude.requests[-1]["messages"][0]["content"][0]["text"])

    def test_two_chats_answer_at_once(self):
        self.claude.script["первый"] = text("Ответ на первый", pause=1)
        self.telegram.message(text="первый")
        self.telegram.wait(lambda: self.claude.requests)
        self.ask("/new второй", "Ответ")
        self.assertFalse(any("на первый" in t for t in self.telegram.texts()))
        self.telegram.wait_text("Ответ на первый")

    def test_demonstration(self):
        self.ask("/test", "Должны прийти")
        self.assertIn("<table>", "".join(self.telegram.texts()))
        self.assertEqual(len(self.telegram.sent("sendWidget")), 1)
        self.assertEqual(self.telegram.sent("sendDocument")[0]["document"]["name"], "test.html")
        self.assertEqual(self.claude.requests, [])

    def test_model(self):
        self.ask("/model", "Кто отвечает")
        self.assertIn("✓ Opus 5.6", [b["text"] for b in self.buttons()])
        self.press("Haiku")
        self.telegram.wait(lambda: "✓ Haiku 5.5" in [b["text"] for b in self.buttons()])
        self.ask("привет")
        self.assertEqual(self.claude.requests[-1]["model"], "claude-haiku-5-5")

    def test_long_chat_is_shortened(self):
        def reply(claude, http, request):
            asked = sum(m["role"] == "user" for m in request["messages"])
            size = {"output_tokens": 50, "input_tokens": 2500 + 1000 * asked}
            text("Ответ", end=size)(claude, http, request)

        self.stop()
        self.config = replace(self.config, context_tokens=5000)
        self.start()
        self.claude.script["This conversation has become long"] = text("Обсуждали котов.")
        self.claude.script["вопрос"] = reply
        for number in range(4):  # после третьего вопроса чат уже длинный, но сжимать его ещё невыгодно
            self.ask(f"вопрос {number}")
            self.settle()
        self.assertEqual(len(self.claude.requests), 4)
        self.ask("вопрос 4")
        self.telegram.wait_text("сжал в краткое содержание")
        self.settle()
        self.assertIn("last 1 message(s)", self.claude.requests[-1]["messages"][-1]["content"][0]["text"])
        self.assertTrue(3500 < self.rows("SELECT tokens FROM chats")[0][0] < 3700)
        self.ask("вопрос 5")
        self.settle()
        messages = self.claude.requests[-1]["messages"]
        self.assertIn("Обсуждали котов.", messages[0]["content"][0]["text"])
        self.assertEqual([m["content"][0]["text"][-8:] for m in messages[1:]], ["вопрос 4", "Ответ", "вопрос 5"])
        self.assertEqual(len(self.claude.requests), 7, "чат снова сжат, хотя уже короткий")


class Topics(BotCase):
    def test_topics(self):
        self.ask("/topics", "Темы включены")
        self.claude.script["про море"] = text("<title>Море</title>\nСолёное.")
        self.ask("про море", "Солёное", thread=31)
        self.settle()
        self.assertEqual(self.telegram.sent("sendMessage")[-1]["message_thread_id"], 31)
        renamed = {"chat_id": 7, "message_thread_id": 31, "name": "Море"}
        self.assertEqual(self.telegram.sent("editForumTopic"), [renamed])
        self.ask("другое", thread=32)
        self.assertEqual(len(self.claude.requests[-1]["messages"]), 1)
        self.settle()
        self.ask("/new", "Открыл новую тему: https://t.me/my_bot/", thread=32)
        self.telegram.wait(lambda: "Новый чат. Пишите." in self.telegram.texts()[-1])
        self.ask("/new сразу вопрос", thread=32)
        self.settle()
        fresh = self.telegram.sent("sendMessage")[-1]["message_thread_id"]
        self.assertGreater(fresh, 100)
        self.telegram.dead_threads.add(31)
        self.ask("ещё", thread=31)
        self.assertNotIn("message_thread_id", self.telegram.sent("sendMessage")[-1])
        self.settle()
        self.ask("/topics", "Темы выключены")
        self.ask("/chats", "Ваши чаты (3)")
        self.telegram.press("open:1")
        self.telegram.wait_text("Открыт чат «Море»")
        self.ask("и снова")
        self.assertIn("про море", self.claude.requests[-1]["messages"][0]["content"][0]["text"])

    def test_topic_cannot_be_created(self):
        self.ask("/topics", "Темы включены")
        self.telegram.fail["createForumTopic"] = (400, "Bad Request: BOT_TOPIC_WRONG_HOME")
        self.ask("/new", "Новый чат. Пишите.")
        self.ask("привет")


class CommandLine(unittest.TestCase):
    def setUp(self):
        self.telegram, self.claude = fakes.Telegram(), fakes.Claude()
        self.folder = tempfile.TemporaryDirectory()
        self.env = {
            "PATH": os.environ["PATH"],
            "NO_PROXY": "127.0.0.1",
            "TELEGRAM_BOT_TOKEN": fakes.TOKEN,
            "ANTHROPIC_API_KEY": fakes.KEY,
            "ANTHROPIC_BASE_URL": self.claude.server.url,
            "TELEGRAM_API": self.telegram.server.url,
            "STATE_DIRECTORY": self.folder.name,
            "PAIR_CODE": "code",
        }
        self.claude.script["with bash"] = stream(
            lambda c, r: [*code(c, [c.add_file("Итог.csv", b"a,b\n1,2\n")]), {"type": "text", "text": "OK"}]
        )

    def tearDown(self):
        self.folder.cleanup()
        self.assertEqual(self.telegram.problems + self.claude.problems, [])

    def bot(self, *options, **env) -> subprocess.CompletedProcess:
        command = [sys.executable, "-m", "bot", *options]
        return subprocess.run(command, env=self.env | env, capture_output=True, text=True, timeout=60)

    def test_check(self):
        done = self.bot("--check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("bot @my_bot", done.stdout)
        self.assertIn("Pesochnica i fajly: OK", done.stdout)
        self.assertTrue(done.stdout.isascii())
        self.assertEqual(self.claude.files, {})

    def test_check_failures(self):
        self.assertEqual(self.bot("--check", TELEGRAM_BOT_TOKEN="1:wrong").returncode, 10)
        self.assertEqual(self.bot("--check", ANTHROPIC_API_KEY="wrong").returncode, 20)
        self.claude.script = {"with bash": text("Не вышло")}
        self.assertEqual(self.bot("--check").returncode, 50)
        self.claude.script = {"": fails(400, "invalid_request_error", "Your credit balance is too low")}
        self.assertEqual(self.bot("--check").returncode, 30)

    def test_bad_settings(self):
        self.assertEqual(self.bot(TELEGRAM_BOT_TOKEN="").returncode, 78)
        self.assertEqual(self.bot(TELEGRAM_BOT_TOKEN="1:wrong").returncode, 78)
        self.assertEqual(self.bot(LIMIT_POINTS="50,200").returncode, 78)
        self.assertEqual(self.bot(LIMIT_DAY_USD="0").returncode, 78)

    def test_service_stops_and_keeps_secrets(self):
        command = [sys.executable, "-m", "bot"]
        process = subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.telegram.message(text="/start code")
        self.telegram.wait_text("отвечает только вам")
        self.telegram.message(text="привет")
        self.telegram.wait_text("Ответ")
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=20)
        self.assertEqual(process.returncode, 0, output)
        for secret in (fakes.TOKEN, fakes.KEY, "привет", "Ответ"):
            self.assertNotIn(secret, output)
        self.assertRegex(output, r"chat 1: claude-opus-5-6, prompt \d+, output \d+, \$0\.\d+")


if __name__ == "__main__":
    unittest.main()
