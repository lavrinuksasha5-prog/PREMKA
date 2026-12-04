import asyncio
import hashlib
import io
import math
import os
import random
import re
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import piexif
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    CallbackQuery,
)
from PIL import Image, ImageEnhance, ImageOps

from archive_proxy_runner import check_proxy_tcp, parse_proxy_string
from vps_client import open_tdata_on_vps, send_archive_to_vps

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_COPIES = 1
MAX_COPIES = 30
MIN_SWAP_RATIO = 0.15
MAX_SWAP_RATIO = 0.75
MAX_ACCOUNTS_PER_CARD = 3

if not TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

album_buffer: dict[str, list[Message]] = {}


@dataclass
class PendingVpsArchive:
    chat_id: int
    status_msg_id: int
    archive_name: str
    zip_bytes: bytes


@dataclass
class CardSlot:
    card_id: str
    label: str
    secret_payload: str
    used_count: int = 0
    max_count: int = MAX_ACCOUNTS_PER_CARD

    @property
    def is_full(self) -> bool:
        return self.used_count >= self.max_count

    def formatted(self) -> str:
        return f"{self.card_id} ({self.label}, {self.used_count}/{self.max_count})"


@dataclass
class AccountItem:
    index: int
    name: str
    fingerprint: str
    status: str = "waiting_card_or_push"
    note: str = ""


@dataclass
class PurchaseSession:
    chat_id: int
    msg_id: int
    archive_name: str
    proxy_raw: str
    accounts: list[AccountItem]
    current_idx: int = 0
    ok_count: int = 0
    fail_count: int = 0
    card_counter: int = 0
    active_card: CardSlot | None = None
    waiting_for_card: bool = False
    stopped: bool = False
    job_id: str | None = None
    vps_note: str = ""
    history: list[str] = field(default_factory=list)

    @property
    def current_account(self) -> AccountItem | None:
        if 0 <= self.current_idx < len(self.accounts):
            return self.accounts[self.current_idx]
        return None


pending_vps_archives: dict[int, PendingVpsArchive] = {}
active_sessions: dict[int, PurchaseSession] = {}


# =====================================================================
# --- БЕЛЫЙ СПИСОК ГОМОГЛИФОВ ---
# =====================================================================
SAFE_LATIN_TO_CYRILLIC = {
    "A": "А", "a": "а", "B": "В", "C": "С", "c": "с", "E": "Е", "e": "е",
    "H": "Н", "I": "І", "i": "і", "K": "К", "M": "М", "O": "О", "o": "о",
    "P": "Р", "p": "р", "T": "Т", "X": "Х", "x": "х",
}

SAFE_CYRILLIC_TO_LATIN = {
    "А": "A", "а": "a", "В": "B", "С": "C", "с": "c", "Е": "E", "е": "e",
    "Н": "H", "І": "I", "і": "i", "К": "K", "М": "M", "О": "O", "о": "o",
    "Р": "P", "р": "p", "Т": "T", "Х": "X", "х": "x",
}


def homoglyph_swap_name(name: str) -> str:
    candidate_indices = [
        idx
        for idx, ch in enumerate(name)
        if ch in SAFE_LATIN_TO_CYRILLIC or ch in SAFE_CYRILLIC_TO_LATIN
    ]
    total_candidates = len(candidate_indices)
    if total_candidates == 0:
        return name

    max_allowed = max(1, math.floor(total_candidates * MAX_SWAP_RATIO))
    min_allowed = min(max_allowed, max(1, math.ceil(total_candidates * MIN_SWAP_RATIO)))
    ratio = random.uniform(MIN_SWAP_RATIO, MAX_SWAP_RATIO)
    jitter = random.choice([-1, 0, 0, 1])
    num_to_swap = max(
        min_allowed, min(max_allowed, int(round(total_candidates * ratio)) + jitter)
    )

    chosen_indices = set(random.sample(candidate_indices, num_to_swap))
    chars = list(name)
    for idx in chosen_indices:
        ch = chars[idx]
        if ch in SAFE_LATIN_TO_CYRILLIC:
            chars[idx] = SAFE_LATIN_TO_CYRILLIC[ch]
        elif ch in SAFE_CYRILLIC_TO_LATIN:
            chars[idx] = SAFE_CYRILLIC_TO_LATIN[ch]
    return "".join(chars)


