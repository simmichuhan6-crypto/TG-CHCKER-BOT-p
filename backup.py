"""Owner-only Telegram import, export, and scheduled SQLite backups."""

import asyncio
import json
import logging
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from tempfile import NamedTemporaryFile, TemporaryDirectory

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from backup_storage import BACKUP_DIR, restore_snapshot, write_snapshot
from database import is_owner_user
from sub import ADMIN_ID

INTERVAL = 6 * 60 * 60
RETRY_DELAY = 5 * 60
RETENTION = 7 * 24 * 60 * 60
IMPORT_LIMIT = 20_000_000
EXPORT_LIMIT = 50_000_000
STATS_FILES = ("mshh.txt", "mst.txt", "mchk.txt", "mrz.txt", "msk.txt", "mpp.txt", "sites.txt")
STATE_FILE = BACKUP_DIR / "schedule.json"

logger = logging.getLogger(__name__)
router = Router(name="sqlite_backups")
backup_lock = asyncio.Lock()


class ImportState(StatesGroup):
    waiting_for_file = State()
    confirming = State()


def _is_owner_chat(user, message):
    return bool(user and message and is_owner_user(user.id) and message.chat.type == ChatType.PRIVATE)


def _menu():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📤 Export SQLite", callback_data="sqlite:export", style="success"),
        InlineKeyboardButton(text="📥 Import SQLite", callback_data="sqlite:import", style="primary"),
    ]])


def _load_schedule() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        logger.exception("Could not read the SQLite backup schedule")
        return {}


def _save_schedule(state: dict):
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile(mode="w", dir=BACKUP_DIR, delete=False) as file:
        temp_path = Path(file.name)
        try:
            json.dump(state, file)
            file.flush()
            temp_path.replace(STATE_FILE)
        finally:
            temp_path.unlink(missing_ok=True)


def _prune_backups():
    cutoff = time.time() - RETENTION
    for entry in (*BACKUP_DIR.glob("wiz_*.sqlite3"), *BACKUP_DIR.glob("stats_txt_*.zip")):
        if entry.stat().st_mtime < cutoff:
            entry.unlink(missing_ok=True)


async def _send_backup(bot, chat_id: int, path: Path, caption: str):
    size = path.stat().st_size
    if size > EXPORT_LIMIT:
        raise ValueError(f"Backup exceeds Telegram's send limit. Local file: {path.name}")
    if size > IMPORT_LIMIT:
        caption += "\nUse the server to restore this file (over Telegram's import limit)."
    return await bot.send_document(chat_id, FSInputFile(path), caption=caption)


async def _scheduled_backup(bot):
    async with backup_lock:
        state = await asyncio.to_thread(_load_schedule)
        path = BACKUP_DIR / state["pending_file"] if state.get("pending_file") else None
        if not path or not path.is_file() or time.time() - path.stat().st_mtime >= INTERVAL:
            path = await asyncio.to_thread(write_snapshot, "scheduled")
            state["pending_file"] = path.name
            state.pop("pending_message", None)
            await asyncio.to_thread(_save_schedule, state)
            await asyncio.to_thread(_prune_backups)
        if not state.get("pending_message"):
            message = await _send_backup(bot, ADMIN_ID, path, "🗄 Scheduled SQLite backup")
            state["pending_message"] = message.message_id
            await asyncio.to_thread(_save_schedule, state)

        message_id = state["pending_message"]
        try:
            await bot.pin_chat_message(ADMIN_ID, message_id, disable_notification=True)
        except TelegramBadRequest as exc:
            if "message to pin not found" in str(exc).lower():
                state.pop("pending_message")
                await asyncio.to_thread(_save_schedule, state)
            raise
        await asyncio.to_thread(
            _save_schedule, {"last_pinned_at": time.time(), "last_pinned_message": message_id}
        )
        previous = state.get("last_pinned_message")
        if previous and previous != message_id:
            try:
                await bot.unpin_chat_message(ADMIN_ID, message_id=previous)
            except Exception:
                logger.warning("Could not unpin the previous SQLite backup", exc_info=True)
        await asyncio.to_thread(_prune_backups)


async def sqlite_backup_scheduler(bot):
    """Catch up when overdue, and retain delivery state across restarts."""
    while True:
        state = await asyncio.to_thread(_load_schedule)
        wait = max(0.0, state.get("last_pinned_at", 0) + INTERVAL - time.time())
        await asyncio.sleep(wait)
        try:
            await _scheduled_backup(bot)
        except Exception:
            logger.exception("Scheduled SQLite backup could not be sent and pinned")
            await asyncio.sleep(RETRY_DELAY)


