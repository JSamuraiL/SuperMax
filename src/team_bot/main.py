import asyncio
import logging
import signal
import os

from aiogram.methods import GetUpdates
from aiogram.types import BotCommand
from sqlalchemy import text

from .config import Settings, secret
from .db import Database, make_engine
from .models import Processed
from .openrouter import create_router
from .runtime import cleanup, loop, run_job, schedule_tick, send_tick
from .security import Vault
from .service import Service
from .message_cleanup import tick as cleanup_messages
from .network import create_bot, diagnostic_traceback


async def main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "aiogram", "sqlalchemy"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    settings = Settings.load()
    engine = make_engine()
    db = Database(engine)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_running_loop().add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(789123456)")):
            raise RuntimeError("Another poller is already running")
        bot = create_bot()
        router = create_router(settings)
        try:
            stage = 'get_me'
            me = await bot.get_me()
            stage = 'get_webhook_info'
            info = await bot.get_webhook_info()
            if info.url:
                raise RuntimeError("Webhook configured; remove explicitly before long polling")
            stage = 'set_my_commands'
            await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in [
                ("help", "Команды и примеры"), ("setup", "Настройка группы"),
                ("ask", "Вопрос помощнику"),
                ("reminders", "Ваши напоминания"), ("privacy", "Правила данных"), ("status", "Состояние")]])
            stage = 'service_init'
            service = Service(db, bot, router, Vault(secret("master_key")), settings, me)
            last_sent = {}
            tasks = [
                asyncio.create_task(loop("message_cleanup", lambda: cleanup_messages(db, bot), 1)),
                asyncio.create_task(loop("scheduler", lambda: schedule_tick(db), 2)),
                asyncio.create_task(loop("sender", lambda: send_tick(db, bot, last_sent), .3)),
                asyncio.create_task(loop("jobs", lambda: run_job(db, bot, router, service.vault, settings), 1)),
                asyncio.create_task(loop("cleanup", lambda: cleanup(db, settings), 60)),
            ]
            offset = None
            logging.getLogger("supermax").warning("bot_ready")
            stage = 'polling'
            try:
                while not stop.is_set():
                    try:
                        updates = await bot(GetUpdates(offset=offset, timeout=15, limit=20,
                            allowed_updates=["message", "edited_message", "callback_query", "my_chat_member"]),
                            request_timeout=25)
                        for event in updates:
                            async with db.transaction() as session:
                                if await session.get(Processed, event.update_id):
                                    offset = event.update_id + 1
                                    continue
                                # Savepoint ensures user validation cannot leave half an action committed.
                                try:
                                    async with session.begin_nested():
                                        await service.handle(session, event)
                                except ValueError:
                                    message = event.message
                                    if message:
                                        service.update_id = event.update_id
                                        await service.enqueue(session, message,
                                            "Некорректные параметры. Проверьте формат команды в /help. "
                                            "Для даты используйте ГГГГ-ММ-ДД ЧЧ:ММ; зона — Europe/Moscow.")
                                session.add(Processed(update_id=event.update_id))
                            offset = event.update_id + 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logging.getLogger("supermax").error("poll_failed type=%s", type(exc).__name__)
                        await asyncio.sleep(5)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            logging.getLogger('supermax').error('startup_or_runtime_failed stage=%s', stage)
            raise
        finally:
            await router.client.aclose()
            await bot.session.close()
    await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        if os.getenv('STARTUP_DIAGNOSTICS', 'false').lower() == 'true':
            print(diagnostic_traceback(exc))
        # Never print exception detail containing credentials from Telegram/SQL/HTTP URLs.
        print("STARTUP_FAILED:", type(exc).__name__, "Проверьте Docker, миграции, секреты и webhook.")
        raise SystemExit(1) from None