def process_names_list(raw_text: str) -> str:
    return "\n".join(
        "" if not line.strip() else homoglyph_swap_name(line)
        for line in raw_text.splitlines()
    )


# =====================================================================
# --- УНИКАЛИЗАЦИЯ ФОТО ---
# =====================================================================
def generate_name_for_method(method_id: int) -> str:
    mixed_chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    hex_chars = "0123456789abcdef"
    if method_id == 0:
        return f"{''.join(random.choices(mixed_chars, k=random.randint(20, 24)))}.jpeg"
    if method_id == 1:
        return f"{''.join(random.choices(mixed_chars, k=random.randint(12, 15)))}.jpg"
    return f"{''.join(random.choices(hex_chars, k=random.randint(7, 10)))}.jpeg"


def generate_random_archive_name() -> str:
    return f"{generate_name_for_method(random.randint(0, 2)).rsplit('.', 1)[0]}.zip"


def extract_copies_from_caption(caption: str | None) -> int:
    if not caption:
        return DEFAULT_COPIES
    cleaned = caption.strip()
    if cleaned.isdigit() and 1 <= int(cleaned) <= MAX_COPIES:
        return int(cleaned)
    parts = cleaned.split()
    if parts and parts[-1].isdigit() and 1 <= int(parts[-1]) <= MAX_COPIES:
        return int(parts[-1])
    return DEFAULT_COPIES


def _to_rational(value: float, scale: int = 100) -> tuple[int, int]:
    return (max(0, int(round(abs(value) * scale))), scale)


def _deg_to_dms(deg: float) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    deg_abs = abs(deg)
    d = int(deg_abs)
    m_float = (deg_abs - d) * 60.0
    m = int(m_float)
    s = max(0, min(5999, int(round((m_float - m) * 60.0 * 100))))
    return ((d, 1), (m, 1), (s, 100))


def generate_random_exif(profile_id: int = 0) -> bytes:
    profiles = [
        [(b"Apple", b"iPhone 14 Pro", b"17.5.1"), (b"Apple", b"iPhone 15 Pro", b"17.6.1")],
        [(b"Samsung", b"Galaxy S23 Ultra", b"S918BXXU6EXF1"), (b"Samsung", b"Galaxy S24 Ultra", b"S928BXXU3AXH1")],
        [(b"Google", b"Pixel 8 Pro", b"AP2A.240905.003"), (b"Google", b"Pixel 9 Pro", b"AD1A.240829.003")],
    ]
    make, model, software = random.choice(profiles[profile_id % len(profiles)])
    dt = datetime.now() - timedelta(days=random.randint(1, 730), seconds=random.randint(0, 86399))
    date_str = dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")
    lat = random.uniform(48.0, 55.0)
    lon = random.uniform(18.0, 38.0)

    exif_dict = {
        "0th": {
            piexif.ImageIFD.Make: make,
            piexif.ImageIFD.Model: model,
            piexif.ImageIFD.Software: software,
            piexif.ImageIFD.DateTime: date_str,
            piexif.ImageIFD.Orientation: 1,
            piexif.ImageIFD.ImageDescription: uuid.uuid4().hex.encode("ascii"),
        },
        "Exif": {
            piexif.ExifIFD.DateTimeOriginal: date_str,
            piexif.ExifIFD.DateTimeDigitized: date_str,
            piexif.ExifIFD.ExposureTime: (1, random.choice([125, 250, 500, 1000])),
            piexif.ExifIFD.FNumber: _to_rational(random.choice([1.6, 1.8, 2.0, 2.2]), 10),
            piexif.ExifIFD.ISOSpeedRatings: random.choice([64, 100, 200, 400]),
            piexif.ExifIFD.FocalLength: (random.choice([24, 35, 50]), 1),
        },
        "GPS": {
            piexif.GPSIFD.GPSLatitudeRef: b"N",
            piexif.GPSIFD.GPSLatitude: _deg_to_dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: b"E",
            piexif.GPSIFD.GPSLongitude: _deg_to_dms(lon),
        },
    }
    try:
        return piexif.dump(exif_dict)
    except Exception:
        return b""


