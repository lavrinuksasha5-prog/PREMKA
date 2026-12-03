import asyncio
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
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from archive_proxy_runner import check_proxy_tcp, parse_proxy_string
from archive_tdata_runner import (
    TdataAccountItem,
    build_tdata_tasks,
    save_tdata_state,
    unpack_and_collect_tdata,
)

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_COPIES = 1
MAX_COPIES = 30
MIN_SWAP_RATIO = 0.15
MAX_SWAP_RATIO = 0.75
ACCOUNTS_PER_CARD = int(os.getenv("ACCOUNTS_PER_CARD", "3"))
MIN_PAUSE = float(os.getenv("MIN_PAUSE", "8.0"))
MAX_PAUSE = float(os.getenv("MAX_PAUSE", "20.0"))
DEFAULT_CARDS = ["card_1", "card_2", "card_3", "card_4", "card_5", "card_6"]

UPLOAD_DIR = Path("./uploaded_tdata_archives")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

if not TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

album_buffer: dict[str, list[Message]] = {}


@dataclass
class PendingProxyJob:
    chat_id: int
    status_msg_id: int
    archive_name: str
    archive_path: Path
    tdata_entries: list[tuple[str, str]]


@dataclass
class CardSlotInfo:
    card_alias: str
    card_mask: str = ""
    exp_date: str = ""
    cvv_len: int = 0
    used_count: int = 0


@dataclass
class ActiveTdataSession:
    job_id: str
    chat_id: int
    status_msg_id: int
    archive_name: str
    tasks: list[TdataAccountItem]
    current_idx: int = 0
    awaiting_card_input: bool = False
    card_slots: dict[str, CardSlotInfo] = field(default_factory=dict)
    busy_pause: bool = False


pending_proxy_jobs: dict[int, PendingProxyJob] = {}
active_sessions: dict[str, ActiveTdataSession] = {}
card_input_waiting_chat: dict[int, str] = {}

CARD_RE = re.compile(
    r"^\s*(\d[\d\s\-]{11,22}\d)\s+(\d{1,2})\s*/\s*(\d{2,4})\s+(\d{3,4})\s*$"
)


def parse_card_line(raw_text: str) -> tuple[str, str, int]:
    """
    Парсит формат: Номер число/месяц свв (например: 4874070032453753 08/29 123).
    Возвращает: (маска_номера, MM/YY, длина_CVV).
    """
    m = CARD_RE.match(raw_text.strip())
    if not m:
        raise ValueError("Формат: Номер MM/YY CVV (например: 4874070032453753 08/29 123)")

    digits = re.sub(r"\D", "", m.group(1))
    if len(digits) < 13 or len(digits) > 19:
        raise ValueError("Номер карты должен содержать от 13 до 19 цифр")

    part1 = int(m.group(2))
    part2_raw = m.group(3)
    part2 = int(part2_raw)

    # Поддерживаем и MM/YY, и DD/MM/YY если ввели 04/12/29
    if 1 <= part1 <= 12:
        month = part1
        year_2d = part2_raw[-2:].zfill(2)
    elif 1 <= part1 <= 31 and 1 <= part2 <= 12:
        month = part2
        year_2d = part2_raw[-2:].zfill(2)
    else:
        raise ValueError("Неверная дата срока действия карты")

    cvv = m.group(4)
    if len(cvv) not in (3, 4):
        raise ValueError("CVV должен состоять из 3 или 4 цифр")

    mask = f"•••• {digits[-4:]}"
    exp_str = f"{month:02d}/{year_2d}"
    return mask, exp_str, len(cvv)


# =====================================================================
# --- БЕЛЫЙ СПИСОК ГОМОГЛИФОВ (100% ВИЗУАЛЬНОЕ СОВПАДЕНИЕ В TELEGRAM) ---
# =====================================================================
SAFE_LATIN_TO_CYRILLIC = {
    "A": "А",
    "a": "а",
    "B": "В",
    "C": "С",
    "c": "с",
    "E": "Е",
    "e": "е",
    "H": "Н",
    "I": "І",
    "i": "і",
    "K": "К",
    "M": "М",
    "O": "О",
    "o": "о",
    "P": "Р",
    "p": "р",
    "T": "Т",
    "X": "Х",
    "x": "х",
}

