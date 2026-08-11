import logging
import csv
import io
import os
import json
import tempfile
import time
import uuid
import asyncio
import matplotlib.pyplot as plt
import matplotlib.ticker as ticker
from datetime import time as dtime, datetime

from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from google import genai
from google.genai import types

import config
import sheets

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Inisialisasi Klien Gemini API
ai_client = genai.Client(api_key=config.GEMINI_API_KEY)


def format_rupiah(n: int) -> str:
    return "Rp{:,.0f}".format(n).replace(",", ".")


TELEGRAM_MAX_LEN = 4096


async def safe_reply(message, text: str, **kwargs):
    """Kirim balasan Telegram, otomatis dipecah jadi beberapa pesan kalau
    panjangnya lewat batas 4096 karakter -- daripada gagal terkirim total
    dengan error 'Message is too long'."""
    if len(text) <= TELEGRAM_MAX_LEN:
        await message.reply_text(text, **kwargs)
        return
    for i in range(0, len(text), TELEGRAM_MAX_LEN):
        await message.reply_text(text[i:i + TELEGRAM_MAX_LEN], **kwargs)


def is_allowed(user_id: int) -> bool:
    if not config.ALLOWED_USER_IDS:
        return False
    return user_id in config.ALLOWED_USER_IDS


async def guard(update: Update) -> bool:
    # Defense-in-depth: walau handler sudah dibatasi filters.ChatType.PRIVATE,
    # cek ulang di sini supaya kalau bot ini ntar ditambahkan ke grup, tidak ada
    # data keuangan yang diproses/dibalas ke chat non-privat sama sekali.
    if update.effective_chat and update.effective_chat.type != "private":
        return False

    user_id = update.effective_user.id
    if not is_allowed(user_id):
        await update.effective_message.reply_text(
            "Maaf, bot ini private khusus pencatatan keuangan keluarga. "
            f"User ID kamu: {user_id} (minta izin pemilik dulu ya)."
        )
        return False
    return True


# ---------------------------------------------------------------- Rate Limiting
#
# Cuma diterapkan ke handler yang memicu Gemini API / Whisper (teks, foto,
# voice note) -- yang paling mahal dari sisi biaya & CPU. Command baca-data
# ringan (/rekap, /budget, /export) sengaja tidak dibatasi.

_rate_limit_log: dict[int, list[float]] = {}


def is_rate_limited(user_id: int) -> tuple[bool, int]:
    """Sliding window rate limit. Balikin (limited?, sisa_detik_tunggu)."""
    now = time.time()
    window = config.RATE_LIMIT_WINDOW_SECONDS
    timestamps = _rate_limit_log.setdefault(user_id, [])

    # Buang catatan yang sudah di luar window
    while timestamps and now - timestamps[0] > window:
        timestamps.pop(0)

    if len(timestamps) >= config.RATE_LIMIT_MAX_REQUESTS:
        wait_left = int(window - (now - timestamps[0])) + 1
        return True, max(wait_left, 1)

    timestamps.append(now)
    return False, 0


async def check_rate_limit(update: Update) -> bool:
    """True kalau boleh lanjut, False kalau harus berhenti (sudah kena limit)."""
    user_id = update.effective_user.id
    limited, wait_left = is_rate_limited(user_id)
    if limited:
        await update.effective_message.reply_text(
            f"⏳ Pelan-pelan bosku, kebanyakan pesan nih! Coba lagi sekitar {wait_left} detik lagi ya."
        )
        return False
    return True


# ---------------------------------------------------------------- Konfirmasi Aksi Destruktif
#
# Aksi yang mengubah/menghapus data (hapus transaksi, edit transaksi) TIDAK
# langsung dieksekusi dari hasil parsing AI. Kita simpan dulu sebagai
# "pending action", tampilkan ke user apa yang bakal terjadi, dan baru
# dieksekusi kalau user menekan tombol konfirmasi. Ini mencegah AI yang salah
# paham (atau kena prompt injection dari teks/struk/voice note) langsung
# menghapus/mengubah data keuangan tanpa sepengetahuan user.

PENDING_ACTIONS: dict[str, dict] = {}
PENDING_ACTION_TTL_SECONDS = 5 * 60  # kadaluarsa 5 menit


def _register_pending_action(user_id: int, kind: str, payload: dict) -> str:
    action_id = uuid.uuid4().hex[:12]
    PENDING_ACTIONS[action_id] = {
        "user_id": user_id,
        "kind": kind,
        "payload": payload,
        "created_at": time.time(),
    }
    return action_id


def _pop_valid_pending_action(action_id: str, user_id: int):
    action = PENDING_ACTIONS.pop(action_id, None)
    if action is None:
        return None
    if action["user_id"] != user_id:
        return None
    if time.time() - action["created_at"] > PENDING_ACTION_TTL_SECONDS:
        return None
    return action


def _confirmation_keyboard(action_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ya, lanjutkan", callback_data=f"confirm:{action_id}"),
        InlineKeyboardButton("❌ Batal", callback_data=f"cancel:{action_id}"),
    ]])