def safe_rotate_and_crop(img: Image.Image, angle_deg: float) -> Image.Image:
    if abs(angle_deg) < 0.05:
        return img
    w, h = img.size
    rotated = img.rotate(angle_deg, resample=Image.Resampling.BICUBIC, expand=True)
    rad = math.radians(abs(angle_deg))
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    denom1 = cos_a + (sin_a * h / w) if w else 0
    denom2 = sin_a + (cos_a * h / w) if w else 0
    if denom1 <= 0 or denom2 <= 0:
        return img
    max_w = min(w / denom1, h / denom2) * 0.99
    new_w = max(16, int(max_w))
    new_h = max(16, int(round(new_w / (w / h))))
    rw, rh = rotated.size
    left = max(0, (rw - new_w) // 2)
    top = max(0, (rh - new_h) // 2)
    return rotated.crop((left, top, min(rw, left + new_w), min(rh, top + new_h))).resize(
        (w, h), Image.Resampling.LANCZOS
    )


def apply_visual_uniqueness(img: Image.Image) -> Image.Image:
    out = img.convert("RGB")
    angle = random.uniform(0.25, 0.85) * random.choice([-1, 1])
    out = safe_rotate_and_crop(out, angle)
    out = ImageEnhance.Brightness(out).enhance(1.0 + random.uniform(-0.06, 0.06))
    out = ImageEnhance.Contrast(out).enhance(1.0 + random.uniform(-0.07, 0.08))
    out = ImageEnhance.Color(out).enhance(1.0 + random.uniform(-0.07, 0.08))
    return out


def digital_principle_1_noise_lanczos(img: Image.Image) -> bytes:
    w, h = img.size
    out = img.resize(
        (max(16, w + random.choice([-2, -1, 1, 2])), max(16, h + random.choice([-2, -1, 1, 2]))),
        Image.Resampling.LANCZOS,
    )
    arr = np.array(out, dtype=np.int16)
    noise = np.random.randint(-3, 4, size=arr.shape, dtype=np.int16)
    out = Image.fromarray(np.clip(arr + noise, 0, 255).astype(np.uint8), mode="RGB")
    buf = io.BytesIO()
    exif_bytes = generate_random_exif(0)
    kwargs = {"format": "JPEG", "quality": random.randint(86, 92), "subsampling": 0, "optimize": True}
    if exif_bytes:
        kwargs["exif"] = exif_bytes
    try:
        out.save(buf, **kwargs)
    except Exception:
        kwargs.pop("exif", None)
        out.save(buf, **kwargs)
    return buf.getvalue()


def digital_principle_2_ycbcr_bicubic(img: Image.Image) -> bytes:
    w, h = img.size
    out = img.resize(
        (max(16, w + random.choice([-2, -1, 1, 2])), max(16, h + random.choice([-2, -1, 1, 2]))),
        Image.Resampling.BICUBIC,
    ).convert("YCbCr").convert("RGB")
    buf = io.BytesIO()
    exif_bytes = generate_random_exif(1)
    kwargs = {"format": "JPEG", "quality": random.randint(88, 94), "subsampling": 1}
    if exif_bytes:
        kwargs["exif"] = exif_bytes
    try:
        out.save(buf, **kwargs)
    except Exception:
        kwargs.pop("exif", None)
        out.save(buf, **kwargs)
    return buf.getvalue()


def digital_principle_3_reencode_progressive(img: Image.Image) -> bytes:
    w, h = img.size
    out = img.resize(
        (max(16, w + random.choice([-2, -1, 1, 2])), max(16, h + random.choice([-2, -1, 1, 2]))),
        Image.Resampling.HAMMING,
    )
    temp_buf = io.BytesIO()
    out.save(temp_buf, format="JPEG", quality=random.randint(85, 90), subsampling=2)
    temp_buf.seek(0)
    with Image.open(temp_buf) as reopened:
        out = reopened.convert("RGB")
    buf = io.BytesIO()
    exif_bytes = generate_random_exif(2)
    kwargs = {"format": "JPEG", "quality": random.randint(87, 93), "progressive": True}
    if exif_bytes:
        kwargs["exif"] = exif_bytes
    try:
        out.save(buf, **kwargs)
    except Exception:
        kwargs.pop("exif", None)
        out.save(buf, **kwargs)
    return buf.getvalue()


DIGITAL_METHODS = [
    (0, digital_principle_1_noise_lanczos),
    (1, digital_principle_2_ycbcr_bicubic),
    (2, digital_principle_3_reencode_progressive),
]


def build_balanced_method_schedule(total_items: int) -> list[tuple[int, callable]]:
    if total_items <= 0:
        return []
    base_count, remainder = divmod(total_items, len(DIGITAL_METHODS))
    schedule = []
    for idx, pair in enumerate(DIGITAL_METHODS):
        schedule.extend([pair] * (base_count + (1 if idx < remainder else 0)))
    random.shuffle(schedule)
    return schedule


async def run_uniqueness_job(raw_images: list[bytes], copies: int, chat_id: int, status_msg: Message):
    zip_buffer = io.BytesIO()
    used_names: set[str] = set()
    saved_count = 0
    archive_filename = generate_random_archive_name()

    decoded_images: list[Image.Image] = []
    for raw_bytes in raw_images:
        try:
            with Image.open(io.BytesIO(raw_bytes)) as opened:
                decoded_images.append(ImageOps.exif_transpose(opened).convert("RGB"))
        except Exception as exc:
            print(f"Ошибка при чтении фото: {exc}")

    method_schedule = build_balanced_method_schedule(len(decoded_images) * copies)
    schedule_idx = 0

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for base_img in decoded_images:
            for _ in range(copies):
                try:
                    vis_img = apply_visual_uniqueness(base_img)
                    method_id, method_fn = method_schedule[schedule_idx]
                    schedule_idx += 1
                    jpg_bytes = method_fn(vis_img)
                    file_name = generate_name_for_method(method_id)
                    while file_name in used_names:
                        file_name = generate_name_for_method(method_id)
                    used_names.add(file_name)
                    zip_file.writestr(file_name, jpg_bytes)
                    saved_count += 1
                except Exception as exc:
                    print(f"Ошибка при обработке копии: {exc}")

    zip_buffer.seek(0)
    if saved_count > 0:
        await bot.send_document(
            chat_id=chat_id,
            document=BufferedInputFile(zip_buffer.read(), filename=archive_filename),
            caption=f"✅ Готово! Фото: <b>{saved_count}</b>",
            parse_mode="HTML",
        )
        try:
            await status_msg.delete()
        except Exception:
            pass
    else:
        await status_msg.edit_text("⚠️ Не удалось обработать фото.")


async def download_messages_bytes(messages: list[Message]) -> list[bytes]:
    result: list[bytes] = []
    for msg in messages:
        if not msg.photo:
            continue
        photo = msg.photo[-1]
        tg_file = await bot.get_file(photo.file_id)
        downloaded = await bot.download_file(tg_file.file_path)
        result.append(downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded))
    return result


async def finalize_album_collect(group_id: str, chat_id: int, prompt_msg: Message):
    await asyncio.sleep(1.8)
    messages = album_buffer.pop(group_id, None)
    if not messages:
        return
    copies = extract_copies_from_caption(messages[0].caption)
    await prompt_msg.edit_text("⚙️ Уникализирую...")
    raw_images = await download_messages_bytes(messages)
    await run_uniqueness_job(raw_images, copies, chat_id, prompt_msg)


# =====================================================================
# --- РАНДОМНЫЙ ОТПЕЧАТОК ПК И ПАРСИНГ АРХИВА TDATA ---
# =====================================================================
DESKTOP_PROFILES = [
    ("Legion-9i-4781", "Ubuntu 24.04.1 LTS (6.8.0-49)", "5.8.3 x64", "en-US", "UTC-04:00", "1366x768"),
    ("ROG-Zephyrus-G16", "Windows 11 Pro (23H2)", "5.9.1 x64", "en-US", "UTC+02:00", "1920x1080"),
    ("ThinkPad-X1-C12", "Fedora Workstation 40", "5.8.5 x64", "de-DE", "UTC+01:00", "1920x1200"),
    ("Predator-Helios-18", "Windows 11 Home (24H2)", "5.10.2 x64", "en-GB", "UTC+00:00", "2560x1600"),
    ("MacBook-Pro-M3", "macOS Sonoma 14.6.1", "5.7.4 arm64", "en-US", "UTC-05:00", "1728x1117"),
    ("OMEN-Transcend-14", "Ubuntu 22.04.4 LTS (5.15.0)", "5.6.8 x64", "pl-PL", "UTC+01:00", "1600x900"),
]


def generate_pc_fingerprint(seed_key: str) -> str:
    h = hashlib.sha256(f"{seed_key}:{uuid.uuid4().hex}".encode("utf-8")).hexdigest()[:12]
    host, os_ver, td_ver, lang, tz, res = random.choice(DESKTOP_PROFILES)
    return f"{h} | {host} | {os_ver} | {td_ver} | {lang} | {tz} | {res}"


def extract_tdata_accounts_from_zip(zip_bytes: bytes, archive_name: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            for info in zf.infolist():
                parts = [p for p in Path(info.filename).parts if p and p != "__MACOSX"]
                if not parts:
                    continue
                lower_parts = [p.lower() for p in parts]
                if "tdata" in lower_parts:
                    idx = lower_parts.index("tdata")
                    acc_name = parts[idx - 1] if idx > 0 else Path(archive_name).stem
                elif any(p.startswith("key_data") for p in lower_parts):
                    acc_name = parts[-2] if len(parts) >= 2 else Path(archive_name).stem
                else:
                    continue

                if acc_name and acc_name not in seen:
                    seen.add(acc_name)
                    names.append(acc_name)
    except Exception:
        pass

    if not names:
        base_stem = Path(archive_name).stem or "tdata_acc"
        names = [f"{base_stem}_1"]

    return names


def build_card_slot(raw_card_text: str, card_num: int) -> CardSlot:
    digits = re.findall(r"\d", raw_card_text)
    last4 = "".join(digits[-4:]) if len(digits) >= 4 else "".join(digits) or "0000"
    return CardSlot(
        card_id=f"card_{card_num}",
        label=f"•••• {last4}",
        secret_payload=raw_card_text.strip(),
        used_count=0,
        max_count=MAX_ACCOUNTS_PER_CARD,
    )


def session_keyboard(sess: PurchaseSession) -> InlineKeyboardMarkup:
    if sess.stopped or sess.current_account is None:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🆕 Новый архив", callback_data="td:new_batch")]
            ]
        )

    if sess.waiting_for_card:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="⏭ Пропустить акк", callback_data="td:skip"),
                    InlineKeyboardButton(text="⏹ Стоп", callback_data="td:stop"),
                ]
            ]
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💳 Купить премку", callback_data="td:push_hint"),
                InlineKeyboardButton(text="🔄 Куплена / Далее", callback_data="td:bought_next"),
            ],
            [
                InlineKeyboardButton(text="⚠️ Ошибка", callback_data="td:error"),
                InlineKeyboardButton(text="⏭ Пропустить", callback_data="td:skip"),
            ],
            [
                InlineKeyboardButton(text="⏹ Стоп", callback_data="td:stop"),
            ],
        ]
    )