SAFE_CYRILLIC_TO_LATIN = {
    "А": "A",
    "а": "a",
    "В": "B",
    "С": "C",
    "с": "c",
    "Е": "E",
    "е": "e",
    "Н": "H",
    "І": "I",
    "і": "i",
    "К": "K",
    "М": "M",
    "О": "O",
    "о": "o",
    "Р": "P",
    "р": "p",
    "Т": "T",
    "Х": "X",
    "х": "x",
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
    raw_count = int(round(total_candidates * ratio)) + jitter
    num_to_swap = max(min_allowed, min(max_allowed, raw_count))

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
    lines = raw_text.splitlines()
    result_lines = []
    for line in lines:
        if not line.strip():
            result_lines.append("")
            continue
        result_lines.append(homoglyph_swap_name(line))
    return "\n".join(result_lines)


# =====================================================================
# --- РАЗНЫЙ ПОЧЕРК ИМЕН ФАЙЛОВ ПОД КАЖДЫЙ ЦИФРОВОЙ ПРИНЦИП ---
# =====================================================================
def generate_name_for_method(method_id: int) -> str:
    mixed_chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    hex_chars = "0123456789abcdef"

    if method_id == 0:
        stem = "".join(random.choices(mixed_chars, k=random.randint(20, 24)))
        return f"{stem}.jpeg"
    if method_id == 1:
        stem = "".join(random.choices(mixed_chars, k=random.randint(12, 15)))
        return f"{stem}.jpg"
    stem = "".join(random.choices(hex_chars, k=random.randint(7, 10)))
    return f"{stem}.jpeg"


def generate_random_archive_name() -> str:
    return f"{generate_name_for_method(random.randint(0, 2)).rsplit('.', 1)[0]}.zip"


def extract_copies_from_caption(caption: str | None) -> int:
    if not caption:
        return DEFAULT_COPIES
    cleaned = caption.strip()
    if cleaned.isdigit():
        val = int(cleaned)
        if 1 <= val <= MAX_COPIES:
            return val
    parts = cleaned.split()
    if parts and parts[-1].isdigit():
        val = int(parts[-1])
        if 1 <= val <= MAX_COPIES:
            return val
    return DEFAULT_COPIES


# =====================================================================
# --- ГЕНЕРАЦИЯ НОВЫХ МЕТАДАННЫХ (EXIF) ---
# =====================================================================
def _to_rational(value: float, scale: int = 100) -> tuple[int, int]:
    return (max(0, int(round(abs(value) * scale))), scale)


def _deg_to_dms(deg: float) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    deg_abs = abs(deg)
    d = int(deg_abs)
    m_float = (deg_abs - d) * 60.0
    m = int(m_float)
    s_float = (m_float - m) * 60.0
    s = max(0, min(5999, int(round(s_float * 100))))
    return ((d, 1), (m, 1), (s, 100))


def generate_random_exif(profile_id: int = 0) -> bytes:
    profiles = [
        [
            (b"Apple", b"iPhone 14 Pro", b"17.5.1"),
            (b"Apple", b"iPhone 15 Pro", b"17.6.1"),
            (b"Apple", b"iPhone 16 Pro", b"18.1.1"),
        ],
        [
            (b"Samsung", b"Galaxy S23 Ultra", b"S918BXXU6EXF1"),
            (b"Samsung", b"Galaxy S24 Ultra", b"S928BXXU3AXH1"),
        ],
        [
            (b"Google", b"Pixel 8 Pro", b"AP2A.240905.003"),
            (b"Google", b"Pixel 9 Pro", b"AD1A.240829.003"),
            (b"Xiaomi", b"14 Ultra", b"1.0.12.0.UNACNXM"),
        ],
    ]
    devices = profiles[profile_id % len(profiles)]
    make, model, software = random.choice(devices)

    days_ago = random.randint(1, 365 * 2)
    seconds_offset = random.randint(0, 86399)
    dt = datetime.now() - timedelta(days=days_ago, seconds=seconds_offset)
    date_str = dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")

    regions = [
        (48.0, 55.0, 18.0, 38.0),
        (37.0, 46.0, -9.0, 25.0),
        (34.0, 44.0, -118.0, -74.0),
        (49.0, 54.0, -2.0, 2.0),
    ]
    lat_min, lat_max, lon_min, lon_max = random.choice(regions)
    lat = random.uniform(lat_min, lat_max)
    lon = random.uniform(lon_min, lon_max)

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
            piexif.ExifIFD.ExposureTime: (1, random.choice([100, 125, 250, 500, 1000, 2000])),
            piexif.ExifIFD.FNumber: _to_rational(random.choice([1.4, 1.6, 1.8, 2.0, 2.2, 2.8]), 10),
            piexif.ExifIFD.ISOSpeedRatings: random.choice([50, 64, 100, 160, 200, 400]),
            piexif.ExifIFD.FocalLength: (random.choice([23, 24, 26, 35, 50, 70]), 1),
        },
        "GPS": {
            piexif.GPSIFD.GPSLatitudeRef: b"N" if lat >= 0 else b"S",
            piexif.GPSIFD.GPSLatitude: _deg_to_dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: b"E" if lon >= 0 else b"W",
            piexif.GPSIFD.GPSLongitude: _deg_to_dms(lon),
        },
    }

    try:
        return piexif.dump(exif_dict)
    except Exception:
        try:
            exif_dict.pop("GPS", None)
            return piexif.dump(exif_dict)
        except Exception:
            return b""


