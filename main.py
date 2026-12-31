import asyncio
import hashlib
import html
import json
import logging
import os
import pickle
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import gspread
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    ApplicationBuilder,
    BaseUpdateProcessor,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PicklePersistence,
    filters,
)

# =========================
# LOGGING
# =========================
logging.basicConfig(level=logging.INFO)
# PENTING: httpx mencatat URL lengkap yang berisi token bot. Jangan dihapus.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# =========================
# ENV
# =========================
def env_wajib(nama):
    nilai = (os.getenv(nama) or "").strip()
    if not nilai:
        sys.exit(f"Variabel {nama} belum diisi di Railway (tab Variables).")
    return nilai


BOT_TOKEN = env_wajib("BOT_TOKEN")
ADMIN_GROUP_ID = int(env_wajib("ADMIN_GROUP_ID"))
SPREADSHEET_ID = env_wajib("SPREADSHEET_ID")

WITA = timezone(timedelta(hours=8))
BATAS_TEKS = 3500          # batas Telegram 4096, disisakan untuk judul pesan
UMUR_SESI = 24 * 3600      # sesi klien dihapus setelah 24 jam tidak aktif
TIKET_PER_HALAMAN = 8

KECAMATAN = ["Paringin", "Paringin Selatan", "Awayan", "Batu Mandi",
             "Lampihong", "Juai", "Halong", "Luar Wilayah"]

# Cadangan bila sheet "Pertanyaan_Risiko" kosong atau tidak bisa dibaca.
PERTANYAAN_RISIKO = [
    "Apakah pian beisi pasangan seksual labih dari saikung atau baganti-ganti?",
    "Apakah pian suah malakuakan hubungan seksual berisiko (misalnya bahurupan pasangan, "
    "baganti-ganti atau lawan orang nang kada tahu riwayatnya) kada mamakai kondom "
    "dalam 6 bulan terakhir?",
    "Apakah pian suah mamakai jarum suntik basamaan lawan orang lain atau pian Nakes "
    "yang suah kada sengaja tertusuk jarum bekas pasien?",
    "Apakah pian atau pasangan pian tamasuk kelompok berisiko tinggi – nangkaya: "
    "Pengguna Narkoba suntik, Penjaja Seks, Lelaki Seks lawan Lelaki (LSL), "
    "atau warga binaan sosial (tahanan)?",
    "Apakah pian pernah didiagnosis penyakit Infeksi menular seksual (IMS) kaya "
    "Sifilis, Gonore, atawa Klamidia?",
    "Apakah pian pernah menerima transfusi darah atawa produk darah dari orang yang "
    "kada dikatahui riwayat HIV nya?",
    "Apakah pian pernah ditato atawa ditindik lawan alat nang kada dijamin steril?",
]


def waktu_wita():
    return datetime.now(WITA).strftime("%Y-%m-%d %H:%M:%S")


def esc(nilai):
    """Amankan teks dari pengguna/sheet agar format pesan tidak rusak."""
    return html.escape(str(nilai), quote=False)


def potong(teks, batas=BATAS_TEKS):
    teks = str(teks)
    if len(teks) <= batas:
        return teks
    return teks[:batas] + "\n… (lengkapnya ada di spreadsheet)"


def pecah(teks, batas=BATAS_TEKS):
    return [teks[i:i + batas] for i in range(0, len(teks), batas)] or [""]


def kolom(row, i):
    return str(row[i]).strip() if len(row) > i else ""


def is_admin_group(update: Update):
    return bool(update.effective_chat and update.effective_chat.id == ADMIN_GROUP_ID)


# =========================
# GOOGLE SHEETS
# =========================
# Kolom sheet "Konsultasi":
# A Waktu | B Alias | C Usia | D Pertanyaan | E Balasan | F Kode | G Admin
# H Alamat | I Status | J Dikunci oleh | K ID pengguna
K_ALIAS, K_USIA, K_TANYA, K_KODE, K_ALAMAT, K_STATUS, K_LOCK, K_USER = 1, 2, 3, 5, 7, 8, 9, 10

_ws_cache = {}
_sheet_lock = asyncio.Lock()
_tiket_lock = asyncio.Lock()


def _buka_ws(nama):
    if nama not in _ws_cache:
        creds = json.loads(os.environ["GOOGLE_CREDENTIALS"])
        client = gspread.service_account_from_dict(creds)
        client.set_timeout(20)
        _ws_cache[nama] = client.open_by_key(SPREADSHEET_ID).worksheet(nama)
    return _ws_cache[nama]