def render_session_text(sess: PurchaseSession) -> str:
    total = len(sess.accounts)
    base_name = Path(sess.archive_name).stem
    card_line = sess.active_card.formatted() if sess.active_card else f"не задана (0/{MAX_ACCOUNTS_PER_CARD})"

    lines = [
        f"📦 <b>Архив tdata:</b> <code>{base_name}</code> ({min(sess.current_idx + 1, total)}/{total})",
        f"📊 <b>Прогресс:</b> ✅ <code>{sess.ok_count}</code> | ⚠️ <code>{sess.fail_count}</code>",
        f"💳 <b>Карта:</b> <code>{card_line}</code>",
        f"🌐 <b>Прокси:</b> <code>{sess.proxy_raw}</code>",
    ]
    if sess.job_id:
        lines.append(f"⚙️ <b>VPS Job:</b> <code>{sess.job_id}</code>")
    if sess.vps_note:
        lines.append(f"ℹ️ <b>VPS:</b> <code>{sess.vps_note}</code>")

    if sess.stopped:
        lines.append("\n⏹ <b>Статус:</b> <code>stopped</code> — очередь остановлена.")
        return "\n".join(lines)

    acc = sess.current_account
    if acc is None:
        lines.append("\n🏁 <b>Статус:</b> <code>completed</code> — все аккаунты в очереди обработаны!")
        return "\n".join(lines)

    lines.extend([
        f"\n👤 <b>Аккаунт:</b> <code>{acc.name}</code> (#{acc.index + 1})",
        f"🖥 <b>Отпечаток:</b> <code>{acc.fingerprint}</code>",
    ])

    if sess.waiting_for_card:
        lines.extend([
            "\n💳 <b>Статус:</b> <code>waiting_card</code>",
            f"➡️ Лимит текущей карты исчерпан (<code>{MAX_ACCOUNTS_PER_CARD}/{MAX_ACCOUNTS_PER_CARD}</code>). Отправь данные новой карты для следующих аккаунтов (сообщение удалится сразу):",
        ])
    else:
        lines.extend([
            f"\n📌 <b>Статус:</b> <code>{acc.status}</code>",
            "➡️ Нажми <b>«Купить премку»</b> (софт откроет профиль на VPS под прокси и отпечатком), подтверди пуш в банке со второго телефона и жми <b>«Куплена / Далее»</b>.",
        ])

    return "\n".join(lines)


