# Bot Telegram Pencatat Pengeluaran

Bot keuangan keluarga di Telegram yang ngerti bahasa sehari-hari. Cukup ngobrol biasa (teks, foto struk, atau voice note), bot bakal paham maksudnya lewat Gemini AI, lalu nyatet/ngambil datanya di Google Sheets.

## Fitur

- **Catat transaksi pakai bahasa bebas** — nggak perlu format kaku, tinggal ketik/ngomong kayak ke orang: `50000 makan siang`, `abis beli bensin 50rb`, atau kirim foto struk/voice note
- **Kategori otomatis** — Gemini milih kategori paling cocok dari daftar kategori yang ada di sheet (bisa nambah kategori baru langsung lewat chat)
- **Edit & hapus transaksi pakai bahasa natural** — `"hapus transaksi kopi kemarin"`, `"ubah nominal bensin jadi 60rb"`; sebelum data beneran berubah/kehapus, bot selalu tampilkan ringkasan dan minta konfirmasi tombol Ya/Batal dulu
- **Catat dari foto struk/nota** — dikirim ke Gemini (vision), langsung dijumlah totalnya jadi satu transaksi
- **Catat dari voice note** — ditranskrip pakai Whisper (jalan lokal, self-hosted) dulu, baru diproses AI
- **Rekap & grafik** — `/rekap` atau minta lewat chat (`"bulan ini pengeluaran kita boros di mana?"`); bisa filter per bulan atau per user (punya sendiri vs pasangan), hasilnya grafik batang per kategori
- **Progress budget bulanan** — `/budget`, plus proyeksi otomatis ("bakal jebol?") berdasarkan pace pengeluaran sejauh bulan berjalan, dengan peringatan/roasting ringan dari AI kalau ada kategori yang rawan
- **Buku utang/piutang** — catat pinjam/minjemin uang, cicil/bayar, cek sisa, sampai hapus catatan; semua lewat chat natural, aksi yang mengubah data tetap minta konfirmasi
- **Celengan/tabungan impian** — nabung, tarik dana, cek progress per "impian" (misal nabung buat liburan)
- **Kirim reminder ke pasangan** lewat chat, misalnya `"ingetin istri gw buat nyatet belanjaan"`
- **Rapikan kategori lama secara massal** kalau ada transaksi lama yang kategorinya berantakan/nggak sesuai standar (otomatis bikin backup sebelum diubah)
- **`/export`** — download CSV laporan bulanan
- Reminder harian jam tertentu (default 21:00) buat inget nyatet, plus reminder tagihan rutin tiap tanggal 25
- Private khusus user yang diizinkan (kamu + pasangan misalnya) — bot menolak diproses kalau ditambahkan ke grup

## Struktur file

```
telegram-expense-bot/
├── bot.py              # entry point, semua command, handler, dan "otak" AI (Gemini)
├── sheets.py           # baca/tulis ke Google Sheets (transaksi, kategori, utang, celengan)
├── media.py            # transkrip voice note (Whisper)
├── config.py           # baca konfigurasi dari .env
├── requirements.txt
└── .env.example        # template config, copy jadi .env
```

## Setup

### 1. Bikin bot Telegram

1. Chat **@BotFather** di Telegram
2. Kirim `/newbot`, ikutin instruksinya (kasih nama & username)
3. BotFather kasih **token**, simpen buat langkah nanti

### 2. Setup Google Cloud (buat akses Google Sheets)

