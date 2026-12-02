#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بوت تليجرام خاص لتحميل الفيديوهات من كل المنصات (تيك توك، يوتيوب، انستجرام،
فيسبوك، إكس، سناب شات، بنترست، ساوندكلاود، لايكي، كواي...).

- خاص: يشتغل مع مالك واحد بس (أول واحد يعمل /start، أو OWNER_ID من البيئة).
- استخدام: ابعت رابط الفيديو وهيجيلك الفيديو، ومعاه زرار تحويل لصوت MP3.
- تيك توك بينزل بدون علامة مائية لما تكون متاحة.
"""

import asyncio
import logging
import os
import re
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("videobot")

BOT_TOKEN = os.environ["BOT_TOKEN"]  # من BotFather - متتحطش في الكود أبدًا
MAX_MB = int(os.environ.get("MAX_MB", "48"))  # حد تليجرام للبوتات 50MB - بنسيب هامش

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_FILE = os.path.join(BASE_DIR, "owner.txt")
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")  # اختياري: كوكيز يوتيوب/انستجرام

URL_RE = re.compile(r"https?://[^\s]+")


def get_owner() -> int:
    env = os.environ.get("OWNER_ID", "").strip()
    if env.isdigit():
        return int(env)
    try:
        with open(OWNER_FILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def set_owner(uid: int) -> None:
    with open(OWNER_FILE, "w", encoding="utf-8") as f:
        f.write(str(uid))


def is_owner(update: Update) -> bool:
    owner = get_owner()
    return owner != 0 and update.effective_user is not None and update.effective_user.id == owner


def base_opts(workdir: str) -> dict:
    opts = {
        "outtmpl": os.path.join(workdir, "%(title).60B-%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "merge_output_format": "mp4",
        "restrictfilenames": True,
    }
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def find_file(workdir: str) -> str:
    files = [os.path.join(workdir, f) for f in os.listdir(workdir) if os.path.isfile(os.path.join(workdir, f))]
    if not files:
        raise RuntimeError("no file produced")
    return max(files, key=os.path.getsize)


def download_media(url: str, mode: str = "video") -> tuple[str, str]:
    """ينزل الفيديو أو الصوت. بيرجع (مسار الملف, العنوان)."""
    workdir = tempfile.mkdtemp(prefix="vbot_")
    opts = base_opts(workdir)
    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        limit = f"[filesize<{MAX_MB}M]"
        opts["format"] = (
            f"bv*{limit}+ba/b{limit}/"
            f"bv*[filesize_approx<{MAX_MB}M]+ba/b[filesize_approx<{MAX_MB}M]/"
            "b[height<=480]/b"
        )
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
        title = (info or {}).get("title") or "video"
    return find_file(workdir), title


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    owner = get_owner()
    if owner == 0:
        set_owner(uid)
        await update.message.reply_text(
            "✅ تم ربط البوت بحسابك - البوت ده خاص بيك إنت بس.\n\n"
            "ابعتلي أي رابط فيديو من تيك توك أو يوتيوب أو انستجرام أو فيسبوك أو إكس أو أي منصة، "
            "وهنزلهولك على طول. ولو عايز الصوت بس، ابعت: صوت + الرابط."
        )
        log.info("owner claimed: %s", uid)
    elif uid == owner:
        await update.message.reply_text(
            "أهلًا 👋 ابعت رابط الفيديو وهنزلهولك.\n"
            "• لو عايز الصوت بس: ابعت كلمة «صوت» قبل الرابط.\n"
            "• بعد ما الفيديو يوصل هتلاقي زرار «تحويل لصوت MP3»."
        )
    else:
        await update.message.reply_text("البوت ده خاص، مش متاح للاستخدام العام.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await update.message.reply_text("البوت ده خاص، مش متاح للاستخدام العام.")
        return
    text = (update.message.text or "").strip()
    mode = "video"
    if text.startswith("صوت"):
        mode = "audio"
        text = text[3:].strip()
    m = URL_RE.search(text)
    if not m:
        await update.message.reply_text("ابعت رابط فيديو صحيح، ولو عايز الصوت بس اكتب «صوت» قبل الرابط.")
        return
    await run_download(update, context, m.group(0), mode)


async def run_download(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, mode: str) -> None:
    status = await update.message.reply_text("⏳ جاري التحميل..." if mode == "video" else "⏳ جاري استخراج الصوت...")
    try:
        path, title = await asyncio.to_thread(download_media, url, mode)
    except Exception as e:
        log.warning("download failed: %s", e)
        await status.edit_text(
            "❌ مقدرتش أنزل من الرابط ده.\n"
            "ممكن يكون الفيديو خاص أو محذوف، أو المنصة بتمنع التحميل من السيرفر حاليًا. جرّب رابط تاني."
        )
        return
    try:
        size_mb = os.path.getsize(path) / (1024 * 1024)
        if size_mb > MAX_MB:
            await status.edit_text(
                f"❌ الفيديو كبير أوي ({size_mb:.0f} ميجا) - حد تليجرام للبوتات {MAX_MB} ميجا تقريبًا.\n"
                "ممكن تبعت «صوت + الرابط» وتحمله صوت بس."
            )
            return
        caption = title[:200]
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎵 تحويل لصوت MP3", callback_data=f"audio|{url[:180]}")
        ]]) if mode == "video" else None
        if mode == "audio":
            with open(path, "rb") as f:
                await update.message.reply_audio(audio=f, title=caption, filename="audio.mp3")
        else:
            with open(path, "rb") as f:
                await update.message.reply_video(video=f, caption=caption, supports_streaming=True, reply_markup=kb)
        await status.delete()
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def audio_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_owner(update):
        return
    data = q.data or ""
    if not data.startswith("audio|"):
        return
    url = data.split("|", 1)[1]
    await q.message.reply_text("⏳ جاري استخراج الصوت...")
    try:
        path, title = await asyncio.to_thread(download_media, url, "audio")
        with open(path, "rb") as f:
            await q.message.reply_audio(audio=f, title=title[:200], filename="audio.mp3")
    except Exception as e:
        log.warning("audio failed: %s", e)
        await q.message.reply_text("❌ مقدرتش أستخرج الصوت من الرابط ده.")
    finally:
        try:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        except Exception:
            pass


def start_health_server() -> None:
    """سيرفر HTTP صغير: Render محتاج بورت مفتوح، وUptimeRobot بيناديه عشان البوت يفضل صاحي."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("ok".encode())
        def log_message(self, *args):
            pass
    port = int(os.environ.get("PORT", "8080"))
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", port), Handler).serve_forever(), daemon=True).start()
    log.info("health server on port %s", port)


def main() -> None:
    start_health_server()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(audio_button))
    log.info("bot starting (polling)...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
