import asyncio
import io
import math
import os
import random
import re
import uuid
import zipfile
from dataclasses import dataclass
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
from vps_client import send_archive_to_vps

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("BOT_TOKEN")
DEFAULT_COPIES = 1
MAX_COPIES = 30
MIN_SWAP_RATIO = 0.15
MAX_SWAP_RATIO = 0.75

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


pending_vps_archives: dict[int, PendingVpsArchive] = {}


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
        "Кинь <code>.zip</code> с аккаунтами/сессиями — запрошу прокси и отправлю пачку на VPS-воркер.\n"
        "Также работают уникализация фото/альбомов и замена гомоглифов в списке имён.",
        parse_mode="HTML",
    )


@dp.message(F.document)
async def on_zip_document(message: Message):
    doc = message.document
    if not doc or not (doc.file_name or "").lower().endswith(".zip"):
        return

    chat_id = message.chat.id
    status_msg = await message.reply("📦 Скачиваю архив для отправки на VPS...")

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

        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=pending.status_msg_id,
            text=f"🚀 Отправляю <code>{pending.archive_name}</code> на VPS...",
            parse_mode="HTML",
        )

        try:
            res = await send_archive_to_vps(
                zip_bytes=pending.zip_bytes,
                filename=pending.archive_name,
                chat_id=chat_id,
                proxy=raw_text,
                ping_bot=True,
            )
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=pending.status_msg_id,
                text=(
                    f"✅ <b>Задача поставлена на VPS!</b>\n"
                    f"📦 Архив: <code>{pending.archive_name}</code>\n"
                    f"🆔 Job ID: <code>{res['job_id']}</code> | В очереди: <code>{res['queued']}</code>"
                ),
                parse_mode="HTML",
            )
        except Exception as exc:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=pending.status_msg_id,
                text=f"❌ <b>Ошибка отправки на VPS:</b> <code>{exc}</code>",
                parse_mode="HTML",
            )
        return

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


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
