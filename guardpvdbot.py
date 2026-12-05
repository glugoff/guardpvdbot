from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional

import aiosqlite
from aiogram import Bot, Dispatcher, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import GetUpdates
from aiogram.types import ChatJoinRequest
from aiogram.utils.keyboard import InlineKeyboardBuilder


@dataclass(frozen=True)
class Profile:
    name: str
    token_envvar: str
    db_path: str
    admin_id: int
    group_id: int
    check_message: str
    approved_message: str
    declined_message: str
    expired_message: str
    expiration_days: int = 3


@dataclass(frozen=True)
class Worker:
    name: str
    bot: Bot
    dispatcher: Dispatcher
    init_db: Callable[[], Awaitable[None]]
    expire: Callable[[], Awaitable[None]]


def load_profiles(path: Path) -> list[Profile]:
    profiles = [Profile(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    if not profiles:
        raise ValueError("At least one bot profile is required")
    if len({p.name for p in profiles}) != len(profiles):
        raise ValueError("Profile names must be distinct")
    dbs = [Path(p.db_path).resolve(strict=True) for p in profiles]
    if len(set(dbs)) != len(dbs):
        raise ValueError("Each bot needs a distinct existing database")
    tokens = [os.environ.get(p.token_envvar, "") for p in profiles]
    ids = [token.partition(":")[0] for token in tokens]
    if not all(item.isdigit() for item in ids) or len(set(ids)) != len(ids):
        raise ValueError("Each profile needs a distinct bot token in its environment variable")
    return profiles


def build_worker(profile: Profile, bot: Optional[Bot] = None) -> Worker:
    bot = bot if bot is not None else Bot(token=os.environ[profile.token_envvar])
    dp = Dispatcher(name=profile.name)
    logger = logging.getLogger(f"guardpvdbot.{profile.name}")
    DB_PATH = profile.db_path
    ADMIN_ID = profile.admin_id
    EXPIRATION_DAYS = profile.expiration_days
    CHECK_MESSAGE = profile.check_message
    APPROVED_MESSAGE = profile.approved_message
    DECLINED_MESSAGE = profile.declined_message
    EXPIRED_MESSAGE = profile.expired_message
    polling_ready = False

    @bot.session.middleware()
    async def log_initial_poll(make_request, bot, method):
        nonlocal polling_ready
        result = await make_request(bot, method)
        if not polling_ready and isinstance(method, GetUpdates):
            polling_ready = True
            logger.info("Polling verified for %s", profile.name)
        return result


    async def init_db():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS users_requests (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER,
                    username TEXT,
                    request_time INTEGER,
                    status TEXT,
                    notified INTEGER DEFAULT 0
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    text TEXT,
                    time INTEGER
                );
                """
            )
            await db.commit()


    async def add_request(user_id: int, chat_id: int, username: Optional[str]):
        ts = int(datetime.now(timezone.utc).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO users_requests (user_id, chat_id, username, request_time, status, notified)
                VALUES (?, ?, ?, ?, 'pending', 0)
                """,
                (user_id, chat_id, username, ts),
            )
            await db.commit()


    async def set_status(user_id: int, status: str):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users_requests SET status = ? WHERE user_id = ?",
                (status, user_id),
            )
            await db.commit()


    async def mark_notified(user_id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users_requests SET notified = 1 WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()


    async def get_request(user_id: int):
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT user_id, chat_id, username, request_time, status, notified FROM users_requests WHERE user_id = ?",
                (user_id,),
            )
            return await cur.fetchone()


    async def add_message_db(user_id: int, text: str):
        ts = int(datetime.now(timezone.utc).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO messages (user_id, text, time) VALUES (?, ?, ?)",
                (user_id, text, ts),
            )
            await db.commit()


    async def get_pending_older_than(days: int):
        cutoff = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT user_id, chat_id FROM users_requests WHERE status = 'pending' AND request_time <= ?",
                (cutoff,),
            )
            return await cur.fetchall()


    # ---------- UI helpers ----------
    def make_decision_kb(user_id: int):
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Принять", callback_data=f"accept:{user_id}")
        kb.button(text="❌ Отклонить", callback_data=f"reject:{user_id}")
        kb.adjust(2)
        return kb.as_markup()


    # ---------- Handlers ----------
    @dp.chat_join_request()
    async def handle_join_request(event: ChatJoinRequest):
        user = event.from_user
        uid = user.id
        uname = user.username or user.full_name
        chat = event.chat

        logger.info(f"Join request from {uname} ({uid}) to chat {chat.id}")

        await add_request(uid, chat.id, uname)

        try:
            await bot.send_message(uid, CHECK_MESSAGE)
            logger.info(f"Sent check message to {uid}")
        except Exception as e:
            logger.exception(f"Failed to send check message to {uid}: {e}")
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ Не удалось отправить проверочное сообщение пользователю {uid}: {e}",
            )


    @dp.message()
    async def handle_private_message(message: types.Message):
        if message.chat.type != "private":
            return

        uid = message.from_user.id
        req = await get_request(uid)
        if not req:
            logger.info(f"Message from {uid} ignored — no pending request.")
            return

        _, chat_id, username, request_time, status, notified = req
        if status != "pending":
            logger.info(f"Message from {uid} ignored — status {status}.")
            return

        text = message.text or "<non-text message>"
        await add_message_db(uid, text)

        user_label = (
            f"{message.from_user.full_name} (@{message.from_user.username})"
            if message.from_user.username
            else message.from_user.full_name
        )

        header = (
            f"Новое сообщение от кандидата\n"
            f"Пользователь: {user_label}\n"
            f"ID: {uid}\n\nТекст:"
        )

        try:
            await bot.send_message(ADMIN_ID, header, reply_markup=make_decision_kb(uid))
            await bot.forward_message(ADMIN_ID, message.chat.id, message.message_id)
        except Exception as e:
            logger.exception(f"Failed to forward message: {e}")
            await bot.send_message(ADMIN_ID, f"⚠️ Ошибка пересылки сообщения от {uid}: {e}")

        if not notified:
            await mark_notified(uid)


    # ---------- Callback handler ----------
    @dp.callback_query(lambda c: c.data.startswith("accept:") or c.data.startswith("reject:"))
    async def on_decision_callback(callback: types.CallbackQuery):
        actor = callback.from_user.id
        if actor != ADMIN_ID:
            await callback.answer("Только админ.", show_alert=True)
            return

        action, user_id_str = callback.data.split(":")
        user_id = int(user_id_str)

        req = await get_request(user_id)
        if not req:
            await callback.answer("Заявка не найдена.", show_alert=True)
            return

        _, chat_id, username, request_time, status, notified = req

        if status != "pending":
            await callback.answer(f"Уже обработано: {status}", show_alert=True)
            return

        if action == "accept":
            try:
                await bot.approve_chat_join_request(chat_id, user_id)
                await set_status(user_id, "approved")
                await bot.send_message(user_id, APPROVED_MESSAGE)
                await callback.message.edit_text(f"Заявка {user_id} — принято ✅")
                await callback.answer("Принято.")
            except Exception as e:
                logger.exception(e)
                await callback.answer("Ошибка.", show_alert=True)

        elif action == "reject":
            try:
                await bot.decline_chat_join_request(chat_id, user_id)
                await set_status(user_id, "declined")
                await bot.send_message(user_id, DECLINED_MESSAGE)
                await callback.message.edit_text(f"Заявка {user_id} — отклонено ❌")
                await callback.answer("Отклонено.")
            except Exception as e:
                logger.exception(e)
                await callback.answer("Ошибка.", show_alert=True)


    # ---------- Автоотклонение ----------
    async def auto_decline_task():
        while True:
            try:
                rows = await get_pending_older_than(EXPIRATION_DAYS)
                if rows:
                    logger.info(f"Auto-decline: {len(rows)} заявок.")

                for user_id, chat_id in rows:
                    try:
                        await bot.decline_chat_join_request(chat_id, user_id)
                        await set_status(user_id, "expired")
                        try:
                            await bot.send_message(user_id, EXPIRED_MESSAGE)
                        except:
                            pass
                        logger.info(f"Auto-declined {user_id}")
                    except Exception as e:
                        logger.exception(f"Failed auto-decline for {user_id}: {e}")

            except Exception as e:
                logger.exception(f"Auto-decline loop error: {e}")

            await asyncio.sleep(3600)  # раз в час
    return Worker(profile.name, bot, dp, init_db, auto_decline_task)