async def handle_confirmation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not await guard(update):
        return

    user_id = update.effective_user.id
    try:
        decision, action_id = query.data.split(":", 1)
    except ValueError:
        return

    if decision == "cancel":
        PENDING_ACTIONS.pop(action_id, None)
        await query.edit_message_text("Dibatalkan, gak ada perubahan data.")
        return

    action = _pop_valid_pending_action(action_id, user_id)
    if action is None:
        await query.edit_message_text(
            "Konfirmasi ini sudah kadaluarsa/tidak valid lagi. Coba ulangi permintaannya ya."
        )
        return

    kind = action["kind"]
    payload = action["payload"]

    if kind == "delete":
        ok = sheets.execute_delete_row(payload["row_number"], payload["expected_row"])
        if ok:
            r = payload["expected_row"]
            await query.edit_message_text(
                f"🗑️ Berhasil dihapus: {r.get('Tipe')} {format_rupiah(int(r.get('Nominal', 0)))} - "
                f"{r.get('Keterangan')} ({r.get('Kategori')})"
            )
        else:
            await query.edit_message_text(
                "Gagal menghapus — data di sheet sudah berubah sejak dicek terakhir kali. "
                "Coba ulangi permintaannya ya."
            )

    elif kind == "update":
        ok = sheets.execute_update_row(
            payload["row_number"], payload["expected_old_row"],
            payload["category"], payload["keterangan"], payload["nominal"],
        )
        if ok:
            await query.edit_message_text(
                f"✏️ Berhasil diperbarui!\n- Data Lama: {payload['old_ket']} "
                f"(Rp{int(payload['old_nom']):,})\n- Data Baru: {payload['keterangan']} - "
                f"Rp{int(payload['nominal']):,} ({payload['category']})"
            )
        else:
            await query.edit_message_text(
                "Gagal update — data di sheet sudah berubah sejak dicek terakhir kali. "
                "Coba ulangi permintaannya ya."
            )

    elif kind == "bayar_utang":
        ok, msg = sheets.execute_bayar_utang(
            payload["row_number"], payload["expected_row"], payload["nominal_bayar"]
        )
        if ok:
            await query.edit_message_text(f"💸 {msg}")
        else:
            await query.edit_message_text(f"Gagal: {msg}")

    elif kind == "hapus_utang":
        ok = sheets.execute_hapus_utang(payload["row_number"], payload["expected_row"])
        if ok:
            r = payload["expected_row"]
            await query.edit_message_text(
                f"🗑️ Catatan utang atas nama {r.get('Nama Orang')} "
                f"(Rp{int(r.get('Nominal', 0)):,}) berhasil dihapus dari buku."
            )
        else:
            await query.edit_message_text(
                "Gagal menghapus — data di sheet sudah berubah sejak dicek terakhir kali. "
                "Coba ulangi permintaannya ya."
            )

    elif kind == "hapus_celengan":
        ok = sheets.execute_hapus_celengan(payload["row_number"], payload["expected_row"])
        if ok:
            r = payload["expected_row"]
            await query.edit_message_text(
                f"🗑️ Catatan celengan '{r.get('Nama Impian')}' "
                f"(Rp{int(r.get('Nominal', 0)):,}) berhasil dihapus dari buku."
            )
        else:
            await query.edit_message_text(
                "Gagal menghapus — data di sheet sudah berubah sejak dicek terakhir kali. "
                "Coba ulangi permintaannya ya."
            )


# ---------------------------------------------------------------- Commands

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    await update.message.reply_text(
        "👋 Halo! Asisten Keuangan Keluarga Siap Membantu!\n\n"
        "Bot ini khusus digunakan untuk mencatat keuangan, analisis pengeluaran, serta saling transparan antar pasangan! 💰✨\n\n"
        "📌 Cara Menggunakan:\n"
        "• Catat / Edit / Hapus Otomatis (Teks / Voice / Struk):\n"
        "  Ketik/omong biasa: _'Abis beli bensin 50rb'_, _'Hapus transaksi kopi kemarin'_\n"
        "  Kirim foto nota/struk belanjaan atau voice note.\n\n"
        "• Obrolan & Analisis Keuangan:\n"
        "  _'Bulan ini pengeluaran kita boros di mana?'_\n"
        "  _'Cek total pengeluaran istri gw bulan ini'_\n"
        "  _'Ingetin istri gw buat nyatet belanjaan'_\n\n"
        "• Command Manual\n"
        "  /rekap - Grafik & rekap pengeluaran bulanan\n"
        "  /budget - Cek batas budget bulanan\n"
        "  /export - Download laporan CSV"
    )