async def refresh_session_message(sess: PurchaseSession) -> None:
    try:
        await bot.edit_message_text(
            chat_id=sess.chat_id,
            message_id=sess.msg_id,
            text=render_session_text(sess),
            parse_mode="HTML",
            reply_markup=session_keyboard(sess),
        )
    except Exception:
        pass


def cancel_proxy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отменить архив", callback_data="td:cancel_proxy")]
        ]
    )


# =====================================================================
# --- ХЕНДЛЕРЫ ---
# =====================================================================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Кинь <code>.zip</code> с <code>tdata</code> — запрошу прокси и карту (1 карта на 3 аккаунта), запущу воркер и проведу по аккаунтам.\n"
        "Также работают уникализация фото/альбомов и замена гомоглифов в списке имён.",
        parse_mode="HTML",
    )


@dp.message(F.document)
async def on_zip_document(message: Message):
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".zip"):
        return

    chat_id = message.chat.id
    status_msg = await message.reply("📦 Скачиваю архив с tdata...")

    try:
        buf = io.BytesIO()
        await message.bot.download(doc, destination=buf)
        zip_bytes = buf.getvalue()

        pending_vps_archives[chat_id] = PendingVpsArchive(
            chat_id=chat_id,
            status_msg_id=status_msg.message_id,
            archive_name=doc.file_name,
            zip_bytes=zip_bytes,
        )

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg.message_id,
            text=(
                f"📦 <b>Архив готов:</b> <code>{doc.file_name}</code>\n\n"
                f"Отправь строку прокси для этого архива (сообщение удалится сразу):"
            ),
            parse_mode="HTML",
            reply_markup=cancel_proxy_keyboard(),
        )
    except Exception as exc:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg.message_id,
            text=f"⚠️ Ошибка при скачивании архива: <code>{exc}</code>",
            parse_mode="HTML",
        )


