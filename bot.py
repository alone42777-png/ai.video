
import os
import asyncio
import tempfile
from pathlib import Path
from datetime import date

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

# Tokens are supplied through server environment variables.
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
RUNWAY_KEY = os.environ["RUNWAYML_API_SECRET"]

client = RunwayML(api_key=RUNWAY_KEY)

# Limit simultaneous video jobs.
video_slots = asyncio.Semaphore(2)

# Basic per-user daily limit (resets when the bot restarts).
DAILY_LIMIT = 2
user_usage = {}


def allowed_today(user_id: int) -> bool:
    today = date.today().isoformat()
    record = user_usage.get(user_id)

    if not record or record["date"] != today:
        user_usage[user_id] = {
            "date": today,
            "count": 0,
        }

    if user_usage[user_id]["count"] >= DAILY_LIMIT:
        return False

    user_usage[user_id]["count"] += 1
    return True


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.message.reply_text(
        "سڵاو! 🎬\n\n"
        "پرۆمپتی ڤیدیۆکەت بە کوردی بنووسە.\n"
        "نموونە:\n"
        "سەیارەیەکی سپۆرتی لە شەقامێکی باراناوی دەڕوات.\n\n"
        "⏳ دروستکردنی ڤیدیۆ کەمێک کات دەخایەنێت."
    )


def create_runway_video(prompt: str) -> str:
    task = client.text_to_video.create(
        model="seedance2_5",
        prompt_text=prompt,
        ratio="1280:720",
        duration=5,
    ).wait_for_task_output()

    if not task.output:
        raise RuntimeError("Runway returned no video.")

    return task.output[0]


async def download_video(url: str, path: str):
    def download():
        with requests.get(
            url,
            stream=True,
            timeout=300,
        ) as response:
            response.raise_for_status()

            total = 0
            max_size = 49 * 1024 * 1024

            with open(path, "wb") as file:
                for chunk in response.iter_content(1024 * 1024):
                    if not chunk:
                        continue

                    total += len(chunk)

                    if total > max_size:
                        raise RuntimeError(
                            "Video is too large for Telegram upload."
                        )

                    file.write(chunk)

    await asyncio.to_thread(download)


async def handle_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.message
    user_id = update.effective_user.id
    prompt = message.text.strip()

    if len(prompt) < 5:
        await message.reply_text(
            "تکایە پرۆمپتێکی ڕوونتر بنووسە."
        )
        return

    if len(prompt) > 900:
        await message.reply_text(
            "پرۆمپتەکە زۆر درێژە؛ کورتتری بکە."
        )
        return

    if not allowed_today(user_id):
        await message.reply_text(
            "⛔ ئەمڕۆ سنووری دروستکردنی ڤیدیۆت تەواو بوو."
        )
        return

    status = await message.reply_text(
        "🎬 پرۆمپتەکەت وەرگیرا.\n"
        "ڤیدیۆکە دروست دەکرێت، تکایە چاوەڕێ بکە..."
    )

    async with video_slots:
        try:
            video_url = await asyncio.to_thread(
                create_runway_video,
                prompt,
            )

            await status.edit_text(
                "✅ ڤیدیۆکە دروست بوو.\n"
                "ئێستا دایدەگرم و دەنێرم..."
            )

            with tempfile.TemporaryDirectory() as folder:
                video_path = str(
                    Path(folder) / "video.mp4"
                )

                await download_video(
                    video_url,
                    video_path,
                )

                with open(video_path, "rb") as video:
                    await message.reply_video(
                        video=video,
                        caption="🎥 ڤیدیۆی AI ـی تۆ",
                    )

            await status.delete()

        except TaskFailedError as error:
            print("Runway task failed:", error)
            await status.edit_text(
                "❌ Runway نەیتوانی ڤیدیۆکە دروست بکات."
            )

        except Exception as error:
            print("Error:", repr(error))
            await status.edit_text(
                "⚠️ هەڵەیەک ڕوویدا.\n"
                "تکایە دواتر هەوڵ بدەوە."
            )


def main():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_prompt,
        )
    )

    print("Telegram AI Video Bot is running...")

    app.run_polling()


if __name__ == "__main__":
    main()