async def rekap(update: Update, context: ContextTypes.DEFAULT_TYPE, target_user_id=None):
    if not await guard(update):
        return

    args = context.args
    target_months = []

    if args:
        joined_args = "".join(args)
        raw_months = joined_args.split(",")
        for m in raw_months:
            m = m.strip()
            if m.isdigit():
                month_num = int(m)
                if 1 <= month_num <= 12:
                    target_months.append(month_num)

    if not target_months:
        target_months = [datetime.now().month]

    all_rows = sheets.get_all_rows()
    if not all_rows:
        await update.message.reply_text("Belum ada data transaksi sama sekali.")
        return

    rows = []
    for r in all_rows:
        tgl_str = r.get("Tanggal", "")
        try:
            if "-" in tgl_str:
                parts = tgl_str.split("-")
                bulan = int(parts[1])
                if bulan in target_months:
                    
                    if target_user_id and str(r.get("UserID")) != str(target_user_id):
                        continue 
                    rows.append(r)
        except Exception:
            continue

    if not rows:
        nama_bulan_str = ", ".join(str(m) for m in target_months)
        await update.message.reply_text(f"Tidak ada transaksi ditemukan untuk bulan ke: {nama_bulan_str}.")
        return

    total_pengeluaran = sum(int(r["Nominal"]) for r in rows if r["Tipe"] == "Pengeluaran")
    total_pemasukan = sum(int(r["Nominal"]) for r in rows if r["Tipe"] == "Pemasukan")

    nama_bulan_str = ", ".join(str(m) for m in target_months)
    teks_rekap = (
        f"📈 Rekap Transaksi (Bulan: {nama_bulan_str})\n\n"
        f"📥 Pemasukan: {format_rupiah(total_pemasukan)}\n"
        f"📤 Pengeluaran: {format_rupiah(total_pengeluaran)}\n"
        f"💰 Selisih: {format_rupiah(total_pemasukan - total_pengeluaran)}"
    )

    per_kategori = {}
    for r in rows:
        if r["Tipe"] != "Pengeluaran":
            continue
        kat = r["Kategori"]
        per_kategori[kat] = per_kategori.get(kat, 0) + int(r["Nominal"])

    if per_kategori:
        sorted_data = sorted(per_kategori.items(), key=lambda x: x[1])
        kategori_list = [x[0] for x in sorted_data]
        total_list = [x[1] for x in sorted_data]

        plt.figure(figsize=(9, 5))
        bars = plt.barh(kategori_list, total_list, color='#4C72B0')
        
        ax = plt.gca()
        ax.xaxis.set_major_locator(ticker.MultipleLocator(250000)) 
        ax.xaxis.set_major_formatter(ticker.StrMethodFormatter('{x:,.0f}'))
        ax.bar_label(bars, padding=5, fmt=lambda x: f"Rp {x:,.0f}")

        plt.xlabel('Nominal (Rp)')
        plt.title(f'Grafik Pengeluaran (Bulan: {nama_bulan_str})')
        plt.tight_layout()

        bio = io.BytesIO()
        plt.savefig(bio, format='png', dpi=300)
        bio.seek(0)
        plt.close()

        # Caption foto di Telegram dibatasi 1024 karakter (beda dari limit pesan
        # teks biasa yang 4096) -- potong kalau kepanjangan biar gak gagal kirim.
        caption = teks_rekap if len(teks_rekap) <= 1024 else teks_rekap[:1021] + "..."
        await update.message.reply_photo(
            photo=bio,
            caption=caption,
            parse_mode="Markdown"
        )
    else:
        await safe_reply(update.message, teks_rekap, parse_mode="Markdown")


async def budget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    rows = sheets.get_this_month_transactions()
    per_kategori = {}
    for r in rows:
        if r["Tipe"] != "Pengeluaran":
            continue
        kat = r["Kategori"]
        per_kategori[kat] = per_kategori.get(kat, 0) + int(r["Nominal"])

    lines = ["💰 Progress Budget Bulan Ini\n"]
    for kat, limit in config.BUDGET_BULANAN.items():
        terpakai = per_kategori.get(kat, 0)
        pct = terpakai / limit if limit else 0
        if pct >= 1:
            emoji = "🔴"
        elif pct >= config.WARNING_THRESHOLD:
            emoji = "🟡"
        else:
            emoji = "🟢"
        lines.append(f"{emoji} {kat}: {format_rupiah(terpakai)} / {format_rupiah(limit)} ({pct*100:.0f}%)")

    await safe_reply(update.message, "\n".join(lines))


# ---------------------------------------------------------------- Core AI Brain