@dp.message(F.photo)
async def on_photo(message: Message):
    chat_id = message.chat.id
    if not message.media_group_id:
        copies = extract_copies_from_caption(message.caption)
        status_msg = await message.reply("⚙️ Уникализирую...")
        raw_images = await download_messages_bytes([message])
        await run_uniqueness_job(raw_images, copies, chat_id, status_msg)
        return

    group_id = message.media_group_id
    if group_id not in album_buffer:
        album_buffer[group_id] = []
        prompt_msg = await message.reply("⚙️ Собираю альбом...")
        asyncio.create_task(finalize_album_collect(group_id, chat_id, prompt_msg))
    album_buffer[group_id].append(message)


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message):
    chat_id = message.chat.id
    raw_text = (message.text or "").strip()
    if not raw_text:
        return

    # 1. Ввод прокси для свежего архива
    if chat_id in pending_vps_archives:
        pending = pending_vps_archives.pop(chat_id)
        try:
            await message.delete()
        except Exception:
            pass

        try:
            parsed = parse_proxy_string(raw_text)
        except Exception as exc:
            pending_vps_archives[chat_id] = pending
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=pending.status_msg_id,
                text=(
                    f"❌ <b>Неверный формат прокси:</b> <code>{exc}</code>\n"
                    f"Повтори ввод прокси для <code>{pending.archive_name}</code>:"
                ),
                parse_mode="HTML",
                reply_markup=cancel_proxy_keyboard(),
            )
            return

        ok, info = await check_proxy_tcp(parsed)
        if not ok:
            pending_vps_archives[chat_id] = pending
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=pending.status_msg_id,
                text=(
                    f"❌ <b>Прокси не прошёл проверку:</b> <code>{info}</code>\n"
                    f"Отправь другой прокси для <code>{pending.archive_name}</code>:"
                ),
                parse_mode="HTML",
                reply_markup=cancel_proxy_keyboard(),
            )
            return

        acc_names = extract_tdata_accounts_from_zip(pending.zip_bytes, pending.archive_name)
        accounts = [
            AccountItem(
                index=idx,
                name=name,
                fingerprint=generate_pc_fingerprint(f"{pending.archive_name}:{name}:{idx}"),
                status="waiting_card_or_push",
            )
            for idx, name in enumerate(acc_names)
        ]

        sess = PurchaseSession(
            chat_id=chat_id,
            msg_id=pending.status_msg_id,
            archive_name=pending.archive_name,
            proxy_raw=raw_text,
            accounts=accounts,
            current_idx=0,
            waiting_for_card=True,
        )

        try:
            res = await send_archive_to_vps(
                zip_bytes=pending.zip_bytes,
                filename=pending.archive_name,
                chat_id=chat_id,
                proxy=raw_text,
                ping_bot=True,
            )
            sess.job_id = res.get("job_id")
            sess.vps_note = f"queued (#{res.get('queued', 0)})"
        except Exception as exc:
            sess.vps_note = f"warn: {exc}"

        active_sessions[chat_id] = sess

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=sess.msg_id,
            text=(
                f"{render_session_text(sess)}\n\n"
                f"💳 <b>Введи карту</b> (номер/данные карты для оплаты — сообщение удалится сразу, лимит {MAX_ACCOUNTS_PER_CARD} акка на карту):"
            ),
            parse_mode="HTML",
            reply_markup=session_keyboard(sess),
        )
        return

    # 2. Ввод карты для активной сессии покупки
    sess = active_sessions.get(chat_id)
    if sess and not sess.stopped and sess.waiting_for_card and sess.current_account is not None:
        try:
            await message.delete()
        except Exception:
            pass

        sess.card_counter += 1
        sess.active_card = build_card_slot(raw_text, sess.card_counter)
        sess.waiting_for_card = False
        sess.current_account.status = "waiting_card_or_push"
        await refresh_session_message(sess)
        return

    # 3. Обычный текст — замена гомоглифов в списке имён
    await message.reply(process_names_list(raw_text))