def _zip_stats(date: str):
    files = [Path(name) for name in STATS_FILES if Path(name).is_file()]
    if not files:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = BACKUP_DIR / f"stats_txt_{date}.zip"
    with NamedTemporaryFile(dir=BACKUP_DIR, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for entry in files:
                archive.write(entry, arcname=entry.name)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


async def daily_stats_scheduler(bot):
    """Retain the existing text-log archive separately from SQLite."""
    while True:
        now = datetime.now(timezone.utc)
        date = now.date().isoformat()
        if not (BACKUP_DIR / f"stats_txt_{date}.zip").is_file():
            try:
                path = await asyncio.to_thread(_zip_stats, date)
                if path:
                    await bot.send_document(ADMIN_ID, FSInputFile(path), caption="📄 Stats files backup")
            except Exception:
                logger.exception("Daily text-log backup failed")
        await asyncio.sleep(86400 - time.time() % 86400)


@router.message(Command("backup"))
async def backup_menu(message: Message):
    if _is_owner_chat(message.from_user, message):
        await message.answer("🗄 SQLite backup", reply_markup=_menu())


@router.callback_query(F.data.in_({"sqlite:export", "sqlite:import", "sqlite:cancel"}))
async def backup_action(callback: CallbackQuery, state: FSMContext):
    message = callback.message
    if not _is_owner_chat(callback.from_user, message):
        await callback.answer("Owner only, in private chat.", show_alert=True)
        return
    await callback.answer()
    if callback.data == "sqlite:import":
        await state.set_state(ImportState.waiting_for_file)
        await message.answer("Send a Wiz .sqlite3 backup as a Telegram document (up to 20 MB).")
        return
    if callback.data == "sqlite:cancel":
        if await state.get_state() == ImportState.confirming:
            await state.clear()
        await message.answer("Import cancelled.", reply_markup=_menu())
        return
    try:
        async with backup_lock:
            path = await asyncio.to_thread(write_snapshot, "export")
            await _send_backup(callback.bot, message.chat.id, path, "📤 SQLite export")
            await asyncio.to_thread(_prune_backups)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception:
        logger.exception("Manual SQLite export failed")
        await message.answer("Export failed. Check the bot logs.")


@router.message(ImportState.waiting_for_file, F.document)
async def receive_backup(message: Message, state: FSMContext):
    if not _is_owner_chat(message.from_user, message):
        return
    if message.document.file_size and message.document.file_size > IMPORT_LIMIT:
        await message.answer("This file exceeds Telegram's 20 MB import limit.")
        return
    token = token_hex(8)
    await state.set_data(dict(file_id=message.document.file_id, token=token, expires_at=time.time() + 600))
    await state.set_state(ImportState.confirming)
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Restore", callback_data=f"sqlite:restore:{token}"),
        InlineKeyboardButton(text="Cancel", callback_data="sqlite:cancel"),
    ]])
    await message.answer(
        "Restore replaces the current database. A copy of the current database will be saved first.",
        reply_markup=markup,
    )


@router.callback_query(F.data.startswith("sqlite:restore:"))
async def confirm_restore(callback: CallbackQuery, state: FSMContext):
    message = callback.message
    if not _is_owner_chat(callback.from_user, message):
        await callback.answer("Owner only, in private chat.", show_alert=True)
        return
    pending = await state.get_data()
    if (
        await state.get_state() != ImportState.confirming
        or pending.get("token") != callback.data.rsplit(":", 1)[1]
        or time.time() >= pending.get("expires_at", 0)
    ):
        await callback.answer("Open /backup to start a new import.", show_alert=True)
        return
    await state.clear()
    await callback.answer("Restoring SQLite…")
    try:
        async with backup_lock:
            with TemporaryDirectory() as temporary:
                path = Path(temporary) / "uploaded.sqlite3"
                await callback.bot.download(pending["file_id"], destination=path)
                if path.stat().st_size > IMPORT_LIMIT:
                    raise ValueError("This file exceeds Telegram's 20 MB import limit")
                previous = await asyncio.to_thread(restore_snapshot, path)
    except ValueError as exc:
        await message.answer(str(exc), reply_markup=_menu())
        return
    except Exception:
        logger.exception("SQLite restore failed")
        await message.answer("Restore failed. Check the bot logs.", reply_markup=_menu())
        return

    await message.answer(f"SQLite restored. Rollback file: {previous.name}", reply_markup=_menu())
    try:
        import gifs
        import privacy
        from proxy import global_proxy_manager

        await asyncio.to_thread(privacy.init_privacy)
        await asyncio.to_thread(gifs.init_gifs)
        await global_proxy_manager.reload()
    except Exception:
        logger.exception("Could not refresh the bot's settings after SQLite restore")
