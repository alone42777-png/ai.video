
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
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==================================================
# CONFIGURATION
# ==================================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
RUNWAY_API_KEY = os.getenv("RUNWAYML_API_SECRET", "").strip()

MODEL = "seedance2_5"
VIDEO_DURATION = 5
VIDEO_RATIO = "1280:720"

DAILY_LIMIT = 2
MAX_PROMPT_LENGTH = 900
MAX_VIDEO_SIZE = 49 * 1024 * 1024

DATABASE_FILE = "bot_users.db"

# Maximum number of simultaneous video jobs
VIDEO_SEMAPHORE = asyncio.Semaphore(2)


# ==================================================
# LOGGING
# ==================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ],
)

logger = logging.getLogger("ai_video_bot")


# ==================================================
# CHECK SECRETS
# ==================================================

if not BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN")

if not RUNWAY_API_KEY:
    raise RuntimeError("Missing RUNWAYML_API_SECRET")


# ==================================================
# RUNWAY CLIENT
# ==================================================

runway_client = RunwayML(
    api_key=RUNWAY_API_KEY
)


# ==================================================
# DATABASE / DAILY LIMIT
# ==================================================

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
            SELECT count
            FROM usage
            WHERE user_id = ? AND usage_date = ?
        """, (user_id, today)).fetchone()

        if row is None:
            return False

        current_count = row[0]

        if current_count >= DAILY_LIMIT:
            return False

        db.execute("""
            UPDATE usage
            SET count = count + 1
            WHERE user_id = ? AND usage_date = ?
        """, (user_id, today))

        db.commit()

    return True


# ==================================================
# TELEGRAM COMMANDS
# ==================================================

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
        "⏳ دروستکردنی ڤیدیۆ چەند خولەک دەخایەنێت.\n"
        f"📌 سنوور: {DAILY_LIMIT} ڤیدیۆ لە ڕۆژێکدا."
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if message:
        await message.reply_text(
            "پرۆمپتێکی ڕوون بنووسە و بنێرە.\n"
            "Bot ڤیدیۆکە دروست دەکات و بۆت دەنێرێت."
        )


# ==================================================
# RUNWAY VIDEO GENERATION
# ==================================================

def generate_video(prompt: str) -> str:
    logger.info("Starting Runway video task")

    task = runway_client.text_to_video.create(
        model=MODEL,
        prompt_text=prompt,
        ratio=VIDEO_RATIO,
        duration=VIDEO_DURATION,
    ).wait_for_task_output()

    if not task.output:
        raise RuntimeError(
            "Runway task completed without video output"
        )

    video_url = task.output[0]

    logger.info("Runway task completed successfully")

    return video_url


# ==================================================
# DOWNLOAD VIDEO
# ==================================================

def download_video(
    video_url: str,
    destination: str,
):
    logger.info("Downloading generated video")

    total_size = 0

    with requests.get(
        video_url,
        stream=True,
        timeout=(30, 300),
    ) as response:

        response.raise_for_status()

        with open(destination, "wb") as video_file:
            for chunk in response.iter_content(
                chunk_size=1024 * 1024
            ):
                if not chunk:
                    continue

                total_size += len(chunk)

                if total_size > MAX_VIDEO_SIZE:
                    raise RuntimeError(
                        "Video exceeds Telegram upload size limit"
                    )

                video_file.write(chunk)

    logger.info(
        "Video downloaded: %s bytes",
        total_size,
    )


# ==================================================
# HANDLE USER PROMPTS
# ==================================================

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

    logger.info(
        "Prompt received from Telegram user_id=%s",
        user_id,
    )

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
            "⛔ سنووری ڤیدیۆی ئەمڕۆت تەواو بوو.\n"
            "سبەی دووبارە هەوڵ بدەوە."
        )
        return

    status = await message.reply_text(
        "🎬 پرۆمپتەکەت وەرگیرا.\n"
        "Runway ڤیدیۆکە دروست دەکات...\n"
        "تکایە چاوەڕێ بکە."
    )

    async with VIDEO_SEMAPHORE:
        try:
            logger.info("Calling Runway API")

            video_url = await asyncio.to_thread(
                generate_video,
                prompt,
            )

            await status.edit_text(
                "✅ ڤیدیۆکە دروست بوو.\n"
                "ئێستا دایدەگرم..."
            )

            with tempfile.TemporaryDirectory() as folder:
                video_path = str(
                    Path(folder) / "generated_video.mp4"
                )

                await asyncio.to_thread(
                    download_video,
                    video_url,
                    video_path,
                )

                await status.edit_text(
                    "📤 ڤیدیۆکە دەنێردرێت..."
                )

                with open(video_path, "rb") as video:
                    await message.reply_video(
                        video=video,
                        caption="🎥 ڤیدیۆی AI ـی تۆ",
                        supports_streaming=True,
                    )

            await status.delete()

            logger.info(
                "Video delivered to user_id=%s",
                user_id,
            )

        except TaskFailedError:
            logger.exception("Runway task failed")

            await status.edit_text(
                "❌ Runway نەیتوانی ڤیدیۆکە دروست بکات.\n"
                "مۆدێل، Credit یان پرۆمپتەکە بپشکنە."
            )

        except Exception as error:
            logger.exception(
                "Unexpected video generation error"
            )

            await status.edit_text(
                "⚠️ دروستکردنی ڤیدیۆ شکستی هێنا.\n\n"
                f"هۆکاری هەڵە: {type(error).__name__}\n"
                "تکایە Log ـی GitHub Actions بپشکنە."
            )


# ==================================================
# TELEGRAM ERROR HANDLER
# ==================================================

async def telegram_error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
):
    logger.error(
        "Telegram update error",
        exc_info=context.error,
    )


# ==================================================
# MAIN
# ==================================================

def main():
    initialize_database()

    logger.info("Initializing Telegram AI Video Bot")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        CommandHandler("help", help_command)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_prompt,
        )
    )

    app.add_error_handler(
        telegram_error_handler
    )

    logger.info("Bot is starting with polling")

    app.run_polling(
        bootstrap_retries=-1,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
