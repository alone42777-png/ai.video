
import os
import sys
import asyncio
import logging
import sqlite3
import tempfile
from pathlib import Path
from datetime import datetime, timezone

import requests
from runwayml import RunwayML, TaskFailedError

from telegram import Update, InputFile
from telegram.error import TelegramError, BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# =====================================================
# CONFIG
# =====================================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
RUNWAY_API_KEY = os.getenv("RUNWAYML_API_SECRET", "").strip()

MODEL = "seedance2_5"
VIDEO_DURATION = 5
VIDEO_RATIO = "1280:720"

DAILY_LIMIT = 2
MAX_PROMPT_LENGTH = 900
MAX_VIDEO_SIZE = 49 * 1024 * 1024

DATABASE_FILE = "bot_users.db"

VIDEO_SEMAPHORE = asyncio.Semaphore(2)

# =====================================================
# LOGGING
# =====================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

logger = logging.getLogger("ai_video_bot")

# =====================================================
# REQUIRED SECRETS
# =====================================================

if not BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN secret")

if not RUNWAY_API_KEY:
    raise RuntimeError("Missing RUNWAYML_API_SECRET secret")

# =====================================================
# RUNWAY CLIENT
# =====================================================

runway_client = RunwayML(api_key=RUNWAY_API_KEY)

# =====================================================
# DATABASE
# =====================================================