1. Buka [console.cloud.google.com](https://console.cloud.google.com), bikin project baru (atau pakai yang ada)
2. Di **APIs & Services > Library**, enable dua API ini:
   - **Google Sheets API**
   - **Google Drive API**
3. Di **APIs & Services > Credentials**, klik **Create Credentials > Service Account**
   - Kasih nama bebas (misal `expense-bot`)
   - Skip permission/role, langsung Done
4. Klik service account yang baru dibuat > tab **Keys** > **Add Key > Create new key** > pilih **JSON**
5. File JSON ke-download, rename jadi `credentials.json`, taro di folder `telegram-expense-bot/`
6. Catat **email service account**-nya (bentuknya kayak `expense-bot@nama-project.iam.gserviceaccount.com`), keliatan di file JSON itu atau di halaman service account

### 3. Bikin Google Sheet

1. Bikin spreadsheet baru di Google Sheets (kosongan aja, sheet/tab-nya bakal dibuat otomatis sama bot — termasuk `Transaksi`, `Master_Kategori`, buku utang, dan celengan)
2. Klik **Share**, tempel email service account dari langkah sebelumnya, kasih akses **Editor**
3. Ambil **Sheet ID** dari URL: `https://docs.google.com/spreadsheets/d/SHEET_ID_DI_SINI/edit`

### 4. Bikin API Key Gemini (buat "otak" AI-nya)

1. Buka [aistudio.google.com](https://aistudio.google.com), bikin API key
2. Copy API key-nya, ini yang dipakai buat `GEMINI_API_KEY` di `.env`

> Ini bukan fitur opsional — semua pemrosesan teks bebas, foto struk, dan voice note lewat Gemini, jadi key ini wajib diisi.

### 5. Cari Telegram user ID kamu

1. Chat **@userinfobot** di Telegram, dia bakal balesin user ID kamu
2. Kalau mau pasangan lo juga bisa pakai, minta dia chat bot itu juga buat dapetin ID-nya

### 6. Setup transkrip voice note - Whisper

Whisper jalan lokal di server (gratis, gak butuh API key), tapi butuh `ffmpeg`:

```bash
# Ubuntu/Debian
sudo apt install ffmpeg

# Mac
brew install ffmpeg
```

Library-nya (`openai-whisper`) udah ada di `requirements.txt`. Model bakal ke-download otomatis pas pertama kali ada voice note masuk (butuh koneksi internet sekali itu aja). Model default `base` - kalau butuh akurasi lebih buat Bahasa Indonesia, ganti `WHISPER_MODEL` di `.env` jadi `small` atau `medium` (lebih berat & lebih lambat, butuh RAM lebih besar).

> Kalau server-nya spek kecil (misal free tier Railway/Render), pertimbangin tetep pakai `base`.

### 7. Konfigurasi

```bash
cd telegram-expense-bot
cp .env.example .env
```

Isi `.env`:

```
TELEGRAM_BOT_TOKEN=token_dari_botfather
GOOGLE_SHEET_ID=sheet_id_dari_url
GOOGLE_CREDS_FILE=credentials.json
GEMINI_API_KEY=api_key_dari_ai_studio
ALLOWED_USER_IDS=123456789,987654321
REMINDER_HOUR=21
REMINDER_MINUTE=0
WHISPER_MODEL=base
RATE_LIMIT_MAX_REQUESTS=8
RATE_LIMIT_WINDOW_SECONDS=60
```

`RATE_LIMIT_MAX_REQUESTS` dan `RATE_LIMIT_WINDOW_SECONDS` membatasi berapa kali per user boleh kirim pesan/foto/voice note (yang manggil Gemini/Whisper) dalam satu jendela waktu — jaga-jaga kalau akun kebajak atau iseng spam, biar biaya API dan CPU Whisper nggak jebol. Command baca-data ringan (`/rekap`, `/budget`, `/export`) nggak kena limit ini.

### 8. Install & jalanin

```bash
pip install -r requirements.txt
python bot.py
```

Kalau muncul log `Bot Jalan...` tanpa error, buka Telegram, chat bot-nya, kirim `/start`.

## Jalanin 24/7 (biar gak harus laptop nyala terus)

Paling gampang pakai **Railway** atau **Render** (ada free tier):

1. Push folder ini ke repo GitHub (jangan commit `.env` dan `credentials.json` - taro di `.gitignore`)
2. Railway/Render: connect ke repo, set environment variables sesuai isi `.env` (isi `GOOGLE_CREDS_FILE` sebagai file, atau alternatifnya paste isi JSON credentials sebagai env var lalu ubah `sheets.py` dikit buat baca dari env - kalau butuh ini, bilang aja nanti gw bantu sesuaikan)
3. Start command: `python bot.py`

## Kustomisasi

- **Ubah budget bulanan per kategori**: edit dict `BUDGET_BULANAN` di `config.py`
- **Ubah tagihan rutin (buat reminder tanggal 25)**: edit dict `TAGIHAN_RUTIN` di `config.py`
- **Nambah/ubah kategori**: langsung lewat chat ke bot (`"tambah kategori Hiburan"`), otomatis tersimpan di tab `Master_Kategori` dan kepakai di kategorisasi AI berikutnya
- **Ubah kepribadian/aturan AI**: edit fungsi `get_system_prompt()` di `bot.py`

## Contoh pemakaian

```
Kamu: abis beli bensin 50rb
Bot: Siap! ⛽
     ✅ Otomatis Tercatat: Pengeluaran Rp50.000 (Transportasi - bensin)

Kamu: [kirim foto struk belanja]
Bot: Noted, belanja bulanan ya~
     ✅ Otomatis Tercatat: Pengeluaran Rp47.500 (Belanja - INDOMARET)

Kamu: [kirim voice note "50 ribu buat parkir"]
Bot: 🎙️ Transkrip: 50 ribu buat parkir
     ✅ Otomatis Tercatat: Pengeluaran Rp50.000 (Transportasi - parkir)

Kamu: hapus transaksi kopi kemarin
Bot: ⚠️ Yakin mau hapus transaksi ini?
     Pengeluaran Rp25.000 - kopi (Makan)
     [✅ Ya, lanjutkan] [❌ Batal]

Kamu: gw ngutang ke Budi 200rb buat modal usaha
Bot: 📝 Buku Utang Update:
     Dicatat: Utang ke Budi Rp200.000 (modal usaha)

Kamu: gw cicil utang ke Budi 50rb
Bot: ⚠️ Yakin mau bayar/cicil utang ini?
     Utang - Budi: Rp200.000
     Pembayaran: Rp50.000
     [✅ Ya, lanjutkan] [❌ Batal]

Kamu: bulan ini pengeluaran kita boros di mana?
Bot: [ringkasan dari AI] + [grafik batang per kategori]

Kamu: /budget
Bot: 💰 Progress Budget Bulan Ini
     🟢 Kontrakan: Rp2.500.000 / Rp2.500.000 (100%)
     🟡 Makan: Rp2.100.000 / Rp2.500.000 (84%)
     🟢 Transportasi: Rp150.000 / Rp500.000 (30%)
     ...

Kamu: /export
Bot: 📁 Laporan keuangan lengkap bulanan siap diunduh. (file CSV)
```

## Catatan keamanan

- Bot hanya merespons di chat privat (bukan grup) dan hanya untuk `ALLOWED_USER_IDS` yang terdaftar.
- Aksi yang mengubah/menghapus data (hapus/update transaksi, bayar/hapus utang, hapus celengan) **selalu** minta konfirmasi tombol dulu sebelum benar-benar dieksekusi — jadi kalau AI salah paham atau ada teks aneh di struk/voice note, data nggak langsung berubah tanpa sepengetahuan kamu.
- Semua teks bebas yang ditulis ke Google Sheets (keterangan, nama, dll) disanitasi dulu buat mencegah formula injection kalau file dibuka di Excel/Sheets.