async def sheet(nama, fungsi):
    """Jalankan fungsi(worksheet) di thread terpisah supaya bot tidak tersendat.
    Bila gagal, koneksi dibuka ulang pada pemanggilan berikutnya."""
    def kerja():
        return fungsi(_buka_ws(nama))

    async with _sheet_lock:
        try:
            return await asyncio.to_thread(kerja)
        except Exception:
            _ws_cache.pop(nama, None)
            raise


async def cari_tiket(kode):
    """Kembalikan (nomor_baris, isi_baris), atau (None, None) bila tidak ada."""
    rows = await sheet("Konsultasi", lambda ws: ws.get_all_values())
    for nomor, row in enumerate(rows[1:], start=2):
        if kolom(row, K_KODE) == kode:
            return nomor, row
    return None, None


# =========================
# MENU
# =========================
def tombol_kembali():
    return [InlineKeyboardButton("⬅️ Kembali", callback_data="kembali_menu")]


def menu_utama_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("ℹ️ Panduan Layanan", callback_data="panduan")],
        [InlineKeyboardButton("📋 Tatakunan Umum", callback_data="tatakunan_umum")],
        [InlineKeyboardButton("📋 Cek Risiko HIV", callback_data="cek_risiko")],
        [InlineKeyboardButton("📨 Kirim Tatakunan", callback_data="kirim_tatakunan")],
        [InlineKeyboardButton("💬 Chat dengan Admin", callback_data="chat_admin_info")],
        [InlineKeyboardButton("📚 Media Edukasi", callback_data="media_edukasi")],
    ])


def kecamatan_keyboard():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(k, callback_data=f"alamat_{k}")] for k in KECAMATAN]
    )


def identitas_lengkap(ud):
    return bool(ud.get("alias") and ud.get("usia") and ud.get("alamat"))


def mulai_ulang(ud):
    ud.clear()
    ud["mode"] = "input_alias"
    ud["ts"] = time.time()


# =========================
# DATA DINAMIS
# =========================
async def get_faq_pages():
    """FAQ dipecah menjadi beberapa pesan bila terlalu panjang."""
    try:
        records = await sheet("FAQ", lambda ws: ws.get_all_records())
        if not records:
            return ["Data FAQ kosong."]
        pages, isi, panjang = [], "📑 <b>Tatakunan Umum (FAQ)</b>\n\n", 0
        for r in records:
            tanya, jawab = str(r["Pertanyaan"]), str(r["Jawaban"])[:BATAS_TEKS - 300]
            ukuran = len(tanya) + len(jawab) + 10
            if panjang and panjang + ukuran > BATAS_TEKS:
                pages.append(isi)
                isi, panjang = "", 0
            isi += f"❓ <b>{esc(tanya)}</b>\n<i>{esc(jawab)}</i>\n\n"
            panjang += ukuran
        return pages + [isi]
    except Exception:
        logger.exception("Gagal mengambil FAQ")
        return ["⚠️ Gagal mengambil FAQ. Silakan coba lagi nanti."]


async def get_admin_markup(alias, usia):
    try:
        records = await sheet("Admin", lambda ws: ws.get_all_records())
        pesan = quote(f"Halo, saya {alias} ({usia} tahun) ingin konsultasi HIV.")
        keyboard = []
        for r in records:
            if str(r["Status"]).strip().lower() != "aktif":
                continue
            kontak = str(r["Kontak"]).strip().lstrip("@+")
            situs = "t.me" if str(r["Tipe"]).strip() == "Telegram" else "wa.me"
            keyboard.append([InlineKeyboardButton(
                f"📱 {r['Nama']} ({r['Tipe']})", url=f"https://{situs}/{kontak}?text={pesan}"
            )])
        if not keyboard:
            return None
        return InlineKeyboardMarkup(keyboard + [tombol_kembali()])
    except Exception:
        logger.exception("Gagal mengambil daftar admin")
        return None


async def get_risk_questions():
    try:
        records = await sheet("Pertanyaan_Risiko", lambda ws: ws.get_all_records())
        daftar = [str(r["Pertanyaan"]).strip() for r in records if str(r["Pertanyaan"]).strip()]
        if daftar:
            return daftar
    except Exception:
        logger.exception("Gagal mengambil pertanyaan risiko, memakai daftar cadangan")
    return list(PERTANYAAN_RISIKO)


