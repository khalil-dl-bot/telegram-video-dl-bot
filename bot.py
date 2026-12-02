#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
بوت تليجرام لتحميل الفيديوهات من كل المنصات (تيك توك، يوتيوب، انستجرام،
فيسبوك، إكس، سناب شات، بنترست، ساوندكلاود، لايكي، كواي...).

- عام: أي حد يقدر يستخدمه.
- حماية خفيفة عشان الاستضافة المجانية: تحميل واحد شغال لكل مستخدم،
  فترة انتظار قصيرة بين التحميلات، وحد أقصى للتحميلات المتزامنة.
- استخدام: ابعت رابط الفيديو وهيجيلك، ومعاه زرار تحويل لصوت MP3.
- تيك توك بينزل بدون علامة مائية لما تكون متاحة.
"""

import asyncio
import logging
import os
import re
import shutil
import tempfile
import threading
import time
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
logging.getLogger("httpx").setLevel(logging.WARNING)  # منع ظهور التوكن في السجلات
log = logging.getLogger("videobot")

BOT_TOKEN = os.environ["BOT_TOKEN"]  # من BotFather - متتحطش في الكود أبدًا
MAX_MB = int(os.environ.get("MAX_MB", "48"))  # حد تليجرام للبوتات 50MB - بنسيب هامش
COOLDOWN_SEC = int(os.environ.get("COOLDOWN_SEC", "30"))  # انتظار بين تحميلات المستخدم الواحد
MAX_PARALLEL = int(os.environ.get("MAX_PARALLEL", "3"))  # أقصى تحميلات متزامنة على السيرفر
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "300"))  # مهلة التحميل الواحد بالثواني

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")  # اختياري: كوكيز يوتيوب/انستجرام

URL_RE = re.compile(r"https?://[^\s]+")

user_busy: set[int] = set()          # مستخدم عنده تحميل شغال حاليًا
user_last_done: dict[int, float] = {}  # آخر مرة خلّص فيها تحميل
global_slots = asyncio.Semaphore(MAX_PARALLEL)

# تليجرام بيسمح بـ64 بايت بس في callback_data — بنخزن الرابط برقم قصير
callback_urls: dict[str, str] = {}
callback_counter = 0


def store_callback_url(url: str) -> str:
    global callback_counter
    callback_counter += 1
    key = f"a{callback_counter}"
    callback_urls[key] = url
    if len(callback_urls) > 500:  # تنظيف بسيط
        for old in list(callback_urls)[:200]:
            callback_urls.pop(old, None)
    return key

WELCOME = (
    "أهلًا 👋 أنا بوت تحميل الفيديوهات.\n\n"
    "ابعتلي رابط أي فيديو من تيك توك أو انستجرام أو فيسبوك أو إكس، وهنزلهولك على طول.\n"
    "• تيك توك بينزل بدون علامة مائية لما تكون متاحة.\n"
    "• عايز الصوت بس؟ ابعت كلمة «صوت» قبل الرابط.\n"
    "• بعد ما الفيديو يوصل هتلاقي زرار «تحويل لصوت MP3».\n\n"
    "ملحوظة: يوتيوب مش متاح حاليًا بسبب حظر من جوجل على سيرفرات الاستضافة.\n"
    f"تحميل واحد في المرة لكل شخص، وحد الحجم {MAX_MB} ميجا تقريبًا (حدود تليجرام)."
)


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


def cleanup(path: str) -> None:
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


def check_rate_limit(user_id: int) -> str | None:
    """يرجع رسالة رفض لو المستخدم متجاوز الحدود، أو None لو ماشي."""
    if user_id in user_busy:
        return "⏳ عندك تحميل شغال دلوقتي، استنى ما يخلص وبعدين ابعت اللينك الجديد."
    last = user_last_done.get(user_id, 0)
    wait = int(COOLDOWN_SEC - (time.time() - last))
    if wait > 0:
        return f"⏳ استنى {wait} ثانية وبعدين ابعت اللينك تاني (حماية السيرفر المجاني)."
    return None


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    text = (update.message.text or "").strip()
    mode = "video"
    if text.startswith("صوت"):
        mode = "audio"
        text = text[3:].strip()
    m = URL_RE.search(text)
    if not m:
        await update.message.reply_text("ابعت رابط فيديو صحيح، ولو عايز الصوت بس اكتب «صوت» قبل الرابط.")
        return
    block = check_rate_limit(user_id)
    if block:
        await update.message.reply_text(block)
        return
    await run_download(update, m.group(0), mode, user_id)


async def run_download(update: Update, url: str, mode: str, user_id: int) -> None:
    status = await update.message.reply_text("⏳ جاري التحميل..." if mode == "video" else "⏳ جاري استخراج الصوت...")
    user_busy.add(user_id)
    await global_slots.acquire()
    path = None
    try:
        path, title = await asyncio.wait_for(asyncio.to_thread(download_media, url, mode), timeout=DOWNLOAD_TIMEOUT)
    except asyncio.TimeoutError:
        await status.edit_text("❌ التحميل خد وقت طويل أوي واتلغى. جرّب فيديو أقصر أو رابط تاني.")
        return
    except Exception as e:
        low = str(e).lower()
        log.warning("download failed: %s", low[:300])
        if "unsupported url" in low:
            text = "❌ الرابط ده مش مدعوم. ابعت رابط منشور فيديو من تيك توك أو انستجرام أو فيسبوك أو إكس."
        elif any(k in low for k in ("sign in", "log in", "login", "cookie", "not a bot", "confirm you")):
            text = "❌ المنصة دي بتطلب تسجيل دخول وبتمنع التحميل من السيرفر حاليًا (يوتيوب بيعمل كده كتير). جرّب رابط من منصة تانية."
        elif any(k in low for k in ("private", "deleted", "not available", "removed", "404")):
            text = "❌ الفيديو ده خاص أو محذوف أو مش متاح دلوقتي."
        elif "empty media" in low or "no video" in low:
            text = "❌ ملقيتش فيديو في الرابط ده. اتأكد إنه رابط منشور فيه فيديو."
        else:
            text = "❌ مقدرتش أنزل من الرابط ده. ممكن يكون الفيديو خاص أو محذوف، أو المنصة بتمنع التحميل من السيرفر حاليًا. جرّب رابط تاني."
        await status.edit_text(text)
        return
    finally:
        global_slots.release()
        user_busy.discard(user_id)
        user_last_done[user_id] = time.time()
    try:
        size_mb = os.path.getsize(path) / (1024 * 1024)
        if size_mb > MAX_MB:
            await status.edit_text(
                f"❌ الفيديو كبير أوي ({size_mb:.0f} ميجا) - الحد {MAX_MB} ميجا تقريبًا.\n"
                "ممكن تبعت «صوت + الرابط» وتحمله صوت بس."
            )
            return
        caption = title[:200]
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("🎵 تحويل لصوت MP3", callback_data=store_callback_url(url))
        ]]) if mode == "video" else None
        try:
            if mode == "audio":
                with open(path, "rb") as f:
                    await update.message.reply_audio(audio=f, title=caption, filename="audio.mp3")
            else:
                with open(path, "rb") as f:
                    await update.message.reply_video(video=f, caption=caption, supports_streaming=True, reply_markup=kb)
        except Exception:
            if mode == "audio":
                raise
            # لو الزرار مشكلة، ابعت الفيديو من غيره
            log.warning("video send with button failed, retrying without", exc_info=True)
            with open(path, "rb") as f:
                await update.message.reply_video(video=f, caption=caption, supports_streaming=True)
        await status.delete()
    except Exception as e:
        log.warning("send failed: %s", type(e).__name__)
        await status.edit_text(
            "❌ التحميل تم بس مقدرتش أبعت الملف على تليجرام."
            " ممكن يكون الملف كبير أو في مشكلة مؤقتة. جرّب تاني."
        )
    finally:
        if path:
            cleanup(path)


async def audio_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    user_id = q.from_user.id
    data = q.data or ""
    if not data.startswith("a"):
        return
    block = check_rate_limit(user_id)
    if block:
        await q.message.reply_text(block)
        return
    url = callback_urls.get(data)
    if not url:
        await q.message.reply_text("البوت اتشغّل من جديد ونسي الرابط ده — ابعت الرابط تاني مع كلمة «صوت» وهيجيلك MP3.")
        return
    await q.message.reply_text("⏳ جاري استخراج الصوت...")
    user_busy.add(user_id)
    await global_slots.acquire()
    path = None
    try:
        path, title = await asyncio.wait_for(asyncio.to_thread(download_media, url, "audio"), timeout=DOWNLOAD_TIMEOUT)
        with open(path, "rb") as f:
            await q.message.reply_audio(audio=f, title=title[:200], filename="audio.mp3")
    except asyncio.TimeoutError:
        await q.message.reply_text("❌ استخراج الصوت خد وقت طويل أوي واتلغى.")
    except Exception as e:
        log.warning("audio failed: %s", type(e).__name__)
        await q.message.reply_text("❌ مقدرتش أستخرج الصوت من الرابط ده.")
    finally:
        global_slots.release()
        user_busy.discard(user_id)
        user_last_done[user_id] = time.time()
        if path:
            cleanup(path)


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