# =====================================================================
# --- ВИЗУАЛЬНАЯ УНИКАЛИЗАЦИЯ ---
# =====================================================================
def safe_rotate_and_crop(img: Image.Image, angle_deg: float) -> Image.Image:
    if abs(angle_deg) < 0.05:
        return img

    w, h = img.size
    rotated = img.rotate(angle_deg, resample=Image.Resampling.BICUBIC, expand=True)

    rad = math.radians(abs(angle_deg))
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)

    denom1 = cos_a + (sin_a * h / w) if w else 0
    denom2 = sin_a + (cos_a * h / w) if w else 0
    if denom1 <= 0 or denom2 <= 0:
        return img

    aspect = w / h
    max_w = min(w / denom1, h / denom2) * 0.99
    new_w = max(16, int(max_w))
    new_h = max(16, int(round(new_w / aspect)))

    rw, rh = rotated.size
    left = max(0, (rw - new_w) // 2)
    top = max(0, (rh - new_h) // 2)
    right = min(rw, left + new_w)
    bottom = min(rh, top + new_h)

    return rotated.crop((left, top, right, bottom)).resize((w, h), Image.Resampling.LANCZOS)


def adjust_shadows_highlights(img: Image.Image, shadows_val: float, highlights_val: float) -> Image.Image:
    if shadows_val == 0 and highlights_val == 0:
        return img
    arr = np.array(img, dtype=np.float32) / 255.0
    lum = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    shadow_mask = np.clip(1.0 - lum * 2.0, 0.0, 1.0)[:, :, np.newaxis]
    highlight_mask = np.clip(lum * 2.0 - 1.0, 0.0, 1.0)[:, :, np.newaxis]
    arr = arr + (shadows_val / 100.0 * shadow_mask) + (highlights_val / 100.0 * highlight_mask)
    return Image.fromarray(np.clip(arr * 255.0, 0.0, 255.0).astype(np.uint8), mode="RGB")


def apply_warmth_and_tint(img: Image.Image, warmth_delta: float, tint_delta: float = 0.0) -> Image.Image:
    if abs(warmth_delta) < 0.001 and abs(tint_delta) < 0.001:
        return img
    arr = np.array(img, dtype=np.float32)
    arr[:, :, 0] = np.clip(arr[:, :, 0] * (1.0 + warmth_delta), 0, 255)
    arr[:, :, 1] = np.clip(arr[:, :, 1] * (1.0 + tint_delta), 0, 255)
    arr[:, :, 2] = np.clip(arr[:, :, 2] * (1.0 - warmth_delta), 0, 255)
    return Image.fromarray(arr.astype(np.uint8), mode="RGB")


def apply_soft_vignette(img: Image.Image, strength_pct: int) -> Image.Image:
    if strength_pct == 0:
        return img
    w, h = img.size
    mask = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(mask)
    pad_x = max(1, int(w * 0.14))
    pad_y = max(1, int(h * 0.14))
    draw.ellipse((-pad_x, -pad_y, w + pad_x, h + pad_y), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(1, min(w, h) // 8)))
    edge_mask = ImageOps.invert(mask)

    factor = min(0.18, abs(strength_pct) / 100.0)
    overlay_color = (0, 0, 0) if strength_pct > 0 else (255, 255, 255)
    overlay = Image.new("RGB", (w, h), overlay_color)
    alpha = edge_mask.point(lambda p: int(p * factor))
    return Image.composite(overlay, img, alpha)


def apply_filter_preset(img: Image.Image, filter_name: str, intensity_pct: int) -> Image.Image:
    intensity = max(0.0, min(1.0, intensity_pct / 100.0))
    if intensity <= 0.0:
        return img

    filtered = img.copy()
    if filter_name == "golden":
        filtered = ImageEnhance.Color(filtered).enhance(1.14)
        filtered = apply_warmth_and_tint(filtered, 0.08, 0.02)
    elif filter_name == "cold_light":
        filtered = ImageEnhance.Brightness(filtered).enhance(1.06)
        filtered = apply_warmth_and_tint(filtered, -0.08, -0.02)
    elif filter_name == "dramatic":
        filtered = ImageEnhance.Contrast(filtered).enhance(1.24)
        filtered = ImageEnhance.Color(filtered).enhance(0.84)
    elif filter_name == "calm":
        filtered = ImageEnhance.Contrast(filtered).enhance(0.90)
        filtered = ImageEnhance.Brightness(filtered).enhance(1.06)
    elif filter_name == "warm_contrast":
        filtered = ImageEnhance.Contrast(filtered).enhance(1.16)
        filtered = apply_warmth_and_tint(filtered, 0.06, 0.01)
    elif filter_name == "bright_cool":
        filtered = ImageEnhance.Brightness(filtered).enhance(1.12)
        filtered = ImageEnhance.Color(filtered).enhance(0.92)
    elif filter_name == "ray":
        filtered = ImageEnhance.Brightness(filtered).enhance(1.10)
        filtered = filtered.filter(ImageFilter.GaussianBlur(radius=0.5))
    elif filter_name == "perforation":
        filtered = ImageEnhance.Color(filtered).enhance(0.82)
        filtered = ImageEnhance.Contrast(filtered).enhance(1.12)
        arr = np.array(filtered, dtype=np.int16)
        noise = np.random.randint(-4, 5, size=arr.shape, dtype=np.int16)
        filtered = Image.fromarray(np.clip(arr + noise, 0, 255).astype(np.uint8), mode="RGB")

    return Image.blend(img, filtered, intensity)


def apply_visual_uniqueness(img: Image.Image) -> Image.Image:
    out = img.convert("RGB")

    w, h = out.size
    left_crop = random.randint(0, max(1, int(w * 0.01)))
    right_crop = random.randint(0, max(1, int(w * 0.01)))
    top_crop = random.randint(0, max(1, int(h * 0.01)))
    bottom_crop = random.randint(0, max(1, int(h * 0.01)))
    if (left_crop + right_crop + top_crop + bottom_crop) > 0:
        if w - (left_crop + right_crop) > 32 and h - (top_crop + bottom_crop) > 32:
            out = out.crop((left_crop, top_crop, w - right_crop, h - bottom_crop)).resize(
                (w, h), Image.Resampling.LANCZOS
            )

    angle = random.uniform(0.25, 0.9) * random.choice([-1, 1])
    out = safe_rotate_and_crop(out, angle)

    out = ImageEnhance.Brightness(out).enhance(1.0 + random.uniform(-0.07, 0.07))
    out = ImageEnhance.Contrast(out).enhance(1.0 + random.uniform(-0.08, 0.10))
    out = ImageEnhance.Color(out).enhance(1.0 + random.uniform(-0.08, 0.10))
    out = ImageEnhance.Sharpness(out).enhance(1.0 + random.uniform(-0.06, 0.12))
    out = adjust_shadows_highlights(out, random.uniform(-14.0, 14.0), random.uniform(-14.0, 14.0))
    out = apply_warmth_and_tint(out, random.uniform(-0.05, 0.05), random.uniform(-0.025, 0.025))

    if random.random() < 0.65:
        out = apply_soft_vignette(out, random.randint(-15, 15))

    filters = [
        "golden",
        "cold_light",
        "dramatic",
        "calm",
        "warm_contrast",
        "bright_cool",
        "ray",
        "perforation",
    ]
    out = apply_filter_preset(out, random.choice(filters), random.randint(45, 80))
    return out


# =====================================================================
# --- 3 РАЗНЫХ ПРИНЦИПА ЦИФРОВОЙ УНИКАЛИЗАЦИИ ---
# =====================================================================
def digital_principle_1_noise_lanczos(img: Image.Image) -> bytes:
    w, h = img.size
    dw = random.choice([-3, -2, -1, 1, 2, 3])
    dh = random.choice([-3, -2, -1, 1, 2, 3])
    out = img.resize((max(16, w + dw), max(16, h + dh)), Image.Resampling.LANCZOS)

    arr = np.array(out, dtype=np.int16)
    noise = np.random.randint(-4, 5, size=arr.shape, dtype=np.int16)
    out = Image.fromarray(np.clip(arr + noise, 0, 255).astype(np.uint8), mode="RGB")

    quality = random.randint(85, 91)
    exif_bytes = generate_random_exif(profile_id=0)
    buf = io.BytesIO()
    save_kwargs = {
        "format": "JPEG",
        "quality": quality,
        "subsampling": 0,
        "optimize": True,
        "progressive": False,
    }
    if exif_bytes:
        save_kwargs["exif"] = exif_bytes

    try:
        out.save(buf, **save_kwargs)
    except Exception:
        save_kwargs.pop("exif", None)
        out.save(buf, **save_kwargs)
    buf.seek(0)
    return buf.read()


def digital_principle_2_ycbcr_bicubic(img: Image.Image) -> bytes:
    w, h = img.size
    dw = random.choice([-3, -2, -1, 1, 2, 3])
    dh = random.choice([-3, -2, -1, 1, 2, 3])
    out = img.resize((max(16, w + dw), max(16, h + dh)), Image.Resampling.BICUBIC)
    out = out.convert("YCbCr").convert("RGB")

    quality = random.randint(88, 94)
    exif_bytes = generate_random_exif(profile_id=1)
    buf = io.BytesIO()
    save_kwargs = {
        "format": "JPEG",
        "quality": quality,
        "subsampling": 1,
        "optimize": False,
        "progressive": False,
    }
    if exif_bytes:
        save_kwargs["exif"] = exif_bytes

    try:
        out.save(buf, **save_kwargs)
    except Exception:
        save_kwargs.pop("exif", None)
        out.save(buf, **save_kwargs)
    buf.seek(0)
    return buf.read()


def digital_principle_3_reencode_progressive(img: Image.Image) -> bytes:
    w, h = img.size
    dw = random.choice([-3, -2, -1, 1, 2, 3])
    dh = random.choice([-3, -2, -1, 1, 2, 3])
    out = img.resize((max(16, w + dw), max(16, h + dh)), Image.Resampling.HAMMING)

    temp_buf = io.BytesIO()
    out.save(temp_buf, format="JPEG", quality=random.randint(84, 90), subsampling=2)
    temp_buf.seek(0)
    with Image.open(temp_buf) as reopened:
        out = reopened.convert("RGB")

    quality = random.randint(86, 93)
    exif_bytes = generate_random_exif(profile_id=2)
    buf = io.BytesIO()
    save_kwargs = {
        "format": "JPEG",
        "quality": quality,
        "subsampling": 0,
        "optimize": True,
        "progressive": True,
    }
    if exif_bytes:
        save_kwargs["exif"] = exif_bytes

    try:
        out.save(buf, **save_kwargs)
    except Exception:
        save_kwargs.pop("exif", None)
        out.save(buf, **save_kwargs)
    buf.seek(0)
    return buf.read()


DIGITAL_METHODS = [
    (0, digital_principle_1_noise_lanczos),
    (1, digital_principle_2_ycbcr_bicubic),
    (2, digital_principle_3_reencode_progressive),
]


def build_balanced_method_schedule(total_items: int) -> list[tuple[int, callable]]:
    if total_items <= 0:
        return []
    num_methods = len(DIGITAL_METHODS)
    base_count, remainder = divmod(total_items, num_methods)
    schedule: list[tuple[int, callable]] = []
    for idx, pair in enumerate(DIGITAL_METHODS):
        count = base_count + (1 if idx < remainder else 0)
        schedule.extend([pair] * count)
    random.shuffle(schedule)
    return schedule


# =====================================================================
# --- ОДНО СООБЩЕНИЕ ПОД TDATA -> ПРОКСИ -> КАРТА -> КУПИТЬ -> ПРОВЕРКА ---
# =====================================================================
def tdata_keyboard(session: ActiveTdataSession) -> InlineKeyboardMarkup:
    jid = session.job_id
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💳 Купить премку", callback_data=f"td:buy:{jid}"),
                InlineKeyboardButton(text="🔄 Куплена / Далее", callback_data=f"td:confirm:{jid}"),
            ],
            [
                InlineKeyboardButton(text="⚠️ Ошибка", callback_data=f"td:err:{jid}"),
                InlineKeyboardButton(text="⏭ Пропустить", callback_data=f"td:skip:{jid}"),
            ],
            [
                InlineKeyboardButton(text="⏹ Стоп", callback_data=f"td:stop:{jid}"),
            ],
        ]
    )


def cancel_proxy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отменить архив", callback_data="td:cancel_proxy")]
        ]
    )