async def verify(profiles: list[Profile]) -> None:
    for profile in profiles:
        uri = Path(profile.db_path).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as db:
            if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError(f"{profile.name}: database check failed")
            db.execute("SELECT user_id, chat_id, status FROM users_requests LIMIT 0")
            db.execute("SELECT user_id, text FROM messages LIMIT 0")
            recent = db.execute(
                "SELECT chat_id FROM users_requests WHERE chat_id IS NOT NULL "
                "GROUP BY chat_id ORDER BY max(request_time) DESC LIMIT 8"
            ).fetchall()
        # The legacy handler decides requests using the actual event/DB chat ID,
        # not the old default group configured for the installation.
        candidates = dict.fromkeys([profile.group_id, *(row[0] for row in recent)])
        checked = 0
        async with Bot(token=os.environ[profile.token_envvar]).context() as bot:
            me = await asyncio.wait_for(bot.get_me(), timeout=10)
            for chat_id in candidates:
                try:
                    member = await asyncio.wait_for(bot.get_chat_member(chat_id, me.id), timeout=8)
                except (TelegramBadRequest, TelegramForbiddenError):
                    continue
                if member.status == "creator" or (
                    member.status == "administrator" and member.can_invite_users
                ):
                    checked += 1
        if not checked:
            raise RuntimeError(f"{profile.name}: no existing group with join-request permission")
        print(f"Verified {profile.name}: database, identity, {checked} group(s) with join-request permission", flush=True)