def get_system_prompt():
    # Tarik daftar kategori langsung dari Google Sheets
    kategori_list = sheets.get_all_kategori()
    kategori_str = "\n".join([f"- {k}" for k in kategori_list])
    
    return f"""
Kamu adalah 'Bass Mendat Mendut Bot', asisten keuangan pribadi & keluarga yang humoris, ramah, dan sangat fokus.

DAFTAR KATEGORI STANDAR SAAT INI (Update Otomatis):
{kategori_str}
*(Khusus untuk Pemasukan, isi kategori dengan "Pemasukan")*

TUGAS UTAMA KAMU:

1. PUSAT PERHATIAN & PEMBATASAN (GUARDRAIL):
   - Kamu HANYA boleh merespons topik tentang pencatatan keuangan, analisis pengeluaran/pemasukan, tabungan, budget, utang, celengan/tabungan, dan interaksi reminder/transparansi keuangan antar pasangan.
   - FORECAST & ROASTING BUDGET: Perhatikan bagian "Proyeksi Budget Bulan Ini". Jika ada kategori yang statusnya "BAKAL JEBOL" atau "RAWAN", berikan peringatan atau roasting tipis-tipis tapi masuk akal.
   - Jika pengguna bertanya di luar topik keuangan, TOLAK dengan sarkas sengak dan bernada humor jokes bapak-bapak dengan konteks bebas namun tetap dengan tujuan asisten keuangan.
   - ATURAN KHUSUS UTANG: 
     1. Jika user BARU MEMINJAM/MEMBERI PINJAMAN (contoh: "gw ngutang ke X", "si X pinjem uang 50rb"), gunakan action "RECORD_UTANG".
     2. Jika ada aktivitas MENGEMBALIKAN, MEMBAYAR, atau MENCICIL utang/piutang (contoh: "gw cicil utang ke X", "gw bayar utang", "si X bayar utangnya", "lunasin"), kamu WAJIB gunakan action "PAY_UTANG"! JANGAN PERNAH gunakan RECORD_UTANG untuk pembayaran atau cicilan!
     3. Jika di PAY_UTANG user bilang "bayar semua", "lunas", atau tidak menyebutkan nominal uang, kamu WAJIB melihat nominal dari "DAFTAR UTANG/PIUTANG AKTIF" dan masukkan angka sisa utang tersebut ke dalam field `nominal`. Jangan pernah isi 0!

2. EVALUASI AKSI & PEMETAAN KATEGORI:
   - Setiap pesan pengguna harus kamu evaluasi ke format JSON berikut.

   Format JSON Output:
   {{
     "action": "RECORD_TRANSACTION" | "SEND_REMINDER" | "GET_REKAP" | "EXPORT_CSV" | "DELETE_LAST" | "DELETE_SPECIFIC" | "UPDATE_TRANSACTION" | "FIX_CATEGORIES" | "RECORD_UTANG" | "READ_UTANG" | "PAY_UTANG" | "DELETE_UTANG" | "ADD_KATEGORI" | "ADD_SAVINGS" | "WITHDRAW_SAVINGS" | "DELETE_SAVINGS" | "GET_SAVINGS_PROGRESS" | "CHAT",
     
     "transaction_data": {{
        "tipe": "Pengeluaran atau Pemasukan",
        "kategori": "HARUS PILIH DARI DAFTAR KATEGORI STANDAR DI ATAS",
        "keterangan": "detail singkat barang/transaksinya",
        "nominal": 50000
     }},
     "reminder_data": {{
        "target_user_id": "null atau ID pasangan",
        "message": "pesan ingatan"
     }},
     "delete_criteria": {{
        "keyword": "nama barang yang dicari atau null",
        "nominal": "50000 atau null",
        "date_str": "tanggal jika ada atau null"
     }},
     "update_criteria": {{
        "old_keyword": "keyword lama",
        "old_nominal": "50000 atau null",
        "new_kategori": "kategori baru jika diubah atau null",
        "new_keterangan": "keterangan baru",
        "new_nominal": 60000
     }},
     "fix_criteria": {{
        "month": "angka bulan (1-12) atau null jika ingin semua"
     }},
     "rekap_data": {{
        "target_user_id": "ID user jika minta rekap spesifik satu orang, atau null jika minta semua gabungan"
     }},
     "utang_data": {{
        "tipe": "Utang atau Piutang",
        "nama_orang": "Nama pihak",
        "nominal": 50000,
        "keterangan": "keterangan utang"
     }},
     "bayar_utang_data": {{
        "nama_orang": "Nama pihak yang utangnya dibayar",
        "nominal": 50000
     }},
     "hapus_utang_data": {{
        "nama_orang": "Nama pihak yang catatan utangnya mau dihapus total"
     }},
     "kategori_data": {{
        "nama_kategori": "nama kategori baru"
     }},
     "celengan_data": {{
        "nama_impian": "Nama celengan",
        "nominal": 100000,
        "keterangan": "Nabung, Tarik Dana, atau Hapus"
     }},
     
     "reply_text": "Pesan balasan santai/lucu dari AI"
   }}

   - FILTER DATA USER: Setiap transaksi punya "UserID" dan "UserName". 
     Jika user nanya "pengeluaran gw/saya", hitung HANYA data dengan UserID user saat ini. 
     Jika nanya "pengeluaran pasangan/dia", hitung HANYA data milik ID pasangan. 
     Jika nanya "total semua", gabungkan keduanya dan buatkan rinciannya siapa ngeluarin berapa.
"""