def format_tdata_card(session: ActiveTdataSession, extra_line: str = "") -> str:
    done_cnt = sum(1 for t in session.tasks if t.status == "done")
    err_cnt = sum(1 for t in session.tasks if t.status == "error")
    total_cnt = len(session.tasks)

    if session.current_idx >= total_cnt:
        lines = [
            f"🏁 <b>Архив tdata завершён:</b> <code>{session.archive_name}</code>",
            f"Итог: ✅ Куплено {done_cnt} | ⚠️ Ошибок {err_cnt} | Всего: {total_cnt}",
        ]
        if extra_line:
            lines.append(extra_line)
        return "\n".join(lines)

    task = session.tasks[session.current_idx]
    slot = session.card_slots.get(task.card_alias)
    card_state_str = f"<code>{task.card_alias}</code>"
    if slot and slot.card_mask:
        card_state_str += (
            f" ({slot.card_mask} | {slot.exp_date} | CVV:{slot.cvv_len}зн., "
            f"{slot.used_count}/{ACCOUNTS_PER_CARD})"
        )
    else:
        card_state_str += f" (не задана, слот 0/{ACCOUNTS_PER_CARD})"

    fp = task.fingerprint or {}
    fp_line = (
        f"🧬 <b>Отпечаток:</b> <code>{fp.get('fp_id', '-')}</code> | "
        f"{fp.get('device_model', '-')} | {fp.get('system_version', '-')} | "
        f"{fp.get('app_version', '-')} | {fp.get('system_lang_code', '-')} | "
        f"{fp.get('timezone', '-')} | {fp.get('screen_resolution', '-')}"
    )

    lines = [
        f"📦 <b>Архив tdata:</b> <code>{session.archive_name}</code> ({session.current_idx + 1}/{total_cnt})",
        f"📊 Прогресс: ✅ {done_cnt} | ⚠️ {err_cnt}",
        f"💳 <b>Карта:</b> {card_state_str}",
        f"🌐 <b>Прокси:</b> <code>{task.proxy_url}</code>",
        f"🗂 <b>Аккаунт:</b> <code>{task.label}</code>",
        fp_line,
        f"📌 <b>Статус:</b> <code>{task.status}</code>",
    ]
    if task.last_error:
        lines.append(f"❗ <b>Примечание:</b> {task.last_error}")
    if extra_line:
        lines.append(extra_line)
    return "\n".join(lines)