async def get_media_edukasi():
    kembali = InlineKeyboardMarkup([tombol_kembali()])
    try:
        records = await sheet("Media_Edukasi", lambda ws: ws.get_all_records())
        teks, panjang, keyboard = "📚 <b>Media Edukasi HIV</b>\n\n", 0, []
        for r in records:
            if str(r.get("Status", "")).strip().lower() != "aktif":
                continue
            judul, desk = str(r["Judul"]), str(r["Deskripsi"])
            if panjang + len(judul) + len(desk) < BATAS_TEKS:
                teks += f"📄 <b>{esc(judul)}</b>\n<i>{esc(desk)}</i>\n\n"
                panjang += len(judul) + len(desk) + 10
            keyboard.append([InlineKeyboardButton(f"🔗 {judul}", url=str(r["Link"]).strip())])
        if not keyboard:
            return "Data Media Edukasi kosong.", kembali
        return teks, InlineKeyboardMarkup(keyboard + [tombol_kembali()])
    except Exception:
        logger.exception("Gagal mengambil media edukasi")
        return "⚠️ Gagal mengambil media. Silakan coba lagi nanti.", kembali


# =========================
# START
# =========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mulai_ulang(context.user_data)
    await update.message.reply_text(
        "👋 <b>Salamat Datang di TemanHIV</b>\n"
        "<i>Layanan Konsultasi HIV oleh KPAD Kabupaten</i>\n\n"
        "TemanHIV membantu pian memperoleh informasi HIV secara aman, rahasia, dan terpercaya.\n\n"
        "Pian dapat menggunakan nama samaran.\n\n"
        "Silakan tulis nama samaran pian untuk memulai:",
        parse_mode=ParseMode.HTML,
    )


# =========================
# PESAN KLIEN
# =========================
async def handle_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ud = context.user_data
    ud["ts"] = time.time()
    mode = ud.get("mode")
    text = update.message.text.strip()

    if mode == "input_alias":
        if not text or len(text) > 50:
            await update.message.reply_text("Nama samaran maksimal 50 huruf. Silakan tulis kembali:")
            return
        ud["alias"] = text
        ud["mode"] = "pilih_alamat"
        await update.message.reply_text(
            f"Halo <b>{esc(text)}</b>, pilih kecamatan pian:",
            reply_markup=kecamatan_keyboard(),
            parse_mode=ParseMode.HTML,
        )

    elif mode == "pilih_alamat":
        await update.message.reply_text(
            "Silakan pilih kecamatan pian lewat tombol berikut:",
            reply_markup=kecamatan_keyboard(),
        )

    elif mode == "input_usia" and ud.get("alias"):
        if not (text.isascii() and text.isdigit() and 1 <= int(text[:4]) <= 120):
            await update.message.reply_text("Usia harus angka, misalnya: 25")
            return
        ud["usia"] = text
        ud["mode"] = None
        await update.message.reply_text(
            f"Data tersimpan!\n👤 {ud['alias']}\n🎂 {text} tahun",
            reply_markup=menu_utama_keyboard(),
        )

    elif mode == "kirim_tatakunan" and identitas_lengkap(ud):
        await proses_tatakunan(update, context, text)

    elif identitas_lengkap(ud):
        await update.message.reply_text(
            "ℹ️ Pesan pian barusan BELUM terkirim ke admin.\n\n"
            "Untuk bertanya, tekan 📨 Kirim Tatakunan dahulu, lalu tulis pertanyaan pian.",
            reply_markup=menu_utama_keyboard(),
        )

    else:
        mulai_ulang(ud)
        await update.message.reply_text(
            "⚠️ Sesi pian telah berakhir, jadi pesan pian barusan BELUM terkirim ke admin.\n\n"
            "Pesan itu masih ada di chat ini dan bisa disalin nanti.\n\n"
            "Silakan isi kembali nama samaran pian:"
        )


