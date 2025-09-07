# telegram_note_bot.py
import os
import tempfile
import threading
import logging
import re
from flask import Flask
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, ContextTypes, filters

# انتخاب موتور رونویسی:
USE_OPENAI = os.environ.get("USE_OPENAI", "true").lower() in ("1", "true", "yes")

# اگر USE_OPENAI=true -> نیاز به OPENAI_API_KEY در متغیرهای محیطی داری
# اگر USE_OPENAI=false -> از faster_whisper (لوکال) استفاده می‌شود (باید در requirements نصب باشد)

# ---------- تنظیم لاگ ----------
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(name)

# ---------- آماده‌سازی موتور رونویسی ----------
if USE_OPENAI:
    # OpenAI client جدید (نسخه openai>=1.0)
    from openai import OpenAI
    client_openai = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
else:
    # faster-whisper (لوکال)
    from faster_whisper import WhisperModel
    # مدل را سبک انتخاب کن؛ "small" یا "base" اگر منابع محدود است.
    MODEL_SIZE = os.environ.get("WHISPER_MODEL", "small")
    logger.info(f"Loading local whisper model '{MODEL_SIZE}' (this may take time)...")
    model = WhisperModel(MODEL_SIZE, device="cpu")  # اگر سرور GPU داشته باشی device="cuda"

def transcribe_with_openai(file_path: str) -> str:
    # از OpenAI Audio Transcriptions (نسخه‌ی جدید client) استفاده می‌کنیم
    with open(file_path, "rb") as f:
        resp = client_openai.audio.transcriptions.create(model="whisper-1", file=f, language="fa")
    return resp.text

def transcribe_local(file_path: str) -> str:
    segments, info = model.transcribe(file_path, language="fa")
    return " ".join([seg.text for seg in segments])

def smart_transcribe(file_path: str) -> str:
    if USE_OPENAI:
        return transcribe_with_openai(file_path)
    else:
        return transcribe_local(file_path)

# ---------- تابع ساده برای ساخت "جزوه" محلی (اگر OpenAI قالب‌بندی نداشته باشه) ----------
def simple_format_notes(text: str) -> str:
    # تقسیم جملات ساده و نکته‌برداری
    sents = re.split(r'(?<=[.؟!\n])\s+', text.strip())
    sents = [s.strip() for s in sents if s.strip()]
    bullets = "\n- ".join(sents[:12]) or text[:200]
    summary = " ".join(sents[:3]) if sents else text[:120]
    out = f"عنوان: (درس)\n\nنکات کلیدی:\n- {bullets}\n\nخلاصه:\n{summary}"
    return out

# اگر کلید OpenAI داشته باشیم، از ChatCompletion برای قالب‌دهی استفاده می‌کنیم
def format_with_openai(text: str) -> str:
    # چک کن کلید هست
    try:
        system_prompt = ("شما یک دستیار ساخت جزوه هستید. ورودی متن رونویسی است. خروجی باید فارسی "
                         "و شامل: عنوان، نکات کلیدی با بولت، توضیح کوتاه هر نکته و یک خلاصه 3-4 خطی باشد.")
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"رونویسی درس:\n\n{text}"}
        ]
        resp = client_openai.chat.completions.create(model="gpt-3.5-turbo", messages=messages, max_tokens=800, temperature=0.1)
        return resp.choices[0].message.content
    except Exception as e:
        logger.exception("OpenAI formatting failed, falling back to simple formatter.")
        return simple_format_notes(text)

# ---------- هَندلِر تلگرام ----------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")  # اینو در Render به عنوان env variable ست کن

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("سلام! ویس بفرست تا جزوه‌ش کنم. (توجه: ممکنه چند لحظه طول بکشه)")

async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    await msg.reply_text("✅ ویس دریافت شد — در حال تبدیل به متن ...")
    fobj = None
    # پشتیبانی از voice و audio
    if msg.voice:
        fobj = await msg.voice.get_file()
    elif msg.audio:
        fobj = await msg.audio.get_file()
    else:
        await msg.reply_text("فایل صوتی پشتیبانی نمی‌شود.")
        return

tmp = tempfile.NamedTemporaryFile(suffix=".ogg", delete=False)
    tmp_path = tmp.name
    tmp.close()
    await fobj.download_to_drive(tmp_path)
    logger.info(f"Saved voice to {tmp_path}")

    try:
        text = smart_transcribe(tmp_path)
        if not text.strip():
            await msg.reply_text("رونویسی خالی برگشت؛ کیفیت صوت را چک کنید.")
            return

        # اگر OPENAI_KEY موجود و USE_OPENAI True، از مدل چت برای فرمت بهتر استفاده کن
        if USE_OPENAI and os.environ.get("OPENAI_API_KEY"):
            notes = format_with_openai(text)
        else:
            notes = simple_format_notes(text)

        # ارسال جزوه (اگر طولانی بود قطعه قطعه بفرست)
        MAX = 3800
        for i in range(0, len(notes), MAX):
            await msg.reply_text(notes[i:i+MAX])
    except Exception as e:
        logger.exception(e)
        await msg.reply_text(f"خطا در پردازش: {e}")
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass

# ---------- تابع راه‌انداز ربات (polling) ----------
def run_bot():
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_handler))
    logger.info("Starting Telegram bot polling...")
    app.run_polling()

# ---------- Flask برای Render (health check) ----------
flask_app = Flask("telegram_note_service")

@flask_app.route("/")
def index():
    return "OK - telegram note bot is running"

# در زمان اجرا، ابتدا thread ربات را استارت کن، بعد Flask را اجرا کن
if name == "main":
    # بررسی متغیرها
    if not TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN تنظیم نشده. لطفا در تنظیمات Render آن را اضافه کن.")
        raise SystemExit("TELEGRAM_TOKEN missing")

    # اجرای ربات در ترد جداگانه
    t = threading.Thread(target=run_bot, daemon=True)
    t.start()

    port = int(os.environ.get("PORT", 5000))
    flask_app.run(host="0.0.0.0", port=port)