async def edit_session_msg(session: ActiveTdataSession, text: str, with_buttons: bool = True) -> None:
    try:
        await bot.edit_message_text(
            chat_id=session.chat_id,
            message_id=session.status_msg_id,
            text=text,
            parse_mode="HTML",
            reply_markup=tdata_keyboard(session) if with_buttons else None,
        )
    except Exception:
        pass


def move_to_next_tdata(session: ActiveTdataSession) -> bool:
    while session.current_idx < len(session.tasks):
        cur = session.tasks[session.current_idx]
        if cur.status not in ("done", "error", "skipped"):
            cur.status = "ready_to_buy"
            save_tdata_state(session.tasks, session.archive_name)
            return True
        session.current_idx += 1
    return False


# =====================================================================
# --- СБОРКА И ОТПРАВКА АРХИВА УНИКАЛИЗАЦИИ ---
# =====================================================================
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

    total_planned = len(decoded_images) * copies
    method_schedule = build_balanced_method_schedule(total_planned)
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
        doc = BufferedInputFile(zip_buffer.read(), filename=archive_filename)
        await bot.send_document(
            chat_id=chat_id,
            document=doc,
            caption=(
                f"✅ Готово! Фото: <b>{saved_count}</b>\n"
                f"3 цифровых принципа + разные подписи + визуал + новые EXIF."
            ),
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
        raw = downloaded.read() if hasattr(downloaded, "read") else bytes(downloaded)
        result.append(raw)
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
# --- ХЕНДЛЕРЫ ---
# =====================================================================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Привет! Кинь фото или альбом — верну архив с уникализированными копиями.\n"
        "Скинь список имён текстом — заменю от 15% до 75% визуально одинаковых букв.\n"
        "Скинь <code>.zip</code> с <code>tdata</code> — прочитаю архив, запрошу прокси и проведу по очереди (1 карта на 3 аккаунта).",
        parse_mode="HTML",
    )