async def proses_tatakunan(update, context, text):
    ud = context.user_data
    alias, usia, alamat = ud["alias"], ud["usia"], ud["alamat"]
    user_id = str(update.effective_user.id)
    waktu = waktu_wita()

    # Simpan ke spreadsheet DAHULU, supaya klien tidak menerima "terkirim" palsu.
    try:
        async with _tiket_lock:
            rows = await sheet("Konsultasi", lambda ws: ws.get_all_values())
            lama = next(
                ((n, r) for n, r in enumerate(rows[1:], start=2)
                 if kolom(r, K_USER) == user_id and kolom(r, K_STATUS) == "Pending"),
                None,
            )
            if lama:
                nomor, row = lama
                kode = kolom(row, K_KODE)
                isi_baru = f"{row[K_TANYA]}\n\n+ ({waktu}) {text}"
                await sheet("Konsultasi", lambda ws: ws.update(
                    range_name=f"D{nomor}", values=[[isi_baru]]))
            else:
                kode = f"K{int(time.time())}{random.randint(10, 99)}"
                baris = [waktu, alias, usia, text, "", kode, "", alamat, "Pending", "", user_id]
                await sheet("Konsultasi", lambda ws: ws.append_row(baris))
    except Exception:
        logger.exception("Gagal menyimpan tatakunan")
        # Mode tidak diubah: klien cukup mengirim ulang pesannya.
        await update.message.reply_text(
            "⚠️ Maaf, sistem sedang gangguan dan pertanyaan pian BELUM terkirim.\n\n"
            "Silakan kirim ulang pesan yang sama beberapa menit lagi."
        )
        return

    ud["mode"] = None

    judul = "📝 <b>Tambahan Tatakunan</b>" if lama else "📨 <b>Tatakunan Baru</b>"
    try:
        await context.bot.send_message(
            chat_id=ADMIN_GROUP_ID,
            text=(
                f"{judul}\n"
                f"👤 {esc(alias)} ({esc(usia)} thn)\n"
                f"📍 {esc(alamat)}\n"
                f"🆔 <code>{esc(kode)}</code>\n\n{esc(potong(text))}"
            ),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("💬 Balas", callback_data=f"balas_{user_id}_{kode}")
            ]]),
        )
    except Exception:
        # Tiket sudah aman di spreadsheet dan tetap muncul di /list.
        logger.exception("Tiket %s tersimpan, tetapi notifikasi ke grup admin gagal", kode)

    if lama:
        pesan = (f"📝 Tambahan berhasil dikirim ke tiket 🆔 {kode}.\n"
                 "Admin akan membalas setelah tiket diproses.")
    else:
        pesan = f"✅ Tatakunan terkirim.\n🆔 Kode tiket pian: {kode}"
    await update.message.reply_text(
        f"{pesan}\n\nSilakan pilih menu berikutnya:", reply_markup=menu_utama_keyboard()
    )


async def pesan_lain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Maaf, bot ini hanya menerima pesan teks. Ketik /start untuk memulai dari awal."
    )


# =========================
# CEK RISIKO
# =========================
async def tampilkan_pertanyaan(query, ud):
    idx, questions = ud["idx"], ud["questions"]
    await query.edit_message_text(
        f"Pertanyaan {idx + 1} dari {len(questions)}\n\n❓ {questions[idx]}",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Ya", callback_data=f"res_{idx}_ya"),
            InlineKeyboardButton("Tidak", callback_data=f"res_{idx}_no"),
        ]]),
    )


async def jawab_risiko(query, ud, data):
    if not ud.get("questions"):
        await query.edit_message_text(
            "⚠️ Sesi cek risiko telah berakhir. Silakan ulangi dari awal.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Ulangi Cek Risiko", callback_data="cek_risiko")],
                tombol_kembali(),
            ]),
        )
        return

    cocok = re.fullmatch(r"res_(\d+)_(ya|no)", data)
    if not cocok or int(cocok.group(1)) != ud["idx"]:
        return  # tombol lama atau tertekan dua kali

    if cocok.group(2) == "ya":
        ud["skor"] += 1
    ud["idx"] += 1

    if ud["idx"] < len(ud["questions"]):
        await tampilkan_pertanyaan(query, ud)
        return

    skor, total = ud["skor"], len(ud["questions"])
    # Jawaban per pertanyaan tidak disimpan setelah selesai.
    for k in ("questions", "idx", "skor"):
        ud.pop(k, None)

    # ATURAN: satu saja jawaban "Ya" berarti ada risiko.
    if skor >= 1:
        hasil = "Ada Risiko"
        teks = (
            "⚠️ <b>Hasil: Ada Risiko HIV</b>\n"
            f"Pian menjawab \"Ya\" pada {skor} dari {total} pertanyaan.\n\n"
            "Ini <b>bukan diagnosis</b> dan bukan berarti pian terkena HIV. "
            "Satu-satunya cara memastikan adalah tes HIV di puskesmas atau rumah sakit.\n\n"
            "🚨 <b>Bila kejadian berisiko terjadi dalam 72 jam (3 hari) terakhir</b>, "
            "segera datang ke rumah sakit atau puskesmas dan tanyakan tentang "
            "<b>PEP</b>, obat pencegahan HIV. Makin cepat dimulai makin baik, "
            "jadi jangan menunggu balasan admin di bot ini."
        )
    else:
        hasil = "Tidak Ada Faktor Risiko"
        teks = (
            "✅ <b>Hasil: Tidak ditemukan faktor risiko dari jawaban pian</b>\n\n"
            "Hasil ini bukan pengganti tes HIV. Bila pian ragu, pernah mengalami hal "
            "berisiko yang tidak ditanyakan di sini, atau pasangan pian positif HIV, "
            "tetap disarankan melakukan tes."
        )

    await query.edit_message_text(
        teks,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📨 Kirim Tatakunan", callback_data="kirim_tatakunan")],
            tombol_kembali(),
        ]),
    )

    baris = [waktu_wita(), ud.get("alias", ""), ud.get("usia", ""), skor, hasil, ud.get("alamat", "")]
    try:
        await sheet("Risiko", lambda ws: ws.append_row(baris))
    except Exception:
        logger.exception("Gagal simpan hasil risiko")