def initialize_database():
    with sqlite3.connect(DATABASE_FILE) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS usage (
                user_id INTEGER NOT NULL,
                usage_date TEXT NOT NULL,
                count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, usage_date)
            )
        """)
        db.commit()


def check_and_use_limit(user_id: int) -> bool:
    today = datetime.now(timezone.utc).date().isoformat()

    with sqlite3.connect(DATABASE_FILE) as db:
        db.execute("""
            INSERT OR IGNORE INTO usage
            (user_id, usage_date, count)
            VALUES (?, ?, 0)
        """, (user_id, today))

        row = db.execute("""
            SELECT count FROM usage
            WHERE user_id = ? AND usage_date = ?
        """, (user_id, today)).fetchone()

        if row is None or row[0] >= DAILY_LIMIT:
            return False

        db.execute("""
            UPDATE usage
            SET count = count + 1
            WHERE user_id = ? AND usage_date = ?
        """, (user_id, today))

        db.commit()

    return True

# =====================================================
# SAFE STATUS UPDATE
# =====================================================

async def safe_edit(message, text: str):
    try:
        await message.edit_text(text)
    except TelegramError:
        logger.exception("Could not edit status message")

# =====================================================
# TELEGRAM COMMANDS
# =====================================================

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    await message.reply_text(
        "🎬 بەخێربێیت بۆ AI Video Bot!\n\n"
        "پرۆمپتی ڤیدیۆکەت بە کوردی بنووسە.\n\n"
        "نموونە:\n"
        "سەیارەیەکی سپۆرتی لە شەقامێکی باراناوی "
        "هەولێر بە شەو دەڕوات.\n\n"
        "⏳ تکایە چاوەڕێ بکە تا ڤیدیۆکە دروست دەبێت.\n"
        f"📌 سنوور: {DAILY_LIMIT} ڤیدیۆ لە ڕۆژێکدا."
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if message:
        await message.reply_text(
            "پرۆمپتی ڤیدیۆکەت بە کوردی بنووسە و بنێرە."
        )

# =====================================================
# RUNWAY GENERATION
# =====================================================

def generate_video(prompt: str) -> str:
    logger.info("RUNWAY: starting task")

    task = runway_client.text_to_video.create(
        model=MODEL,
        prompt_text=prompt,
        ratio=VIDEO_RATIO,
        duration=VIDEO_DURATION,
    ).wait_for_task_output()

    if not task.output:
        raise RuntimeError("Runway returned empty output")

    video_url = task.output[0]

    logger.info("RUNWAY: task completed")
    return video_url

# =====================================================
# DOWNLOAD
# =====================================================

def download_video(video_url: str, destination: str):
    logger.info("DOWNLOAD: starting")

    total_size = 0

    with requests.get(
        video_url,
        stream=True,
        timeout=(30, 300),
    ) as response:

        response.raise_for_status()

        with open(destination, "wb") as file:
            for chunk in response.iter_content(
                chunk_size=1024 * 1024
            ):
                if not chunk:
                    continue

                total_size += len(chunk)

                if total_size > MAX_VIDEO_SIZE:
                    raise RuntimeError(
                        "Video is over Telegram upload size limit"
                    )

                file.write(chunk)

    logger.info("DOWNLOAD: completed (%s bytes)", total_size)

# =====================================================
# ERROR DETAILS
# =====================================================

def get_error_details(error: Exception) -> str:
    details = [
        f"Type: {type(error).__name__}",
        f"Message: {str(error)}",
    ]

    status_code = getattr(error, "status_code", None)
    if status_code is not None:
        details.append(f"HTTP status: {status_code}")

    body = getattr(error, "body", None)
    if body is not None:
        details.append(f"API body: {body}")

    task_details = getattr(error, "task_details", None)
    if task_details is not None:
        details.append(f"Task details: {task_details}")

    return "\n".join(details)

# =====================================================
# HANDLE PROMPT
# =====================================================

async def handle_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    user = update.effective_user

    if not message or not user or not message.text:
        return

    prompt = message.text.strip()
    user_id = user.id

    logger.info("PROMPT: received from user_id=%s", user_id)

    if len(prompt) < 5:
        await message.reply_text(
            "تکایە پرۆمپتێکی ڕوونتر بنووسە."
        )
        return

    if len(prompt) > MAX_PROMPT_LENGTH:
        await message.reply_text(
            "پرۆمپتەکە زۆر درێژە؛ کورتتری بکە."
        )
        return

    if not check_and_use_limit(user_id):
        await message.reply_text(
            "⛔ سنووری ڤیدیۆی ئەمڕۆت تەواو بوو."
        )
        return

    status = await message.reply_text(
        "🎬 پرۆمپتەکەت وەرگیرا.\n"
        "Runway ڤیدیۆکە دروست دەکات..."
    )

    async with VIDEO_SEMAPHORE:
        # Stage 1: Runway
        try:
            logger.info("STAGE 1: Runway request")

            video_url = await asyncio.to_thread(
                generate_video,
                prompt,
            )

        except TaskFailedError as error:
            logger.exception("RUNWAY TASK FAILED")

            await safe_edit(
                status,
                "❌ Runway task شکستی هێنا.\n\n"
                + get_error_details(error)[:1800],
            )
            return

        except Exception as error:
            logger.exception("RUNWAY API ERROR")

            await safe_edit(
                status,
                "❌ هەڵە لە Runway API.\n\n"
                + get_error_details(error)[:1800],
            )
            return

        # Stage 2: Download
        await safe_edit(
            status,
            "✅ ڤیدیۆ دروست بوو.\n"
            "ئێستا دایدەگرم...",
        )

        try:
            with tempfile.TemporaryDirectory() as folder:
                video_path = str(
                    Path(folder) / "ai_video.mp4"
                )

                await asyncio.to_thread(
                    download_video,
                    video_url,
                    video_path,
                )

                # Stage 3: Telegram upload
                await safe_edit(
                    status,
                    "📤 ڤیدیۆکە بۆ Telegram دەنێردرێت...",
                )

                try:
                    with open(video_path, "rb") as file:
                        video_input = InputFile(
                            file,
                            filename="ai_video.mp4",
                        )

                        await message.reply_video(
                            video=video_input,
                            caption="🎥 ڤیدیۆی AI ـی تۆ",
                            supports_streaming=True,
                            read_timeout=300,
                            write_timeout=300,
                        )

                except BadRequest as error:
                    logger.exception("TELEGRAM BAD REQUEST")

                    await safe_edit(
                        status,
                        "❌ Telegram ڤیدیۆکەی قبوڵ نەکرد.\n\n"
                        + get_error_details(error)[:1800],
                    )
                    return

                except TelegramError as error:
                    logger.exception("TELEGRAM UPLOAD ERROR")

                    await safe_edit(
                        status,
                        "❌ هەڵە لە ناردنی ڤیدیۆ بۆ Telegram.\n\n"
                        + get_error_details(error)[:1800],
                    )
                    return

            await safe_edit(
                status,
                "✅ ڤیدیۆکە بە سەرکەوتوویی نێردرا!",
            )

            logger.info("SUCCESS: delivered to user_id=%s", user_id)

        except Exception as error:
            logger.exception("DOWNLOAD OR FILE ERROR")

            await safe_edit(
                status,
                "❌ هەڵە لە داگرتنی ڤیدیۆ.\n\n"
                + get_error_details(error)[:1800],
            )

# =====================================================
# TELEGRAM ERROR HANDLER
# =====================================================

async def telegram_error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    logger.error(
        "TELEGRAM UPDATE ERROR",
        exc_info=context.error,
    )

# =====================================================
# MAIN
# =====================================================

def main():
    initialize_database()

    logger.info("Starting Telegram AI Video Bot")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_prompt,
        )
    )

    app.add_error_handler(telegram_error_handler)

    logger.info("Bot is running with polling")

    app.run_polling(
        bootstrap_retries=-1,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