@dp.message(F.document)
async def on_zip_document(message: Message):
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".zip"):
        return

    chat_id = message.chat.id
    status_msg = await message.reply("📦 Читаю архив с tdata...")

    archive_name = Path(doc.file_name).stem
    local_zip = UPLOAD_DIR / f"{archive_name}_{uuid.uuid4().hex[:6]}.zip"

    try:
        tg_file = await bot.get_file(doc.file_id)
        await bot.download_file(tg_file.file_path, destination=local_zip)
        entries = unpack_and_collect_tdata(local_zip)

        if not entries:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=status_msg.message_id,
                text=f"⚠️ В архиве <code>{doc.file_name}</code> не найдено папок/сессий <code>tdata</code>.",
                parse_mode="HTML",
            )
            return

        pending_proxy_jobs[chat_id] = PendingProxyJob(
            chat_id=chat_id,
            status_msg_id=status_msg.message_id,
            archive_name=archive_name,
            archive_path=local_zip,
            tdata_entries=entries,
        )

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg.message_id,
            text=(
                f"📦 <b>Архив tdata прочитан:</b> <code>{doc.file_name}</code>\n"
                f"Найдено аккаунтов/папок: <b>{len(entries)}</b>\n\n"
                f"Отправь прокси для этого архива (любой формат: <code>scheme://user:pass@host:port</code>, "
                f"<code>user:pass@host:port</code>, <code>host:port:user:pass</code>, <code>host:port</code>):"
            ),
            parse_mode="HTML",
            reply_markup=cancel_proxy_keyboard(),
        )
    except Exception as exc:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg.message_id,
            text=f"⚠️ Ошибка при чтении архива: <code>{exc}</code>",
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

    if chat_id in pending_proxy_jobs:
        job = pending_proxy_jobs.pop(chat_id)
        try:
            await message.delete()
        except Exception:
            pass

        try:
            parsed = parse_proxy_string(raw_text)
        except Exception as exc:
            pending_proxy_jobs[chat_id] = job
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=job.status_msg_id,
                text=(
                    f"❌ <b>Неверный формат прокси:</b> <code>{exc}</code>\n"
                    f"Аккаунтов в архиве <code>{job.archive_name}</code>: <b>{len(job.tdata_entries)}</b>\n"
                    f"Повтори ввод прокси:"
                ),
                parse_mode="HTML",
                reply_markup=cancel_proxy_keyboard(),
            )
            return

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=job.status_msg_id,
            text=(
                f"🔍 Проверяю прокси <code>{parsed.host}:{parsed.port}</code> "
                f"для архива <code>{job.archive_name}</code>..."
            ),
            parse_mode="HTML",
        )

        ok, info = await check_proxy_tcp(parsed)
        tasks = build_tdata_tasks(
            archive_name=job.archive_name,
            proxy_for_archive=raw_text,
            tdata_entries=job.tdata_entries,
            card_aliases=DEFAULT_CARDS,
            accounts_per_card=ACCOUNTS_PER_CARD,
        )

        if not ok:
            for t in tasks:
                t.status = "error"
                t.last_error = info
            save_tdata_state(tasks, job.archive_name)
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=job.status_msg_id,
                text=(
                    f"❌ <b>Прокси не прошёл проверку:</b> <code>{info}</code>\n"
                    f"Архив: <code>{job.archive_name}</code> ({len(tasks)} tdata)\n"
                    f"Отправь живой прокси для этого архива или скинь новый <code>.zip</code>:"
                ),
                parse_mode="HTML",
                reply_markup=cancel_proxy_keyboard(),
            )
            pending_proxy_jobs[chat_id] = job
            return

        job_id = uuid.uuid4().hex[:8]
        slots: dict[str, CardSlotInfo] = {}
        for t in tasks:
            if t.card_alias not in slots:
                slots[t.card_alias] = CardSlotInfo(card_alias=t.card_alias)

        session = ActiveTdataSession(
            job_id=job_id,
            chat_id=chat_id,
            status_msg_id=job.status_msg_id,
            archive_name=job.archive_name,
            tasks=tasks,
            current_idx=0,
            card_slots=slots,
        )
        move_to_next_tdata(session)
        save_tdata_state(tasks, job.archive_name)
        active_sessions[job_id] = session

        await edit_session_msg(
            session,
            format_tdata_card(
                session,
                extra_line=f"🌐 Прокси жив: <code>{info}</code>. Нажми <b>💳 Купить премку</b>.",
            ),
            with_buttons=True,
        )
        return

    if chat_id in card_input_waiting_chat:
        job_id = card_input_waiting_chat[chat_id]
        try:
            await message.delete()
        except Exception:
            pass

        session = active_sessions.get(job_id)
        if not session or session.current_idx >= len(session.tasks):
            card_input_waiting_chat.pop(chat_id, None)
            return

        task = session.tasks[session.current_idx]
        slot = session.card_slots.setdefault(task.card_alias, CardSlotInfo(card_alias=task.card_alias))

        try:
            mask, exp_str, cvv_len = parse_card_line(raw_text)
        except ValueError as err:
            await edit_session_msg(
                session,
                format_tdata_card(
                    session,
                    extra_line=(
                        f"❌ <b>{err}</b>\n"
                        f"Отправь в формате: <code>4874070032453753 08/29 123</code>"
                    ),
                ),
                with_buttons=True,
            )
            return

        card_input_waiting_chat.pop(chat_id, None)
        session.awaiting_card_input = False
        slot.card_mask = mask
        slot.exp_date = exp_str
        slot.cvv_len = cvv_len
        task.status = "waiting_card_or_push"
        task.last_error = ""
        save_tdata_state(session.tasks, session.archive_name)

        await edit_session_msg(
            session,
            format_tdata_card(
                session,
                extra_line=(
                    f"💳 Карта <code>{task.card_alias}</code> ({mask} | {exp_str}) привязана на {ACCOUNTS_PER_CARD} акка. "
                    f"Подтверди пуш в банке и жми <b>🔄 Куплена / Далее</b>."
                ),
            ),
            with_buttons=True,
        )
        return

    converted = process_names_list(raw_text)
    await message.reply(converted)