# =========================
# CALLBACK MENU
# =========================
async def tombol_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    ud = context.user_data
    ud["ts"] = time.time()

    if data == "panduan":
        await query.edit_message_text(
            "ℹ️ <b>Panduan Layanan TemanHIV – KPAD Kabupaten</b>\n\n"
            "TemanHIV adalah layanan konsultasi HIV yang dikelola oleh "
            "KPAD Kabupaten untuk membantu masyarakat memperoleh informasi yang benar, aman, dan rahasia.\n\n"
            "🔹 Pian dapat menggunakan nama samaran.\n"
            "🔹 Data dan percakapan dijaga kerahasiaannya.\n"
            "🔹 Sistem menggunakan tiket (1 tiket untuk 1 pertanyaan).\n"
            "🔹 Balasan admin dikirim langsung ke akun Telegram pian.\n\n"
            "⏳ Layanan dapat diakses 24 jam.\n"
            "Balasan diprioritaskan pada jam kerja\n"
            "Senin–Jumat, 08.00–16.00 WITA.\n\n"
            "Jika dalam kondisi darurat medis, segera hubungi fasilitas kesehatan terdekat.\n\n"
            "Terima kasih telah mempercayakan layanan ini.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([tombol_kembali()]),
        )

    elif data == "tatakunan_umum":
        pages = await get_faq_pages()
        kembali = InlineKeyboardMarkup([tombol_kembali()])
        for i, isi in enumerate(pages):
            markup = kembali if i == len(pages) - 1 else None
            if i == 0:
                await query.edit_message_text(isi, parse_mode=ParseMode.HTML, reply_markup=markup)
            else:
                await query.message.reply_text(isi, parse_mode=ParseMode.HTML, reply_markup=markup)

    elif data == "kembali_menu":
        if ud.get("mode") == "kirim_tatakunan":
            ud["mode"] = None
        await query.edit_message_text(
            "🌟 <b>Menu Utama</b>\nSilakan pilih layanan:",
            reply_markup=menu_utama_keyboard(),
            parse_mode=ParseMode.HTML,
        )

    elif data.startswith("alamat_"):
        if not ud.get("alias"):
            mulai_ulang(ud)
            await query.edit_message_text(
                "⚠️ Sesi pian telah berakhir.\n\nSilakan isi kembali nama samaran pian:"
            )
            return
        ud["alamat"] = data[len("alamat_"):]
        ud["mode"] = "input_usia"
        await query.edit_message_text("Berapa usia pian saat ini?")

    elif data == "kirim_tatakunan":
        if not identitas_lengkap(ud):
            mulai_ulang(ud)
            await query.edit_message_text(
                "⚠️ Sesi pian telah berakhir atau data belum lengkap.\n\n"
                "Silakan isi kembali nama samaran pian:"
            )
            return
        ud["mode"] = "kirim_tatakunan"
        await query.edit_message_text(
            "📨 <b>Kirim Tatakunan</b>\n\n"
            "Sistem ini menggunakan sistem tiket konsultasi.\n\n"
            "🔹 1 tiket hanya untuk 1 pertanyaan.\n"
            "🔹 Jika memiliki pertanyaan lain, silakan membuat tiket baru setelah pertanyaan sebelumnya dibalas.\n"
            "🔹 Mohon tidak mengirim pesan berulang untuk pertanyaan yang sama.\n\n"
            "Balasan akan dikirim secara pribadi ke akun Telegram pian.\n\n"
            "Silakan tuliskan pertanyaan pian dengan jelas dan lengkap dalam satu pesan.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([tombol_kembali()]),
        )

    elif data == "chat_admin_info":
        await query.edit_message_text(
            "💬 <b>Chat Langsung dengan Admin</b>\n\n"
            "Dengan memilih menu ini:\n\n"
            "🔹 Pian akan terhubung langsung ke akun pribadi admin.\n"
            "🔹 Identitas Telegram atau WhatsApp pian akan terlihat oleh admin.\n"
            "🔹 Admin menjaga kerahasiaan sesuai etika layanan KPAD Kabupaten.\n\n"
            "Jika ingin tetap menggunakan nama samaran, silakan gunakan menu <b>Kirim Tatakunan</b>.\n\n"
            "Apakah pian ingin melanjutkan?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Lanjutkan", callback_data="chat_admin")],
                tombol_kembali(),
            ]),
        )

    elif data == "chat_admin":
        if not ud.get("alias") or not ud.get("usia"):
            await query.edit_message_text("⚠️ Data belum lengkap. Silakan /start ulang.")
            return
        markup = await get_admin_markup(ud["alias"], ud["usia"])
        if markup:
            await query.edit_message_text("💬 Hubungi Admin via:", reply_markup=markup)
        else:
            await query.edit_message_text(
                "⚠️ Kontak admin belum tersedia. Silakan gunakan menu Kirim Tatakunan.",
                reply_markup=menu_utama_keyboard(),
            )

    elif data == "media_edukasi":
        teks, markup = await get_media_edukasi()
        await query.edit_message_text(teks, parse_mode=ParseMode.HTML, reply_markup=markup)

    elif data == "cek_risiko":
        ud["questions"] = await get_risk_questions()
        ud["skor"] = 0
        ud["idx"] = 0
        await tampilkan_pertanyaan(query, ud)

    elif data.startswith("res_"):
        await jawab_risiko(query, ud, data)


