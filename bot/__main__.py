"""Запуск: python -m bot. Проверка настроек: python -m bot --check."""

import argparse
import asyncio
import logging
import signal
import sys

from .app import BadToken, Bot
from .check import check
from .config import Config, ConfigError

BAD_SETTINGS = 78  # служба с таким кодом не перезапускается, см. install.sh


async def serve(config: Config) -> None:
    bot = Bot(config)
    work = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, work.cancel)
    try:
        await bot.run()
    except asyncio.CancelledError:
        logging.info("stopping")
    finally:
        await bot.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="bot")
    parser.add_argument("--check", action="store_true", help="check the token, the key and the features in use")
    options = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # иначе в журнал попадут адреса с токеном
    logging.getLogger("httpcore2").setLevel(logging.WARNING)
    try:
        config = Config.from_env()
    except ConfigError as error:
        print(f"Settings: {error}", file=sys.stderr)
        return BAD_SETTINGS
    if options.check:
        return asyncio.run(check(config))
    try:
        asyncio.run(serve(config))
    except BadToken:
        print("Telegram rejected the bot token", file=sys.stderr)
        return BAD_SETTINGS
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