@dp.callback_query(F.data == "td:cancel_proxy")
async def cb_cancel_proxy(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    pending_proxy_jobs.pop(chat_id, None)
    card_input_waiting_chat.pop(chat_id, None)
    try:
        await callback.message.edit_text("🗑 Ожидание прокси для архива tdata отменено.")
    except Exception:
        pass
    await callback.answer()


@dp.callback_query(F.data.startswith("td:"))
async def cb_tdata_action(callback: CallbackQuery):
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer()
        return

    _, action, job_id = parts
    session = active_sessions.get(job_id)
    if not session:
        await callback.answer("Сессия очереди закрыта", show_alert=False)
        return

    if session.busy_pause:
        await callback.answer("Идёт пауза между аккаунтами...", show_alert=False)
        return

    if session.current_idx >= len(session.tasks):
        await callback.answer("Очередь уже завершена")
        return

    task = session.tasks[session.current_idx]
    slot = session.card_slots.setdefault(task.card_alias, CardSlotInfo(card_alias=task.card_alias))

    if action == "stop":
        card_input_waiting_chat.pop(session.chat_id, None)
        save_tdata_state(session.tasks, session.archive_name)
        active_sessions.pop(job_id, None)
        await edit_session_msg(
            session,
            format_tdata_card(session, extra_line="⏹ <b>Очередь остановлена.</b>"),
            with_buttons=False,
        )
        await callback.answer("Остановлено")
        return

    if action == "buy":
        if not slot.card_mask or slot.used_count >= ACCOUNTS_PER_CARD:
            session.awaiting_card_input = True
            card_input_waiting_chat[session.chat_id] = job_id
            await callback.answer("Введи карту: Номер MM/YY CVV")
            await edit_session_msg(
                session,
                format_tdata_card(
                    session,
                    extra_line=(
                        f"⌨️ Отправь данные для <code>{task.card_alias}</code> в формате "
                        f"<code>Номер MM/YY CVV</code> (сообщение удалится автоматически)."
                    ),
                ),
                with_buttons=True,
            )
            return

        task.status = "waiting_card_or_push"
        task.last_error = ""
        save_tdata_state(session.tasks, session.archive_name)
        await callback.answer("Подтверди пуш в банке")
        await edit_session_msg(
            session,
            format_tdata_card(
                session,
                extra_line=(
                    f"📲 Оплата по <code>{task.card_alias}</code> ({slot.card_mask} | {slot.exp_date}). "
                    f"Подтверди пуш в банке и жми <b>🔄 Куплена / Далее</b>."
                ),
            ),
            with_buttons=True,
        )
        return

    if action == "confirm":
        session.busy_pause = True
        await callback.answer("Премка засчитана, продолжаю...")
        task.status = "done"
        task.last_error = ""
        slot.used_count += 1
        session.current_idx += 1
        save_tdata_state(session.tasks, session.archive_name)

        has_next = move_to_next_tdata(session)
        if not has_next:
            session.busy_pause = False
            active_sessions.pop(job_id, None)
            await edit_session_msg(
                session,
                format_tdata_card(session, extra_line="✅ <b>Премка куплена! Все аккаунты пройдены.</b>"),
                with_buttons=False,
            )
            return

        pause = random.uniform(MIN_PAUSE, MAX_PAUSE)
        await edit_session_msg(
            session,
            format_tdata_card(
                session,
                extra_line=f"✅ <b>Премка куплена!</b> Пауза <code>{pause:.1f}s</code> перед следующим...",
            ),
            with_buttons=False,
        )
        await asyncio.sleep(pause)
        session.busy_pause = False
        await edit_session_msg(
            session,
            format_tdata_card(session, extra_line="✅ <b>Премка куплена!</b> Перешли к следующему аккаунту."),
            with_buttons=True,
        )
        return

    if action == "err":
        session.busy_pause = True
        await callback.answer("Отмечено как ошибка")
        task.status = "error"
        task.last_error = "Ошибка оплаты / пуша"
        session.current_idx += 1
        save_tdata_state(session.tasks, session.archive_name)

        has_next = move_to_next_tdata(session)
        session.busy_pause = False
        if not has_next:
            active_sessions.pop(job_id, None)
            await edit_session_msg(session, format_tdata_card(session), with_buttons=False)
            return
        await edit_session_msg(session, format_tdata_card(session), with_buttons=True)
        return

    if action == "skip":
        session.busy_pause = True
        await callback.answer("Пропущено")
        task.status = "skipped"
        task.last_error = "Пропущено"
        session.current_idx += 1
        save_tdata_state(session.tasks, session.archive_name)

        has_next = move_to_next_tdata(session)
        session.busy_pause = False
        if not has_next:
            active_sessions.pop(job_id, None)
            await edit_session_msg(session, format_tdata_card(session), with_buttons=False)
            return
        await edit_session_msg(session, format_tdata_card(session), with_buttons=True)


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