# =========================
# ADMIN: KUNCI TIKET
# =========================
def nama_admin(user):
    return f"@{user.username}" if user.username else user.first_name


async def handle_balas_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """balas_ = kunci tiket; ambil_ = ambil alih tiket yang dikunci admin lain."""
    query = update.callback_query
    await query.answer()
    if not is_admin_group(update):
        return

    try:
        aksi, user_id, kode = query.data.split("_")
    except ValueError:
        await query.message.reply_text("❌ Format tiket salah.")
        return

    admin = update.effective_user
    admin_id = str(admin.id)

    try:
        async with _tiket_lock:
            nomor, row = await cari_tiket(kode)
            if not nomor:
                await query.message.reply_text(f"❌ Tiket {kode} tidak ditemukan.")
                return
            status, pengunci = kolom(row, K_STATUS), kolom(row, K_LOCK)

            if status == "Replied":
                await query.message.reply_text(f"❌ Tiket {kode} sudah dibalas.")
                return
            if status == "Locked" and pengunci and pengunci != admin_id and aksi != "ambil":
                await query.message.reply_text(
                    f"🔒 Tiket {kode} sedang ditangani admin lain.\n"
                    "Ambil alih hanya bila admin tersebut tidak bisa melanjutkan.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                        "🔁 Ambil alih", callback_data=f"ambil_{user_id}_{kode}")]]),
                )
                return
            await sheet("Konsultasi", lambda ws: ws.update(
                range_name=f"I{nomor}:J{nomor}", values=[["Locked", admin_id]]))
    except Exception:
        logger.exception("Gagal mengunci tiket %s", kode)
        await query.message.reply_text("⚠️ Spreadsheet sedang tidak bisa diakses. Coba lagi sebentar.")
        return

    # Klien hanya diberi tahu saat tiket pertama kali diproses.
    if status == "Pending" and kolom(row, K_USER):
        try:
            await context.bot.send_message(
                chat_id=int(kolom(row, K_USER)),
                text=(
                    f"🔒 Tatakunan pian dengan kode 🆔 {kode} sedang diproses oleh admin.\n\n"
                    "Pian tidak dapat menambahkan pesan lagi ke tiket ini.\n"
                    "Mohon menunggu balasan."
                ),
            )
        except Exception as e:
            logger.error("Gagal kirim notifikasi lock ke klien: %s", e)

    await query.message.reply_text(
        f"🔒 Tiket dikunci oleh {nama_admin(admin)}\n"
        f"Reply pesan ini untuk membalas kode {kode}."
    )