@dp.callback_query(F.data == "td:cancel_proxy")
async def cb_cancel_proxy(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    pending_vps_archives.pop(chat_id, None)
    try:
        await callback.message.edit_text("🗑 Ожидание прокси для архива отменено.")
    except Exception:
        pass
    await callback.answer()


@dp.callback_query(F.data == "td:new_batch")
async def cb_new_batch(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    active_sessions.pop(chat_id, None)
    try:
        await callback.message.edit_text("📦 Кинь новый <code>.zip</code> с <code>tdata</code>.", parse_mode="HTML")
    except Exception:
        pass
    await callback.answer()


@dp.callback_query(F.data == "td:push_hint")
async def cb_push_hint(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sess = active_sessions.get(chat_id)
    if not sess or sess.stopped or sess.current_account is None:
        await callback.answer("Активная очередь не найдена.", show_alert=False)
        return

    acc = sess.current_account
    if not sess.job_id:
        await callback.answer("Нет VPS job_id для запуска профиля.", show_alert=True)
        return

    acc.status = "opening_tg_desktop"
    await refresh_session_message(sess)

    try:
        res = await open_tdata_on_vps(
            job_id=sess.job_id,
            index=acc.index,
            proxy=sess.proxy_raw,
            fingerprint=acc.fingerprint,
            card_info=sess.active_card.secret_payload if sess.active_card else None,
        )
        pid = res.get("pid")
        label = res.get("account_label") or acc.name
        acc.status = "waiting_push_confirm"
        sess.vps_note = f"opened #{acc.index} ({label}) PID={pid} — жди пуш в банке"
        await refresh_session_message(sess)
        await callback.answer(f"Открыт {label} (PID={pid}). Подтверди пуш в банке!", show_alert=False)
    except Exception as exc:
        acc.status = "open_failed"
        sess.vps_note = f"open error: {exc}"
        await refresh_session_message(sess)
        await callback.answer(f"Ошибка открытия на VPS: {exc}", show_alert=True)


@dp.callback_query(F.data == "td:bought_next")
async def cb_bought_next(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sess = active_sessions.get(chat_id)
    if not sess or sess.stopped or sess.current_account is None or sess.waiting_for_card:
        await callback.answer("Сначала задай карту или проверь статус очереди.", show_alert=False)
        return

    acc = sess.current_account
    acc.status = "bought"
    sess.ok_count += 1
    if sess.active_card:
        sess.active_card.used_count += 1

    sess.current_idx += 1

    if sess.current_account is None:
        await refresh_session_message(sess)
        await callback.answer(f"Купили премку на {acc.name}! Очередь завершена.", show_alert=False)
        return

    if sess.active_card and sess.active_card.is_full:
        sess.waiting_for_card = True
        await refresh_session_message(sess)
        await callback.answer(
            f"Купили премку на {acc.name}! Карта {sess.active_card.card_id} отработала 3/3 — введи новую карту.",
            show_alert=True,
        )
        return

    sess.current_account.status = "waiting_card_or_push"
    sess.current_account.fingerprint = generate_pc_fingerprint(
        f"{sess.archive_name}:{sess.current_account.name}:{sess.current_idx}"
    )
    await refresh_session_message(sess)
    await callback.answer(
        f"Купили премку на {acc.name}! Погнали дальше -> {sess.current_account.name}.",
        show_alert=False,
    )


@dp.callback_query(F.data == "td:error")
async def cb_error(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sess = active_sessions.get(chat_id)
    if not sess or sess.stopped or sess.current_account is None:
        await callback.answer("Нет активного аккаунта.", show_alert=False)
        return

    acc = sess.current_account
    acc.status = "error"
    sess.fail_count += 1
    sess.current_idx += 1

    if sess.current_account is not None and not sess.waiting_for_card:
        sess.current_account.status = "waiting_card_or_push"
        sess.current_account.fingerprint = generate_pc_fingerprint(
            f"{sess.archive_name}:{sess.current_account.name}:{sess.current_idx}"
        )

    await refresh_session_message(sess)
    await callback.answer(f"Помечено как ошибка ({acc.name}), идём дальше.", show_alert=False)


@dp.callback_query(F.data == "td:skip")
async def cb_skip(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sess = active_sessions.get(chat_id)
    if not sess or sess.stopped or sess.current_account is None:
        await callback.answer("Нет активного аккаунта.", show_alert=False)
        return

    acc = sess.current_account
    acc.status = "skipped"
    sess.current_idx += 1

    if sess.current_account is not None and not sess.waiting_for_card:
        sess.current_account.status = "waiting_card_or_push"
        sess.current_account.fingerprint = generate_pc_fingerprint(
            f"{sess.archive_name}:{sess.current_account.name}:{sess.current_idx}"
        )

    await refresh_session_message(sess)
    await callback.answer(f"Пропущен {acc.name}.", show_alert=False)


@dp.callback_query(F.data == "td:stop")
async def cb_stop(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    sess = active_sessions.get(chat_id)
    if not sess:
        await callback.answer("Очередь не запущена.", show_alert=False)
        return

    sess.stopped = True
    await refresh_session_message(sess)
    await callback.answer("Очередь остановлена.", show_alert=False)


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
