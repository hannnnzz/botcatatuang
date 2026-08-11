import os
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "")
GOOGLE_CREDS_FILE = os.getenv("GOOGLE_CREDS_FILE", "credentials.json")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")


_allowed_raw = os.getenv("ALLOWED_USER_IDS", "")
ALLOWED_USER_IDS = {int(x) for x in _allowed_raw.split(",") if x.strip()}

REMINDER_HOUR = os.getenv("REMINDER_HOUR", "21")
REMINDER_MINUTE = os.getenv("REMINDER_MINUTE", "0")

# Rate limit untuk pesan yang memicu Gemini API / Whisper (teks, foto, voice
# note) -- supaya 1 akun yang dibajak/dipakai iseng gak bisa spam biaya API
# atau bikin CPU Whisper keteteran. Default: maksimal 8 pesan per 60 detik.
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "8"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))

BUDGET_BULANAN = {
    "Kontrakan": 2_500_000,
    "Makan": 2_500_000,
    "Listrik/Internet/Pulsa": 800_000,
    "Transportasi": 500_000,
    "Kebutuhan Anak": 800_000,
    "Kesehatan": 300_000,
    "Lain-lain": 300_000,
}

TAGIHAN_RUTIN = {
    "Sewa Kos": 1500000,
    "Internet Wifi": 300000
}

WARNING_THRESHOLD = 0.8