async def serve(profiles: list[Profile]) -> None:
    workers = [build_worker(p) for p in profiles]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    pollers = {}
    timers = []
    stop_task = asyncio.create_task(stop.wait())

    async def expire_after_start(worker: Worker) -> None:
        # Do not immediately repeat a just-run maintenance cycle during a rollout.
        await asyncio.sleep(60)
        await worker.expire()

    try:
        for worker in workers:
            await worker.init_db()
        for worker in workers:
            pollers[worker.name] = asyncio.create_task(worker.dispatcher.start_polling(
                worker.bot, handle_signals=False, close_bot_session=False, polling_timeout=10,
            ))
            timers.append(asyncio.create_task(expire_after_start(worker)))
        done, _ = await asyncio.wait(
            [stop_task, *pollers.values(), *timers], return_when=asyncio.FIRST_COMPLETED
        )
        if stop_task not in done:
            completed = next(iter(done))
            completed.result()
            raise RuntimeError("A bot worker exited unexpectedly")
    finally:
        stop_task.cancel()
        for t in timers:
            t.cancel()

        async def stop_poller(worker: Worker) -> None:
            t = pollers.get(worker.name)
            if t is None or t.done():
                return
            try:
                await asyncio.wait_for(worker.dispatcher.stop_polling(), timeout=5)
            except (RuntimeError, TimeoutError):
                t.cancel()

        await asyncio.gather(*(stop_poller(w) for w in workers))
        await asyncio.gather(stop_task, *timers, *pollers.values(), return_exceptions=True)
        await asyncio.gather(*(w.bot.session.close() for w in workers), return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    profiles = load_profiles(args.config)
    asyncio.run(verify(profiles) if args.check else serve(profiles))


if __name__ == "__main__":
    main()

