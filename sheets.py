"""
Semua fungsi buat baca/tulis ke Google Sheets.
Sheet 'Transaksi' dipakai sebagai database pencatatan.
Kolom: Timestamp | Tanggal | Tipe | Kategori | Keterangan | Nominal | UserID | UserName
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import calendar
import time as _time
import gspread
from google.oauth2.service_account import Credentials

import config

# Semua timestamp pencatatan pakai WIB eksplisit -- kalau bot di-deploy di
# server ber-TZ UTC (umum di banyak hosting), datetime.now() tanpa tzinfo
# bakal geser ~7 jam dari waktu Indonesia (bisa kepotong ke tanggal yang
# salah pas mepet tengah malam).
WIB = ZoneInfo("Asia/Jakarta")


def _now_wib() -> datetime:
    return datetime.now(WIB)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    # Sengaja pakai drive.file (bukan /drive penuh) supaya kalau credentials.json
    # bocor, service account TIDAK bisa mengakses seluruh Drive akun -- hanya
    # file yang sudah eksplisit dibagikan/dibuat oleh service account ini.
    "https://www.googleapis.com/auth/drive.file",
]


def _retry(func, *args, max_attempts=3, base_delay=1.0, **kwargs):
    """Panggil operasi Google Sheets dengan retry + exponential backoff.
    Cuma retry untuk error TRANSIENT (rate limit HTTP 429, gangguan jaringan
    sesaat) -- error lain (misal WorksheetNotFound) langsung dilempar apa
    adanya supaya logika except di pemanggil tetap jalan seperti biasa."""
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return func(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            last_exc = e
        except (ConnectionError, TimeoutError, OSError) as e:
            last_exc = e
        if attempt < max_attempts - 1:
            _time.sleep(base_delay * (2 ** attempt))
    raise last_exc

HEADER = ["Timestamp", "Tanggal", "Tipe", "Kategori", "Keterangan", "Nominal", "UserID", "UserName"]
SHEET_NAME = "Transaksi"

_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_cell(value):
    """Cegah formula/CSV injection pada SEMUA kolom teks bebas yang ditulis ke
    Google Sheets (keterangan, nama_orang, nama_impian, nama_kategori, dst),
    bukan cuma satu kolom saja. Kalau teks diawali karakter yang bisa dibaca
    Excel/Sheets sebagai awalan formula, kasih prefix kutip supaya jadi teks biasa."""
    if value is None:
        return value
    s = str(value)
    if s.startswith(_DANGEROUS_PREFIXES):
        return "'" + s
    return s

_client = None
_worksheet = None


def get_client():
    global _client
    if _client is None:
        creds = Credentials.from_service_account_file(config.GOOGLE_CREDS_FILE, scopes=SCOPES)
        _client = gspread.authorize(creds)
    return _client


def get_worksheet():
    global _worksheet
    if _worksheet is not None:
        return _worksheet

    client = get_client()
    sh = _retry(client.open_by_key, config.GOOGLE_SHEET_ID)

    try:
        ws = _retry(sh.worksheet, SHEET_NAME)
    except gspread.exceptions.WorksheetNotFound:
        ws = _retry(sh.add_worksheet, title=SHEET_NAME, rows=1000, cols=len(HEADER))
        _retry(ws.append_row, HEADER)

    _worksheet = ws
    return ws


# Cache sederhana buat get_all_rows() -- dipanggil berkali-kali dalam satu
# request (cek budget, rekap, konteks AI, dst), jadi daripada full-read sheet
# tiap kali, simpan hasilnya selama beberapa detik. Di-invalidate manual tiap
# kali ada tulisan baru ke tab Transaksi (append/delete/update/fix) supaya
# gak nampilin data basi.
_ROWS_CACHE: dict = {"data": None, "ts": 0.0}
_ROWS_CACHE_TTL_SECONDS = 45


def _invalidate_rows_cache():
    _ROWS_CACHE["data"] = None
    _ROWS_CACHE["ts"] = 0.0


def get_all_rows(use_cache: bool = True) -> list[dict]:
    """Balikin semua transaksi sebagai list of dict (skip header).
    use_cache=False buat kondisi yang butuh data paling fresh (jarang perlu)."""
    if use_cache and _ROWS_CACHE["data"] is not None:
        if (_time.time() - _ROWS_CACHE["ts"]) < _ROWS_CACHE_TTL_SECONDS:
            return _ROWS_CACHE["data"]

    ws = get_worksheet()
    records = _retry(ws.get_all_records)  # otomatis pakai baris pertama sebagai header
    _ROWS_CACHE["data"] = records
    _ROWS_CACHE["ts"] = _time.time()
    return records


def get_transactions_in_range(start_date, end_date) -> list[dict]:
    """start_date & end_date: datetime.date, inclusive."""
    rows = get_all_rows()
    result = []
    for r in rows:
        try:
            tgl = datetime.strptime(str(r["Tanggal"]), "%Y-%m-%d").date()
        except (ValueError, KeyError):
            continue
        if start_date <= tgl <= end_date:
            result.append(r)
    return result

def find_transaction_by_params(user_id: int, keyword: str = None, nominal: int = None, date_str: str = None):
    """DRY-RUN: cari transaksi yang cocok TANPA menghapus apa pun.
    Balikin (row_number, row_dict) atau None. row_number = nomor baris asli di
    sheet (1-indexed, sudah termasuk offset header), dipakai nanti untuk
    verifikasi ulang sebelum benar-benar dieksekusi."""
    try:
        sheet = get_worksheet()
        all_rows = _retry(sheet.get_all_records)

        # Cari dari baris paling bawah (terbaru) ke atas
        for idx in range(len(all_rows) - 1, -1, -1):
            row = all_rows[idx]

            # Validasi kepemilikan user (pastikan kolom UserID cocok jika ada)
            row_user_id = str(row.get("UserID", ""))
            if row_user_id and row_user_id != str(user_id):
                continue

            match_count = 0
            total_criteria = 0

            # Cek parameter Nominal
            if nominal is not None:
                total_criteria += 1
                try:
                    if int(row.get("Nominal", 0)) == int(nominal):
                        match_count += 1
                except ValueError:
                    pass

            # Cek parameter Keyword Keterangan
            if keyword:
                total_criteria += 1
                ket = str(row.get("Keterangan", "")).lower()
                cat = str(row.get("Kategori", "")).lower()
                if keyword.lower() in ket or keyword.lower() in cat:
                    match_count += 1

            # Cek parameter Tanggal
            if date_str:
                total_criteria += 1
                if date_str in str(row.get("Tanggal", "")):
                    match_count += 1

            # Syarat: Minimal 2 parameter cocok, atau jika cuma 1 kriteria dan itu terpenuhi
            if (total_criteria >= 2 and match_count >= 2) or (total_criteria == 1 and match_count == 1):
                return idx + 2, row

        return None
    except Exception as e:
        print(f"Error mencari transaksi: {e}")
        return None


def execute_delete_row(row_number: int, expected_row: dict) -> bool:
    """Eksekusi hapus baris SETELAH dikonfirmasi user. Sebelum menghapus, cek
    ulang isi baris tsb masih sama seperti saat ditemukan (jaga-jaga kalau ada
    perubahan/perubahan urutan baris di antara waktu 'cari' dan 'konfirmasi').
    Balikin True kalau berhasil dihapus, False kalau data sudah berubah/gagal."""
    try:
        sheet = get_worksheet()
        current_row = _retry(sheet.row_values, row_number)
        if len(current_row) < 6:
            return False
        # Verifikasi Keterangan & Nominal masih sama dengan yang ditemukan tadi
        if (str(current_row[4]).strip().lstrip("'") != str(expected_row.get("Keterangan", "")).strip()
                or str(current_row[5]) != str(expected_row.get("Nominal", ""))):
            return False
        _retry(sheet.delete_rows, row_number)
        _invalidate_rows_cache()
        return True
    except Exception as e:
        print(f"Error menghapus transaksi (execute): {e}")
        return False

def find_transaction_for_update(user_id: int, old_keyword: str = None, old_nominal: int = None,
                                 new_kategori: str = None, new_keterangan: str = None, new_nominal=None):
    """DRY-RUN: cari transaksi yang cocok untuk diupdate TANPA menulis apa pun.
    Balikin dict berisi row_number dan nilai lama/baru buat ditampilkan sebagai
    konfirmasi ke user, atau None kalau tidak ketemu."""
    try:
        sheet = get_worksheet()
        all_rows = _retry(sheet.get_all_records)

        for idx in range(len(all_rows) - 1, -1, -1):
            row = all_rows[idx]

            row_user_id = str(row.get("UserID", ""))
            if row_user_id and row_user_id != str(user_id):
                continue

            match_count = 0
            total_criteria = 0

            if old_nominal is not None:
                total_criteria += 1
                try:
                    if int(row.get("Nominal", 0)) == int(old_nominal):
                        match_count += 1
                except ValueError:
                    pass

            if old_keyword:
                total_criteria += 1
                ket = str(row.get("Keterangan", "")).lower()
                cat = str(row.get("Kategori", "")).lower()
                if old_keyword.lower() in ket or old_keyword.lower() in cat:
                    match_count += 1

            if (total_criteria >= 2 and match_count >= 2) or (total_criteria == 1 and match_count == 1):
                row_number = idx + 2  # Baris sheet (header di 1)

                # ATURAN UTAMA: Jika user tidak menyebutkan keterangan baru,
                # WAJIB gunakan keterangan yang lama (agar tidak berubah-ubah sendiri).
                final_kategori = new_kategori if new_kategori else row.get("Kategori")
                final_keterangan = new_keterangan if new_keterangan else row.get("Keterangan")
                final_nominal = new_nominal if new_nominal is not None else row.get("Nominal")

                return {
                    "row_number": row_number,
                    "old_row": row,
                    "old_ket": row.get("Keterangan"),
                    "old_nom": row.get("Nominal"),
                    "new_ket": final_keterangan,
                    "new_nom": final_nominal,
                    "category": final_kategori,
                }

        return None
    except Exception as e:
        print(f"Error mencari transaksi untuk update: {e}")
        return None


def execute_update_row(row_number: int, expected_old_row: dict, category, keterangan, nominal) -> bool:
    """Eksekusi update SETELAH dikonfirmasi user. Verifikasi ulang baris masih
    sama seperti saat ditemukan sebelum benar-benar menulis perubahan."""
    try:
        sheet = get_worksheet()
        current_row = _retry(sheet.row_values, row_number)
        if len(current_row) < 6:
            return False
        if (str(current_row[4]).strip().lstrip("'") != str(expected_old_row.get("Keterangan", "")).strip()
                or str(current_row[5]) != str(expected_old_row.get("Nominal", ""))):
            return False

        _retry(sheet.update_cell, row_number, 4, sanitize_cell(category))
        _retry(sheet.update_cell, row_number, 5, sanitize_cell(keterangan))
        _retry(sheet.update_cell, row_number, 6, nominal)
        _invalidate_rows_cache()
        return True
    except Exception as e:
        print(f"Error updating transaction (execute): {e}")
        return False

def get_kategori_worksheet():
    client = get_client()
    sheet = _retry(client.open_by_key, config.GOOGLE_SHEET_ID)
    try:
        return _retry(sheet.worksheet, "Master_Kategori")
    except gspread.exceptions.WorksheetNotFound:
        ws = _retry(sheet.add_worksheet, title="Master_Kategori", rows="100", cols="1")
        _retry(ws.append_row, ["Nama Kategori"])
        defaults = [["Makan"], ["Transportasi"], ["Listrik/Internet/Pulsa"], ["Kebutuhan Anak"], ["Kesehatan"], ["Kontrakan"], ["Belanja"], ["Pemasukan"], ["Lain-lain"]]
        _retry(ws.append_rows, defaults)
        return ws

def get_all_kategori():
    """Mengambil semua daftar kategori untuk diumpankan ke AI."""
    try:
        ws = get_kategori_worksheet()
        # Ambil semua data di kolom A, lewati baris pertama (header)
        vals = _retry(ws.col_values, 1)[1:]
        return vals if vals else ["Lain-lain"]
    except Exception as e:
        print(f"Error ambil kategori: {e}")
        return ["Makan", "Lain-lain"] # Fallback kalau gagal

def add_kategori(nama_kategori):
    """Menambah kategori baru via chat."""
    try:
        ws = get_kategori_worksheet()
        kategori_list = _retry(ws.col_values, 1)
        # Cek kalau kategorinya udah ada biar gak dobel
        if nama_kategori.lower() in [k.lower() for k in kategori_list]:
            return f"Kategori '{nama_kategori}' udah ada di sistem bosku!"
        
        _retry(ws.append_row, [sanitize_cell(nama_kategori)])
        return f"Kategori '{nama_kategori}' berhasil ditambahkan! Mulai sekarang lu bisa nyatet pakai kategori ini."
    except Exception as e:
        return f"Gagal nambahin kategori: {e}"


def get_this_month_transactions() -> list[dict]:
    today = _now_wib().date()
    start = today.replace(day=1)
    return get_transactions_in_range(start, today)


def get_this_week_transactions() -> list[dict]:
    today = _now_wib().date()
    start = today - timedelta(days=today.weekday())  # Senin
    return get_transactions_in_range(start, today)


def get_today_transactions() -> list[dict]:
    today = _now_wib().date()
    return get_transactions_in_range(today, today)


def find_last_transaction(user_id: int):
    """DRY-RUN: cari transaksi terakhir milik user_id TANPA menghapus.
    Balikin (row_number, row_dict) atau None."""
    ws = get_worksheet()
    all_values = _retry(ws.get_all_values)  # termasuk header di index 0
    for row_idx in range(len(all_values) - 1, 0, -1):  # dari bawah, skip header (index 0)
        row = all_values[row_idx]
        if len(row) >= 7 and str(row[6]) == str(user_id):
            return row_idx + 1, dict(zip(HEADER, row))  # gspread 1-indexed row number
    return None

def _snapshot_transaksi_sheet() -> str | None:
    """Duplikasi tab Transaksi apa adanya sebagai backup SEBELUM bulk-update di
    fix_all_categories_in_sheets. Backup ini bersifat best-effort: kalau gagal
    dibuat, proses fix tetap lanjut (jangan sampai fitur rapi-rapi kategori
    terhalang gara-gara backup doang gagal) -- tapi nama tab backup dilaporkan
    balik ke user supaya dia tahu ke mana harus lihat/rollback manual kalau
    hasil auto-kategorisasinya salah nebak di tengah jalan."""
    try:
        ws = get_worksheet()
        client = get_client()
        sh = _retry(client.open_by_key, config.GOOGLE_SHEET_ID)
        ts = _now_wib().strftime("%Y%m%d_%H%M%S")
        backup_name = f"Backup_Transaksi_{ts}"[:100]
        _retry(sh.duplicate_sheet, source_sheet_id=ws.id, new_sheet_name=backup_name)
        return backup_name
    except Exception as e:
        print(f"Gagal membuat snapshot backup sebelum fix_all_categories: {e}")
        return None


def fix_all_categories_in_sheets(target_month=None):
    """Menyapu dan merapikan kategori serta tipe, dengan opsional filter berdasarkan
    bulan tertentu. Balikin (fixed_count, backup_sheet_name atau None)."""
    backup_name = None
    try:
        sheet = get_worksheet()
        rows = _retry(sheet.get_all_values)
        
        if len(rows) <= 1:
            return 0, None

        # Snapshot dulu sebelum nulis apa pun -- baris masih di-scan dari data
        # yang sudah dibaca di atas, jadi backup ini gak nambah round-trip lagi.
        backup_name = _snapshot_transaksi_sheet()
            
        valid_list = get_all_kategori()
        valid_categories = set(valid_list)
        valid_categories.update({"Pemasukan", "Lain-lain"})
        
        fixed_count = 0
        
        for idx in range(1, len(rows)):
            row = rows[idx]
            if len(row) < 6:
                continue
                
            row_number = idx + 1
            tanggal_str = row[1].strip()       # Kolom B (Tanggal, format: YYYY-MM-DD)
            current_tipe = row[2].strip()      # Kolom C (Tipe)
            current_cat = row[3].strip()       # Kolom D (Kategori)
            keterangan = row[4].lower()        # Kolom E (Keterangan)
            
            # Jika user meminta filter bulan tertentu, cek apakah tanggal baris ini cocok
            if target_month is not None:
                try:
                    # Ambil angka bulan dari string tanggal (misal "2026-08-05" -> bulan = 8)
                    parts = tanggal_str.split("-")
                    if len(parts) >= 2:
                        row_month = int(parts[1])
                        if row_month != int(target_month):
                            continue # Lewati baris jika bulannya tidak sesuai
                except ValueError:
                    pass # Kalau format tanggalnya berantakan, abaikan filter bulan dan tetap proses
            
            updated_in_row = False
            
            # 1. Perbaiki Kolom Tipe jika salah (misal terisi "Makan")
            if current_tipe.lower() not in ["pemasukan", "pengeluaran"]:
                if "gaji" in keterangan or "terima" in keterangan:
                    new_tipe = "Pemasukan"
                else:
                    new_tipe = "Pengeluaran"
                
                _retry(sheet.update_cell, row_number, 3, new_tipe)
                current_tipe = new_tipe
                updated_in_row = True

            # 2. Perbaiki Kolom Kategori jika belum sesuai/standar
            new_cat = None
            is_valid = any(current_cat.lower() == v.lower() for v in valid_categories)
            
            if not is_valid or len(current_cat) > 15 or "indomaret" in current_cat.lower() or current_cat.lower() == "tagihan":
                if current_tipe.lower() == "pemasukan":
                    new_cat = "Pemasukan"
                elif any(k in keterangan for k in ["makan", "makanan", "kopi", "nasgor", "mie", "kuaci", "ayam", "mcd", "kfc", "nasi", "bebek", "geprek", "alfamart", "indomart"]):
                    new_cat = "Makan"
                elif any(k in keterangan for k in ["listrik", "token", "pulsa", "wifi", "internet", "tagihan", "beli listrik"]):
                    new_cat = "Listrik/Internet/Pulsa"
                elif any(k in keterangan for k in ["bensin", "parkir", "gojek", "grab", "krl", "kereta"]):
                    new_cat = "Transportasi"
                elif any(k in keterangan for k in ["obat", "dokter", "vitamin", "rs", "klinik"]):
                    new_cat = "Kesehatan"
                elif any(k in keterangan for k in ["kos", "kontrakan", "sewa"]):
                    new_cat = "Kontrakan"
                elif any(k in keterangan for k in ["buku", "anak", "mainan", "pampers", "susu"]):
                    new_cat = "Kebutuhan Anak"
                elif any(k in keterangan for k in ["sembako", "belanja", "bulanan"]):
                    new_cat = "Belanja"
                else:
                    new_cat = "Lain-lain"
            elif current_cat.lower() in [v.lower() for v in valid_categories]:
                for v in valid_categories:
                    if current_cat.lower() == v.lower() and current_cat != v:
                        new_cat = v
                        break

            if new_cat and new_cat != current_cat:
                _retry(sheet.update_cell, row_number, 4, new_cat)
                updated_in_row = True

            if updated_in_row:
                fixed_count += 1

        if fixed_count:
            _invalidate_rows_cache()

        return fixed_count, backup_name
    except Exception as e:
        print(f"Error fixing sheets by month: {e}")
        return 0, backup_name

def append_transaction(tipe, kategori, keterangan, nominal, user_id, user_name):
    """Menambahkan transaksi baru ke sheet dan mengecek budget alert."""
    try:
        sheet = get_worksheet()
        now = _now_wib()
        timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
        tanggal = now.strftime("%Y-%m-%d")
        
        # --- OTOMATIS BIKIN HURUF DEPAN JADI KAPITAL & ANTI FORMULA INJECTION ---
        if keterangan:
            keterangan = str(keterangan).strip().capitalize()
        keterangan = sanitize_cell(keterangan)
        kategori = sanitize_cell(kategori)
        # -------------------------------------------------------------

        _retry(sheet.append_row, [timestamp, tanggal, tipe, kategori, keterangan, nominal, user_id, user_name])
        _invalidate_rows_cache()

        # --- LOGIKA BUDGET ALERT ---
        if tipe.lower() == "pengeluaran" and hasattr(config, 'BUDGET_BULANAN'):
            limit = config.BUDGET_BULANAN.get(kategori)
            if limit:
                # Ambil data transaksi bulan ini
                rows = get_this_month_transactions()
                total_kat = sum(int(r.get("Nominal", 0)) for r in rows if r.get("Tipe", "").lower() == "pengeluaran" and r.get("Kategori", "").lower() == kategori.lower())
                
                pct = total_kat / limit
                if pct >= 1:
                    return f"🚨 *WADUH! Budget {kategori} udah JEBOL bosku!* (Terpakai: Rp{total_kat:,} / Limit: Rp{limit:,})"
                elif pct >= getattr(config, 'WARNING_THRESHOLD', 0.8):
                    return f"⚠️ *Awas! Budget {kategori} udah menipis!* (Terpakai: Rp{total_kat:,} / Limit: Rp{limit:,})"
        return None
    except Exception as e:
        print(f"Error append transaction: {e}")
        return None

def get_budget_forecast():
    """Menghitung kecepatan pengeluaran harian dan memproyeksikan total di akhir bulan."""
    try:
        if not hasattr(config, 'BUDGET_BULANAN') or not config.BUDGET_BULANAN:
            return "Belum ada setting target budget."

        rows = get_this_month_transactions()
        now = _now_wib()
        current_day = now.day
        # Ambil total hari di bulan ini (misal: Agustus = 31 hari)
        _, total_days = calendar.monthrange(now.year, now.month)
        
        per_kategori = {}
        for r in rows:
            if r.get("Tipe", "").lower() == "pengeluaran":
                kat = r.get("Kategori", "Lain-lain")
                per_kategori[kat] = per_kategori.get(kat, 0) + int(r.get("Nominal", 0))

        forecast_lines = []
        for kat, limit in config.BUDGET_BULANAN.items():
            terpakai = per_kategori.get(kat, 0)
            
            # Hitung rata-rata pengeluaran per hari sejauh ini
            rata_harian = terpakai / max(current_day, 1) 
            
            # Proyeksi total pengeluaran jika gaya jajan ini dipertahankan sampai akhir bulan
            proyeksi_akhir_bulan = rata_harian * total_days
            
            status = "Aman"
            if proyeksi_akhir_bulan > limit:
                status = "BAKAL JEBOL"
            elif proyeksi_akhir_bulan > (limit * 0.8):
                status = "RAWAN"
                
            forecast_lines.append(
                f"- {kat}: Limit Rp{limit:,} | Terpakai Rp{terpakai:,} | "
                f"Proyeksi Akhir Bulan Rp{int(proyeksi_akhir_bulan):,} ({status})"
            )
        
        return "\n".join(forecast_lines)
    except Exception as e:
        print(f"Error nge-forecast budget: {e}")
        return "Gagal menghitung proyeksi."


def get_utang_worksheet():
    """Mengambil tab sheet khusus Utang."""
    client = get_client()
    sheet = _retry(client.open_by_key, config.GOOGLE_SHEET_ID)
    try:
        return _retry(sheet.worksheet, "Utang")
    except gspread.exceptions.WorksheetNotFound:
        ws = _retry(sheet.add_worksheet, title="Utang", rows="1000", cols="8")
        _retry(ws.append_row, ["Tanggal", "Tipe", "Nama Orang", "Total Hutang Awal", "Total Sisa Akhir", "Keterangan", "Status", "Tanggal Pelunasan"])
        return ws

def catat_utang(tipe, nama_orang, nominal, keterangan):
    """Mencatat utang/piutang baru ke sheet Utang."""
    try:
        ws = get_utang_worksheet()
        now = _now_wib()
        tanggal = now.strftime("%Y-%m-%d")
        
        if not _retry(ws.row_values, 1):
            _retry(ws.append_row, ["Tanggal", "Tipe", "Nama Orang", "Total Hutang Awal", "Total Sisa Akhir", "Keterangan", "Status", "Tanggal Pelunasan"])

        records = _retry(ws.get_all_records)
        
        # Cari apakah orang ini punya utang aktif dengan TIPE yang sama
        row_idx_to_update = None
        existing_row = None
        for idx, r in enumerate(records):
            if str(r.get("Status", "")).lower() != "lunas" and r.get("Nama Orang", "").lower() == nama_orang.lower() and r.get("Tipe", "").lower() == tipe.lower():
                row_idx_to_update = idx + 2  # +2 karena gspread 1-indexed dan +1 header
                existing_row = r
                break
        
        if row_idx_to_update:
            # === LOGIKA MERGE/GABUNG ===
            tgl_lama = str(existing_row.get("Tanggal", ""))
            # Tambahin tanggal pakai koma, tapi cek dulu biar gak dobel kalau di hari yang sama
            if tanggal not in tgl_lama:
                tgl_baru = f"{tgl_lama}, {tanggal}"
            else:
                tgl_baru = tgl_lama
                
            awal_lama = int(existing_row.get("Total Hutang Awal", 0))
            sisa_lama = int(existing_row.get("Total Sisa Akhir", 0))
            ket_lama = str(existing_row.get("Keterangan", ""))
            
            awal_baru = awal_lama + nominal
            sisa_baru = sisa_lama + nominal
            ket_gabungan = f"{ket_lama} & {sanitize_cell(keterangan)}"
            
            # Update Kolom: 1(Tanggal), 4(Awal), 5(Sisa), 6(Keterangan)
            _retry(ws.update_cell, row_idx_to_update, 1, tgl_baru)
            _retry(ws.update_cell, row_idx_to_update, 4, awal_baru)
            _retry(ws.update_cell, row_idx_to_update, 5, sisa_baru)
            _retry(ws.update_cell, row_idx_to_update, 6, ket_gabungan)
            
            return f"Utang tambahan {nama_orang} berhasil digabung ke nota lama!\nTotal Hutang Awal: Rp{awal_baru:,} | Sisa Akhir: Rp{sisa_baru:,}"
        else:
            # === BIKIN BARIS BARU KALAU BELUM ADA ===
            # Masukkan nominal ke kolom "Total Hutang Awal" dan "Total Sisa Akhir"
            _retry(ws.append_row, [tanggal, tipe, sanitize_cell(nama_orang), nominal, nominal, sanitize_cell(keterangan), "Belum Lunas", ""])
            if tipe.lower() == "utang":
                return f"Catatan kamu berutang ke {nama_orang} sebesar Rp{nominal:,} berhasil disimpan!"
            else:
                return f"Catatan {nama_orang} ngutang ke kamu (Piutang) sebesar Rp{nominal:,} berhasil disimpan!"
    except Exception as e:
        print(f"Error catat utang: {e}")
        return f"Gagal mencatat utang ke Google Sheets. Error: {str(e)}"

def cek_utang():
    """Membaca daftar utang/piutang yang belum lunas."""
    try:
        ws = get_utang_worksheet()
        records = _retry(ws.get_all_records)
        aktif = [r for r in records if str(r.get("Status", "")).lower() != "lunas"]
        
        if not aktif:
            return "Wah, bersih bosku! Gak ada utang atau piutang yang nyangkut."
        
        hasil = ["📜 *Daftar Utang & Piutang Aktif:*"]
        for r in aktif:
            hasil.append(f"- {r['Tipe']} | {r['Nama Orang']} : Sisa Rp{int(r.get('Total Sisa Akhir', 0)):,} (Awal: Rp{int(r.get('Total Hutang Awal', 0)):,})")
        return "\n".join(hasil)
    except Exception as e:
        return f"Gagal ngecek utang: {e}"

def find_utang_by_name(nama_orang: str, only_belum_lunas: bool = True):
    """DRY-RUN: cari SEMUA baris utang yang namanya cocok (substring, case-insensitive)
    TANPA mengubah apa pun. Balikin list of (row_number, row_dict).

    Sengaja balikin SEMUA match, bukan cuma yang pertama ketemu -- pemanggil WAJIB
    cek: kalau hasilnya >1, jangan asal ambil salah satu, tapi minta user
    memperjelas nama (mis. 'Budi' vs 'Budi Santoso' vs 'Budi Kecil') supaya
    catatan utang orang yang salah gak ketuker/kehapus."""
    try:
        ws = get_utang_worksheet()
        records = _retry(ws.get_all_records)
        matches = []
        for idx, r in enumerate(records):
            if only_belum_lunas and str(r.get("Status", "")).lower() == "lunas":
                continue
            if nama_orang.lower() in str(r.get("Nama Orang", "")).lower():
                matches.append((idx + 2, r))
        return matches
    except Exception as e:
        print(f"Error mencari utang: {e}")
        return []


def execute_bayar_utang(row_number: int, expected_row: dict, nominal_bayar: int) -> tuple[bool, str]:
    """Eksekusi bayar/cicil utang SETELAH user konfirmasi. Verifikasi ulang baris
    masih sama (Nama Orang & Nominal) seperti saat dry-run, sebelum benar-benar
    menulis -- pola sama kayak execute_delete_row/execute_update_row di tabel
    Transaksi, biar aman dari race condition antara waktu cari & konfirmasi."""
    try:
        ws = get_utang_worksheet()
        current = _retry(ws.row_values, row_number)
        if len(current) < 7:
            return False, "Baris sudah tidak valid, coba ulangi permintaannya ya."
            
        # Verifikasi menggunakan Total Sisa Akhir (Kolom ke-5 / indeks 4)
        if (str(current[2]).strip() != str(expected_row.get("Nama Orang", "")).strip()
                or str(current[4]) != str(expected_row.get("Total Sisa Akhir", ""))):
            return False, "Data sudah berubah sejak dicek terakhir kali. Coba ulangi permintaannya ya."

        sisa_utang = int(expected_row.get("Total Sisa Akhir", 0))
        nama_orang = expected_row.get("Nama Orang", "")

        if nominal_bayar >= sisa_utang:
            tanggal_lunas = _now_wib().strftime("%Y-%m-%d")
            _retry(ws.update_cell, row_number, 5, 0)  # Total Sisa Akhir jadi 0
            _retry(ws.update_cell, row_number, 7, "Lunas") 
            _retry(ws.update_cell, row_number, 8, tanggal_lunas) 
            return True, f"Mantap! Utang/Piutang atas nama {nama_orang} udah LUNAS! (Sisa Rp0)"
        else:
            sisa_baru = sisa_utang - nominal_bayar
            _retry(ws.update_cell, row_number, 5, sisa_baru) # Update Total Sisa Akhir
            return True, f"Cicilan Rp{nominal_bayar:,} untuk {nama_orang} berhasil dicatat. Sisa akhirnya sekarang: Rp{sisa_baru:,}"
    except Exception as e:
        return False, f"Gagal update utang: {e}"


def execute_hapus_utang(row_number: int, expected_row: dict) -> bool:
    """Eksekusi hapus baris utang SETELAH user konfirmasi. Verifikasi ulang isi
    baris dulu sebelum menghapus."""
    try:
        ws = get_utang_worksheet()
        current = _retry(ws.row_values, row_number)
        if len(current) < 7:
            return False
        # Verifikasi pakai Total Sisa Akhir
        if (str(current[2]).strip() != str(expected_row.get("Nama Orang", "")).strip()
                or str(current[4]) != str(expected_row.get("Total Sisa Akhir", ""))):
            return False
        _retry(ws.delete_rows, row_number)
        return True
    except Exception as e:
        return False

def get_celengan_worksheet():
    client = get_client()
    sheet = _retry(client.open_by_key, config.GOOGLE_SHEET_ID)
    try:
        return _retry(sheet.worksheet, "Celengan")
    except gspread.exceptions.WorksheetNotFound:
        ws = _retry(sheet.add_worksheet, title="Celengan", rows="1000", cols="4")
        _retry(ws.append_row, ["Tanggal", "Nama Impian", "Nominal", "Keterangan"])
        return ws

def tarik_celengan(nama_impian, nominal, keterangan):
    """Menarik dana dari celengan (dimasukkan sebagai nilai minus)."""
    # Kita panggil fungsi catat_celengan yang lama, tapi nominalnya kita jadikan minus
    return catat_celengan(nama_impian, -abs(nominal), keterangan)

def catat_celengan(nama_impian, nominal, keterangan):
    try:
        ws = get_celengan_worksheet()
        now = _now_wib()
        tanggal = now.strftime("%Y-%m-%d")
        
        if not _retry(ws.row_values, 1):
            _retry(ws.append_row, ["Tanggal", "Nama Impian", "Nominal", "Keterangan"])

        _retry(ws.append_row, [tanggal, sanitize_cell(nama_impian), nominal, sanitize_cell(keterangan)])
        return f"Duit Rp{nominal:,} berhasil masuk ke celengan '{nama_impian}'!"
    except Exception as e:
        return f"Gagal nabung ke celengan: {e}"

def rekap_celengan():
    """Ngitung total per impian secara akurat."""
    try:
        ws = get_celengan_worksheet()
        records = _retry(ws.get_all_records)
        if not records:
            return "Belum ada catatan celengan sama sekali."
            
        rekap = {}
        for r in records:
            impian = str(r.get("Nama Impian", "Tanpa Nama")).strip()
            if not impian:
                continue
            try:
                # Bersihin format angka jaga-jaga kalau ada titik/koma
                nom_raw = str(r.get("Nominal", 0)).replace(".", "").replace(",", "").replace("Rp", "").strip()
                nom = int(nom_raw)
                rekap[impian] = rekap.get(impian, 0) + nom
            except ValueError:
                continue
                
        if not rekap:
            return "Belum ada catatan celengan yang aktif."
            
        hasil = ["🐷 *Progress Celengan Impian:*"]
        for impian, total in rekap.items():
            hasil.append(f"🎯 {impian}: Rp{total:,}")
        return "\n".join(hasil)
    except Exception as e:
        print(f"Error narik rekap celengan: {e}")
        return "Gagal narik rekap celengan."

def find_celengan_last_entry(nama_impian: str):
    """DRY-RUN: cari transaksi TERAKHIR (baris paling bawah) yang namanya cocok
    dengan nama_impian, TANPA menghapus apa pun. Balikin (row_number, row_dict)
    atau None."""
    try:
        ws = get_celengan_worksheet()
        records = _retry(ws.get_all_records)
        for idx in range(len(records) - 1, -1, -1):
            if nama_impian.lower() in str(records[idx].get("Nama Impian", "")).lower():
                return idx + 2, records[idx]
        return None
    except Exception as e:
        print(f"Error mencari celengan: {e}")
        return None


def execute_hapus_celengan(row_number: int, expected_row: dict) -> bool:
    """Eksekusi hapus baris celengan SETELAH user konfirmasi. Verifikasi ulang
    isi baris (Nama Impian & Nominal) masih sama seperti saat dry-run."""
    try:
        ws = get_celengan_worksheet()
        current = _retry(ws.row_values, row_number)
        if len(current) < 3:
            return False
        if (str(current[1]).strip() != str(expected_row.get("Nama Impian", "")).strip()
                or str(current[2]) != str(expected_row.get("Nominal", ""))):
            return False
        _retry(ws.delete_rows, row_number)
        return True
    except Exception as e:
        print(f"Error menghapus celengan (execute): {e}")
        return False