# =========================
# ADMIN: BALAS TIKET
# =========================
async def admin_reply_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_group(update):
        return
    asal = update.message.reply_to_message
    if not asal or not asal.from_user or asal.from_user.id != context.bot.id:
        return
    match = re.search(r"membalas kode\s+([A-Za-z0-9]+)", asal.text or "", re.IGNORECASE)
    if not match:
        return

    kode = match.group(1)
    admin = update.effective_user
    admin_id = str(admin.id)
    balasan = update.message.text

    async with _tiket_lock:
        try:
            nomor, row = await cari_tiket(kode)
        except Exception:
            logger.exception("Gagal membaca tiket %s", kode)
            await update.message.reply_text(
                "⚠️ Spreadsheet sedang tidak bisa diakses. Balasan BELUM terkirim, coba lagi sebentar.")
            return
        if not nomor:
            await update.message.reply_text("❌ Tiket tidak ditemukan.")
            return
        if kolom(row, K_STATUS) == "Replied":
            await update.message.reply_text("❌ Tiket sudah dibalas.")
            return
        if kolom(row, K_STATUS) != "Locked":
            await update.message.reply_text("❌ Tiket belum dikunci. Tekan tombol 💬 Balas dahulu.")
            return
        if kolom(row, K_LOCK) != admin_id:
            await update.message.reply_text(
                "❌ Tiket ini dikunci oleh admin lain. Balasan TIDAK terkirim.")
            return

        user_id = kolom(row, K_USER)
        try:
            bagian = pecah(balasan)
            for i, isi in enumerate(bagian):
                awal = f"📬 <b>Balasan Admin</b>\n🆔 <code>{esc(kode)}</code>\n\n" if i == 0 else ""
                akhir = ("\n\n<i>Terima kasih telah menggunakan layanan TemanHIV.</i>\n\n"
                         "Silakan pilih menu berikutnya:") if i == len(bagian) - 1 else ""
                await context.bot.send_message(
                    chat_id=int(user_id),
                    text=f"{awal}{esc(isi)}{akhir}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=menu_utama_keyboard() if akhir else None,
                )
        except Forbidden:
            await update.message.reply_text("❌ Gagal kirim: klien telah memblokir atau menghapus bot.")
            return
        except Exception as e:
            logger.exception("Gagal mengirim balasan tiket %s", kode)
            await update.message.reply_text(f"❌ Gagal kirim: {e}")
            return

        try:
            await sheet("Konsultasi", lambda ws: ws.update(
                range_name=f"E{nomor}:K{nomor}",
                values=[[balasan, kode, nama_admin(admin), kolom(row, K_ALAMAT), "Replied", "", user_id]],
            ))
        except Exception:
            logger.exception("Balasan %s terkirim, tetapi status gagal diperbarui", kode)
            await update.message.reply_text(
                "⚠️ Balasan SUDAH terkirim ke klien, tetapi spreadsheet gagal diperbarui.\n"
                f"Jangan kirim ulang. Ubah status tiket {kode} menjadi Replied secara manual.")
            return

    await update.message.reply_text("✅ Balasan terkirim & status diperbarui.")


# =========================
# ADMIN: DAFTAR TIKET
# =========================
async def list_pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    if not is_admin_group(update):
        return

    target = update.effective_message
    page = int(update.callback_query.data.split("_")[1]) if update.callback_query else 0

    try:
        rows = await sheet("Konsultasi", lambda ws: ws.get_all_values())
    except Exception:
        logger.exception("Gagal membaca daftar tiket")
        await target.reply_text("⚠️ Spreadsheet sedang tidak bisa diakses. Coba lagi sebentar.")
        return

    terbuka = [r for r in reversed(rows[1:]) if kolom(r, K_STATUS) in ("Pending", "Locked")]
    if not terbuka:
        await target.reply_text("✅ Tidak ada tiket yang menunggu balasan.")
        return

    terkunci = sum(kolom(r, K_STATUS) == "Locked" for r in terbuka)
    awal = page * TIKET_PER_HALAMAN
    if page == 0:
        await target.reply_text(
            f"📋 <b>Tiket belum dibalas: {len(terbuka)}</b>\n"
            f"⏳ Pending: {len(terbuka) - terkunci}\n🔒 Dikunci admin: {terkunci}",
            parse_mode=ParseMode.HTML,
        )

    for row in terbuka[awal:awal + TIKET_PER_HALAMAN]:
        kode, user_id = kolom(row, K_KODE), kolom(row, K_USER)
        label = "🔒 Dikunci admin" if kolom(row, K_STATUS) == "Locked" else "⏳ Pending"
        markup = None
        if user_id:
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("💬 Balas", callback_data=f"balas_{user_id}_{kode}")
            ]])
        await target.reply_text(
            f"🆔 <b>{esc(kode)}</b> — {label}\n"
            f"🕒 {esc(kolom(row, 0))}\n"
            f"👤 {esc(kolom(row, K_ALIAS))} ({esc(kolom(row, K_USIA))} thn)\n"
            f"📍 {esc(kolom(row, K_ALAMAT))}\n"
            f"❓ {esc(potong(kolom(row, K_TANYA)))}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )

    sisa = len(terbuka) - awal - TIKET_PER_HALAMAN
    if sisa > 0:
        await target.reply_text(
            f"Masih ada {sisa} tiket lagi.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("➡️ Berikutnya", callback_data=f"plist_{page + 1}")
            ]]),
        )