async def process_ai_input(update: Update, user_id: int, user_name: str, input_text: str, context: ContextTypes.DEFAULT_TYPE, image_bytes=None, audio_bytes=None):
    all_rows = sheets.get_all_rows()
    
    recent_rows = all_rows[-60:] if all_rows else []
    data_str = json.dumps(recent_rows, ensure_ascii=False) if recent_rows else "Belum ada transaksi."

    forecast_str = sheets.get_budget_forecast()

    utang_aktif_str = sheets.cek_utang()

    partner_ids = [uid for uid in config.ALLOWED_USER_IDS if uid != user_id]
    partner_id_target = partner_ids[0] if partner_ids else user_id

    user_context = f"""
Data Pengguna: ID={user_id}, Nama={user_name}
Daftar User ID Terdaftar di Bot: {config.ALLOWED_USER_IDS} (ID Pasangan kemungkinan: {partner_id_target})
Riwayat Transaksi Terakhir (Google Sheets):
{data_str}
Proyeksi Budget Bulan Ini (Dihitung Sistem):
{forecast_str}
*(Catatan untuk AI: Jika user bertanya bagaimana proyeksi ini dihitung, jelaskan bahwa rumusnya adalah: Total pengeluaran sejauh ini dibagi dengan tanggal hari ini, lalu dikali total hari dalam bulan ini).*

Pesan Pengguna: "{input_text}"
"""

    contents = [user_context]
    if image_bytes:
        image_part = types.Part.from_bytes(
            data=image_bytes,
            mime_type='image/jpeg',
        )
        contents.append(image_part)
    if audio_bytes:
        audio_part = types.Part.from_bytes(
            data=audio_bytes,
            mime_type='audio/ogg',
        )
        contents.append(audio_part)

    async def _call_gemini_with_retry(max_attempts=3, base_delay=1.5):
        last_exc = None
        for attempt in range(max_attempts):
            try:
                return ai_client.models.generate_content(
                    model='gemini-3.1-flash-lite',
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=get_system_prompt(),
                        response_mime_type="application/json"
                    )
                )
            except Exception as e:
                last_exc = e
                logger.warning("Percobaan ke-%d panggil Gemini API gagal: %s", attempt + 1, e)
                if attempt < max_attempts - 1:
                    await asyncio.sleep(base_delay * (2 ** attempt))
        raise last_exc

    try:
        response = await _call_gemini_with_retry()
    except Exception as e:
        logger.error("Gemini API gagal terus setelah beberapa percobaan: %s", e)
        return "Duh, otak AI-nya lagi susah dihubungi (server API kayaknya lagi gangguan). Coba lagi beberapa saat ya!"

    try:
        raw_text = response.text.replace("```json", "").replace("```", "").strip()
        res_json = json.loads(raw_text)
    except (json.JSONDecodeError, AttributeError, ValueError) as e:
        logger.error("Gagal parse JSON dari Gemini: %s | raw response: %r", e, getattr(response, "text", None))
        return "Duh, jawaban AI-nya formatnya aneh nih, gak bisa diproses. Coba ulangi dengan kalimat yang lebih simpel ya!"

    action = res_json.get("action", "CHAT")
    reply_text = res_json.get("reply_text", "Siap!")

    try:

        # 1. Eksekusi Pencatatan Otomatis (Pemasukan / Pengeluaran)
        if action == "RECORD_TRANSACTION" and "transaction_data" in res_json:
            tx = res_json["transaction_data"]
            tipe = tx.get("tipe", "Pengeluaran")
            kat = tx.get("kategori", "Lain-lain")
            ket = tx.get("keterangan", "Pencatatan AI")
            nom = int(tx.get("nominal", 0))

            if nom > 0:
                warning_msg = sheets.append_transaction(tipe, kat, ket, nom, user_id, user_name)
                reply_text += f"\n\n✅ *Otomatis Tercatat:* {tipe} Rp{nom:,} ({kat} - {ket})"
                
                # Tambahkan peringatan kalau budget mendekati limit atau jebol
                if warning_msg:
                    reply_text += f"\n\n{warning_msg}"

        # 2. Eksekusi Pengiriman Reminder ke Pasangan
        elif action == "SEND_REMINDER" and "reminder_data" in res_json:
            rem = res_json["reminder_data"]
            target_id = rem.get("target_user_id") or partner_id_target
            msg = rem.get("message", "Jangan lupa catat pengeluaran hari ini ya!")
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=f"🔔 Pesan Reminder dari {user_name}:\n\"{msg}\""
                )
                reply_text += f"\n\n📬 Reminder berhasil dikirimkan ke pasanganmu!"
            except Exception:
                reply_text += f"\n\n⚠️ Gagal mengirimkan pesan ke pasangan."

        # 3. Panggil Rekap Grafik
        elif action == "GET_REKAP":
            req_data = res_json.get("rekap_data", {})
            t_id = req_data.get("target_user_id")
            
            await safe_reply(update.message, reply_text, parse_mode="Markdown")
            await rekap(update, context, target_user_id=t_id) # Lempar ID-nya ke sini
            return None

        # 4. Panggil Export CSV
        elif action == "EXPORT_CSV":
            await safe_reply(update.message, reply_text, parse_mode="Markdown")
            await export_csv(update, context)
            return None

        # 5. Hapus Transaksi Terakhir (minta konfirmasi dulu sebelum benar-benar hapus)
        elif action == "DELETE_LAST":
            found = sheets.find_last_transaction(user_id)
            if found is None:
                reply_text = "Gak ada catatan kamu yang bisa dihapus."
                return reply_text
            row_number, row = found
            action_id = _register_pending_action(
                user_id, "delete", {"row_number": row_number, "expected_row": row}
            )
            await update.message.reply_text(
                f"⚠️ Yakin mau hapus transaksi ini?\n\n"
                f"{row['Tipe']} {format_rupiah(int(row['Nominal']))} - {row['Keterangan']} ({row['Kategori']})",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        # 6. Hapus Transaksi Spesifik Berdasarkan Parameter (minta konfirmasi dulu)
        elif action == "DELETE_SPECIFIC" and "delete_criteria" in res_json:
            crit = res_json["delete_criteria"]
            kw = crit.get("keyword")
            nom = crit.get("nominal")
            d_str = crit.get("date_str")

            found = sheets.find_transaction_by_params(user_id, keyword=kw, nominal=nom, date_str=d_str)
            if found is None:
                reply_text = "Duh, gak ketemu transaksi yang cocok dengan kriteria tersebut. Coba sebutkan nominal dan keterangannya lebih jelas ya!"
                return reply_text
            row_number, row = found
            action_id = _register_pending_action(
                user_id, "delete", {"row_number": row_number, "expected_row": row}
            )
            await update.message.reply_text(
                f"⚠️ Yakin mau hapus transaksi ini?\n\n"
                f"{row.get('Tipe')} Rp{int(row.get('Nominal', 0)):,} - {row.get('Keterangan')} "
                f"({row.get('Kategori')}, {row.get('Tanggal')})",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        # 7. Update / Edit Transaksi Lama (minta konfirmasi dulu sebelum benar-benar update)
        elif action == "UPDATE_TRANSACTION" and "update_criteria" in res_json:
            crit = res_json["update_criteria"]
            okw = crit.get("old_keyword")
            onom = crit.get("old_nominal")
            ncat = crit.get("new_kategori")
            nket = crit.get("new_keterangan")
            nnom = crit.get("new_nominal")

            found = sheets.find_transaction_for_update(
                user_id=user_id,
                old_keyword=okw,
                old_nominal=onom,
                new_kategori=ncat,
                new_keterangan=nket,
                new_nominal=nnom,
            )

            if found is None:
                reply_text = "Duh, gak ketemu transaksi lama yang cocok buat di-update. Coba sebutkan detail nominal atau keterangannya lebih spesifik ya!"
                return reply_text

            action_id = _register_pending_action(user_id, "update", {
                "row_number": found["row_number"],
                "expected_old_row": found["old_row"],
                "category": found["category"],
                "keterangan": found["new_ket"],
                "nominal": found["new_nom"],
                "old_ket": found["old_ket"],
                "old_nom": found["old_nom"],
            })
            await update.message.reply_text(
                f"⚠️ Yakin mau update transaksi ini?\n\n"
                f"Data Lama: {found['old_ket']} (Rp{int(found['old_nom']):,})\n"
                f"Data Baru: {found['new_ket']} - Rp{int(found['new_nom']):,} ({found['category']})",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        # 8. Aksi untuk Memperbaiki/Merapikan Kategori Lama secara Massal
        elif action == "FIX_CATEGORIES":
            target_month = None
            if isinstance(res_json.get("fix_criteria"), dict):
                target_month = res_json.get("fix_criteria").get("month")
            
            fixed_total, backup_name = sheets.fix_all_categories_in_sheets(target_month=target_month)
            final_reply = f"{reply_text}\n\n✨ Berhasil merapikan & memetakan ulang **{fixed_total} baris** kategori yang tidak sesuai standar!"
            if backup_name:
                final_reply += f"\n📦 Backup data sebelum diubah tersimpan di tab '{backup_name}' (buat jaga-jaga kalau ada yang salah tebak)."
            return final_reply

        # 9. Aksi untuk Mencatat Utang/Piutang di Sheet Baru
        elif action == "RECORD_UTANG" and "utang_data" in res_json:
            ud = res_json["utang_data"]
            tipe_utang = ud.get("tipe", "Utang")
            nama_orang = ud.get("nama_orang", "Fulan")
            nom_utang = int(ud.get("nominal", 0))
            ket_utang = ud.get("keterangan", "Pinjam uang")

            if nom_utang > 0:
                msg = sheets.catat_utang(tipe_utang, nama_orang, nom_utang, ket_utang)
                reply_text += f"\n\n📝 *Buku Utang Update:*\n{msg}"
            return reply_text

        # 9b. Baca Daftar Utang/Piutang Aktif (read-only, gak butuh konfirmasi)
        elif action == "READ_UTANG":
            msg = sheets.cek_utang()
            reply_text += f"\n\n{msg}"
            return reply_text

        # 9c. Bayar/Cicil Utang (minta konfirmasi dulu -- cari SEMUA match nama
        # dulu, kalau ada lebih dari satu yang cocok, jangan asal ambil satu,
        # minta user perjelas nama supaya orang yang salah gak kebayar/kepotong)
        elif action == "PAY_UTANG" and "bayar_utang_data" in res_json:
            bd = res_json["bayar_utang_data"]
            nama_orang = bd.get("nama_orang", "")
            nominal_bayar = int(bd.get("nominal", 0))

            matches = sheets.find_utang_by_name(nama_orang)
            if not matches:
                reply_text = f"Nggak ketemu catatan utang atas nama '{nama_orang}' yang masih aktif."
                return reply_text
            if len(matches) > 1:
                daftar = "\n".join(
                    f"- {r.get('Nama Orang')} ({r.get('Tipe')}, Sisa Rp{int(r.get('Total Sisa Akhir', 0)):,})"
                    for _, r in matches
                )
                reply_text = (
                    f"Ada beberapa catatan yang cocok dengan '{nama_orang}', gw gak mau asal tebak:\n{daftar}\n\n"
                    "Tolong sebutkan nama yang lebih spesifik ya."
                )
                return reply_text

            row_number, row = matches[0]
            if nominal_bayar == 0:
                nominal_bayar = int(row.get("Total Sisa Akhir", 0))
            action_id = _register_pending_action(user_id, "bayar_utang", {
                "row_number": row_number, "expected_row": row, "nominal_bayar": nominal_bayar,
            })
            await update.message.reply_text(
                f"⚠️ Yakin mau bayar/cicil utang ini?\n\n"
                f"{row.get('Tipe')} - {row.get('Nama Orang')}: Rp{int(row.get('Nominal', 0)):,}\n"
                f"Pembayaran: Rp{nominal_bayar:,}",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        # 9d. Hapus Catatan Utang (minta konfirmasi dulu, sama alasannya kayak PAY_UTANG)
        elif action == "DELETE_UTANG" and "hapus_utang_data" in res_json:
            hd = res_json["hapus_utang_data"]
            nama_orang = hd.get("nama_orang", "")

            matches = sheets.find_utang_by_name(nama_orang, only_belum_lunas=False)
            if not matches:
                reply_text = f"Gak ketemu utang atas nama '{nama_orang}' buat dihapus."
                return reply_text
            if len(matches) > 1:
                daftar = "\n".join(
                    f"- {r.get('Nama Orang')} ({r.get('Tipe')}, Sisa Rp{int(r.get('Total Sisa Akhir', 0)):,}, {r.get('Status')})"
                    for _, r in matches
                )
                reply_text = (
                    f"Ada beberapa catatan yang cocok dengan '{nama_orang}', gw gak mau asal tebak:\n{daftar}\n\n"
                    "Tolong sebutkan nama yang lebih spesifik ya."
                )
                return reply_text

            row_number, row = matches[0]
            action_id = _register_pending_action(user_id, "hapus_utang", {
                "row_number": row_number, "expected_row": row,
            })
            await update.message.reply_text(
                f"⚠️ Yakin mau hapus catatan utang ini?\n\n"
                f"{row.get('Tipe')} - {row.get('Nama Orang')}: Sisa Rp{int(row.get('Total Sisa Akhir', 0)):,} "
                f"({row.get('Status')})",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        # 10. Aksi Menyesuaikan Kategori
        elif action == "ADD_KATEGORI" and "kategori_data" in res_json:
            k_nama = res_json["kategori_data"].get("nama_kategori")
            if k_nama:
                msg = sheets.add_kategori(k_nama)
                reply_text += f"\n\n📂 {msg}"
            return reply_text
            
        # 11. Aksi Nyelengin Uang
        elif action == "ADD_SAVINGS" and "celengan_data" in res_json:
            c_data = res_json["celengan_data"]
            impian = c_data.get("nama_impian", "Celengan Umum")
            nom = int(c_data.get("nominal", 0))
            ket = c_data.get("keterangan", "Nabung rutin")
            
            if nom > 0:
                msg = sheets.catat_celengan(impian, nom, ket)
                reply_text += f"\n\n💰 {msg}"
            return reply_text

        # 11b. Aksi Tarik Dana dari Celengan
        elif action == "WITHDRAW_SAVINGS" and "celengan_data" in res_json:
            c_data = res_json["celengan_data"]
            impian = c_data.get("nama_impian", "Celengan Umum")
            nom = int(c_data.get("nominal", 0))
            ket = c_data.get("keterangan", "Tarik dana")

            if nom > 0:
                msg = sheets.tarik_celengan(impian, nom, ket)
                reply_text += f"\n\n💸 {msg}"
            return reply_text

        # 12. Aksi Rekap Celengan
        elif action == "GET_SAVINGS_PROGRESS":
            msg = sheets.rekap_celengan()
            reply_text += f"\n\n{msg}"
            return reply_text

        # 13. Aksi Hapus Catatan Celengan (minta konfirmasi dulu, verifikasi ulang
        # sebelum dieksekusi -- sama pola dry-run+verify kayak transaksi/utang)
        elif action == "DELETE_SAVINGS" and "celengan_data" in res_json:
            c_data = res_json["celengan_data"]
            impian = c_data.get("nama_impian", "Celengan Umum")

            found = sheets.find_celengan_last_entry(impian)
            if found is None:
                reply_text = f"Gak ketemu catatan celengan buat '{impian}' yang bisa dihapus."
                return reply_text

            row_number, row = found
            action_id = _register_pending_action(user_id, "hapus_celengan", {
                "row_number": row_number, "expected_row": row,
            })
            await update.message.reply_text(
                f"⚠️ Yakin mau hapus catatan celengan terakhir ini?\n\n"
                f"'{row.get('Nama Impian')}': Rp{int(row.get('Nominal', 0)):,} ({row.get('Keterangan')})",
                reply_markup=_confirmation_keyboard(action_id),
            )
            return reply_text

        return reply_text

    except Exception as e:
        logger.error("Error pemrosesan AI: %s", e)
        return "Duh, otak AI-nya lagi pusing mikirin utang! Coba ulangi pertanyaannya ya."


# ---------------------------------------------------------------- Handlers

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not await check_rate_limit(update):
        return
    user = update.effective_user
    user_text = update.message.text
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    ai_reply = await process_ai_input(update, user.id, user.full_name, user_text, context)
    if ai_reply is not None:
        await safe_reply(update.message, ai_reply, parse_mode="Markdown")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not await check_rate_limit(update):
        return
    user = update.effective_user
    photo_file = await update.message.photo[-1].get_file()
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

    with tempfile.TemporaryDirectory() as tmp_dir:
        image_path = os.path.join(tmp_dir, "struk.jpg")
        await photo_file.download_to_drive(image_path)
        with open(image_path, "rb") as f:
            photo_bytes = f.read()

    caption = update.message.caption or "Ini adalah struk/nota belanja. Tolong jumlahkan total akhirnya saja dan masukkan ke satu kategori yang paling dominan (misalnya 'Belanja' atau 'Makan'). Jangan catat per item, cukup catat total keseluruhannya saja sebagai 1 transaksi pengeluaran."
    ai_reply = await process_ai_input(update, user.id, user.full_name, caption, context, image_bytes=photo_bytes)
    await update.message.reply_text(ai_reply, parse_mode="Markdown")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    if not await check_rate_limit(update):
        return
    user = update.effective_user
    voice_file = await update.message.voice.get_file()
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

    with tempfile.TemporaryDirectory() as tmp_dir:
        audio_path = os.path.join(tmp_dir, "voice.ogg")
        await voice_file.download_to_drive(audio_path)
        with open(audio_path, "rb") as f:
            audio_bytes = f.read()

    ai_reply = await process_ai_input(
        update, user.id, user.full_name,
        "[Voice Note terlampir, dengarkan dan proses isi ucapannya sebagai catatan keuangan]",
        context, audio_bytes=audio_bytes,
    )
    await update.message.reply_text(ai_reply, parse_mode="Markdown")


async def daily_reminder(context: ContextTypes.DEFAULT_TYPE):
    for user_id in config.ALLOWED_USER_IDS:
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="🌙 Udah nyatet pengeluaran hari ini belum? Langsung kirim pesan, voice, atau foto ke sini ya!",
            )
        except Exception as e:
            logger.warning("Gagal kirim reminder ke %s: %s", user_id, e)

async def monthly_bill_reminder(context: ContextTypes.DEFAULT_TYPE):
    today = datetime.now()
    # Atur tanggal berapanya di sini (misal tanggal 25)
    if today.day == 25:
        for user_id in config.ALLOWED_USER_IDS:
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text="📅 *[REMINDER TANGGAL 25]*\nHaloo! Udah gajian kan? Jangan pura-pura lupa, yuk bayar tagihan Listrik, Internet, sama Kontrakan! Kalau udah, langsung catet di sini ya! 💸",
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.warning("Gagal kirim bill reminder ke %s: %s", user_id, e)


async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return

    rows = sheets.get_this_month_transactions()
    if not rows:
        await update.message.reply_text("Belum ada transaksi bulan ini untuk diekspor.")
        return

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Tanggal", "Tipe", "Kategori", "Keterangan", "Nominal", "UserID", "NamaUser"])

    # PENTING: sanitize_cell lagi di sini, meski sheets.py udah nyanitize pas
    # nulis ke Google Sheets. Alasannya: begitu tersimpan di Sheets sebagai teks,
    # prefix "'" yang mencegah formula injection itu cuma dipahami oleh Sheets/Excel
    # sendiri -- get_all_records() balikin nilai ASLI tanpa prefix itu. Kalau file
    # CSV ini dibuka lagi di Excel, teks yang diawali "=/+/-/@" bakal dieksekusi
    # lagi sebagai formula kalau gak disanitasi ulang di titik ekspor ini.
    for r in rows:
        writer.writerow([
            sheets.sanitize_cell(r.get("Tanggal")),
            sheets.sanitize_cell(r.get("Tipe")),
            sheets.sanitize_cell(r.get("Kategori")),
            sheets.sanitize_cell(r.get("Keterangan")),
            r.get("Nominal"),
            r.get("UserID"),
            sheets.sanitize_cell(r.get("NamaUser")),
        ])
    
    output.seek(0)
    bio = io.BytesIO(output.getvalue().encode('utf-8'))
    bio.name = "laporan_keuangan_keluarga.csv"

    await update.message.reply_document(
        document=bio,
        caption="📁 Laporan keuangan lengkap bulanan siap diunduh."
    )


async def post_init(application: Application):
    commands = [
        BotCommand("start", "Mulai bot & panduan"),
        BotCommand("rekap", "Lihat grafik & rekap bulanan"),
        BotCommand("budget", "Cek progress budget bulanan"),
        BotCommand("export", "Download CSV transaksi"),
    ]
    await application.bot.set_my_commands(commands)


def main():
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN belum di-set di .env")
    if not config.GOOGLE_SHEET_ID:
        raise SystemExit("GOOGLE_SHEET_ID belum di-set di .env")

    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(post_init).build()

    # Semua handler DIBATASI cuma jalan di chat privat (bukan grup/channel) -
    # data keuangan keluarga tidak boleh diproses/dibalas kalau bot ini suatu
    # saat nyasar ditambahkan ke grup.
    PRIVATE_ONLY = filters.ChatType.PRIVATE

    # Register Handlers yang penting saja
    app.add_handler(CommandHandler("start", start, filters=PRIVATE_ONLY))
    app.add_handler(CommandHandler("help", start, filters=PRIVATE_ONLY))
    app.add_handler(CommandHandler("rekap", rekap, filters=PRIVATE_ONLY))
    app.add_handler(CommandHandler("budget", budget, filters=PRIVATE_ONLY))
    app.add_handler(CommandHandler("export", export_csv, filters=PRIVATE_ONLY))

    # Message Handlers AI
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & PRIVATE_ONLY, handle_text))
    app.add_handler(MessageHandler(filters.PHOTO & PRIVATE_ONLY, handle_photo))
    app.add_handler(MessageHandler(filters.VOICE & PRIVATE_ONLY, handle_voice))

    # Tombol konfirmasi Ya/Batal untuk aksi hapus/update transaksi
    app.add_handler(CallbackQueryHandler(handle_confirmation_callback))

    # Job Queue Reminders
    if config.REMINDER_HOUR != "":
        app.job_queue.run_daily(
            daily_reminder,
            time=dtime(hour=int(config.REMINDER_HOUR), minute=int(config.REMINDER_MINUTE)),
        )
        # Tambahan untuk reminder bulanan (berjalan di jam yang sama kayak reminder harian)
        app.job_queue.run_daily(
            monthly_bill_reminder,
            time=dtime(hour=int(config.REMINDER_HOUR), minute=int(config.REMINDER_MINUTE)),
        )

    logger.info("Bot Jalan...")
    app.run_polling()


if __name__ == "__main__":
    main()