# =========================
# ERROR HANDLER
# =========================
async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, BadRequest) and "not modified" in str(context.error).lower():
        return  # tombol yang sama ditekan dua kali
    logger.error("Error tidak tertangani", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await context.bot.send_message(
                update.effective_chat.id,
                "⚠️ Maaf, terjadi gangguan. Silakan coba lagi, atau ketik /start untuk mengulang.",
            )
        except Exception:
            logger.warning("Pesan gangguan tidak bisa dikirim")


# =========================
# SESI & ANTREAN
# =========================
class AntreanPerPengguna(BaseUpdateProcessor):
    """Pengguna berbeda dilayani bersamaan, pesan dari satu pengguna tetap berurutan."""

    def __init__(self):
        super().__init__(max_concurrent_updates=32)
        self._antre = {}

    async def do_process_update(self, update, coroutine):
        user = getattr(update, "effective_user", None)
        uid = user.id if user else 0
        lock, jumlah = self._antre.get(uid, (asyncio.Lock(), 0))
        self._antre[uid] = (lock, jumlah + 1)
        try:
            async with lock:
                await coroutine
        finally:
            lock, jumlah = self._antre[uid]
            if jumlah <= 1:
                del self._antre[uid]
            else:
                self._antre[uid] = (lock, jumlah - 1)

    async def initialize(self):
        pass

    async def shutdown(self):
        pass


def buat_persistence():
    """Simpan sesi di volume Railway (bila dipasang) agar tidak hilang saat bot tidur."""
    folder = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if not folder:
        logger.warning("Volume belum dipasang: sesi klien hilang setiap bot tidur atau deploy ulang")
        return None
    path = os.path.join(folder, "sesi.pickle")
    try:
        with open(path, "rb") as f:
            pickle.load(f)
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("File sesi rusak, dibuat ulang")
        os.remove(path)
    return PicklePersistence(filepath=path, update_interval=10)


async def hapus_sesi_lama(app):
    batas = time.time() - UMUR_SESI
    for uid in [u for u, d in app.user_data.items() if d.get("ts", 0) < batas]:
        app.drop_user_data(uid)


# =========================
# RUN (AUTO WEBHOOK / POLLING)
# =========================
def buat_app():
    builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(AntreanPerPengguna())
        .post_init(hapus_sesi_lama)
    )
    persistence = buat_persistence()
    if persistence:
        builder = builder.persistence(persistence)
    app = builder.build()

    privat = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    grup = filters.ChatType.GROUPS & filters.UpdateType.MESSAGE

    app.add_handler(CommandHandler("start", start, filters=privat))
    app.add_handler(CommandHandler("list", list_pending, filters=grup))
    app.add_handler(CallbackQueryHandler(handle_balas_admin, pattern=r"^(balas|ambil)_"))
    app.add_handler(CallbackQueryHandler(list_pending, pattern=r"^plist_\d+$"))
    app.add_handler(CallbackQueryHandler(tombol_handler))
    app.add_handler(MessageHandler(privat & filters.TEXT & ~filters.COMMAND, handle_user_message))
    app.add_handler(MessageHandler(privat & ~filters.StatusUpdate.ALL, pesan_lain))
    app.add_handler(MessageHandler(grup & filters.TEXT & ~filters.COMMAND, admin_reply_text))
    app.add_error_handler(error_handler)
    return app


if __name__ == "__main__":
    app = buat_app()
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN")

    if domain:
        logger.info("🚀 Mode WEBHOOK: https://%s", domain)
        app.run_webhook(
            listen="0.0.0.0",
            port=int(os.getenv("PORT", 8000)),
            webhook_url=f"https://{domain}",
            # Hanya permintaan dari Telegram yang membawa kode ini yang diterima.
            secret_token=hashlib.sha256(f"webhook:{BOT_TOKEN}".encode()).hexdigest(),
        )
    else:
        logger.info("⚠️ Mode POLLING (domain publik tidak ditemukan)")
        app.run_polling()
