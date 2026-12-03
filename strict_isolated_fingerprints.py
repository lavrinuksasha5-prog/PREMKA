import hashlib
import json
import os
import random
from dataclasses import dataclass, asdict
from pathlib import Path


@dataclass
class IsolatedFingerprint:
    acc_slot: int
    fp_id: str
    platform: str
    device_model: str
    system_version: str
    app_version: str
    lang_code: str
    system_lang_code: str
    timezone: str
    screen_resolution: str
    client_build: str
    user_agent: str


PLATFORMS = ["desktop", "ios", "android"]

DESKTOP_MODELS = [
    "Precision-7680", "ThinkPad-X1C12", "ZBook-Fury16", "Blade-16-RTX",
    "ProArt-P16", "Legion-9i", "XPS-15-9530", "Pavilion-Aero-13",
    "IdeaPad-Pro-5", "Prestige-16-AI", "Swift-X-14", "VivoBook-S15",
    "TUF-A15-FA507", "Predator-Helios-16", "Nitro-V15", "OMEN-Transcend-14",
    "Victus-16-R0", "Mac-Studio-M2", "iMac-24-M3", "Mac-Mini-M4",
]
DESKTOP_OS = [
    "Windows 11 Pro 24H2 (26100.2605)",
    "Windows 11 Home 23H2 (22631.4602)",
    "Windows 10 Enterprise 22H2 (19045.5247)",
    "macOS Sequoia 15.1.1 (24B91)",
    "macOS Sonoma 14.7.1 (23H222)",
    "Ubuntu 24.04.1 LTS (6.8.0-49)",
]
DESKTOP_APPS = [
    "5.8.3 x64", "5.8.2 x64", "5.7.2 x64", "5.6.3 x64", "5.5.2 x64",
    "5.8.3 arm64", "5.7.1 arm64", "5.6.1 x64",
]

IOS_MODELS = [
    "iPhone16,1", "iPhone16,2", "iPhone15,2", "iPhone15,3",
    "iPhone14,2", "iPhone14,3", "iPhone14,7", "iPhone14,8",
    "iPad14,3", "iPad14,5", "iPad13,18", "iPad16,3",
]
IOS_OS = [
    "18.1.1 (22B91)", "18.2 (22C152)", "18.0.1 (22A3370)",
    "17.7.2 (21H221)", "17.6.1 (21G93)", "18.1 (22B83)",
]
IOS_APPS = ["11.4 (28910)", "11.4.1 (29004)", "11.3.1 (28741)", "11.2.2 (28512)"]

ANDROID_MODELS = [
    "SM-S928B", "SM-S926B", "SM-S921B", "SM-S918B", "SM-A556B", "SM-A356B",
    "Pixel 9 Pro XL", "Pixel 9 Pro", "Pixel 8 Pro", "Pixel 8a", "Pixel 7a",
    "24030PN60G", "23127PN0CG", "CPH2581", "V2307",
]
ANDROID_OS = [
    "SDK 34 (14 UP1A.231005.007)",
    "SDK 34 (14 TQ3A.230805.001.B2)",
    "SDK 35 (15 AP3A.240905.015.A2)",
    "SDK 33 (13 TP1A.220624.014)",
]
ANDROID_APPS = ["11.4.0 (5421)", "11.3.2 (5398)", "11.2.1 (5364)", "11.4.1 (5432)"]

LOCALES = [
    ("en", "en-US"), ("en", "en-GB"), ("en", "en-CA"), ("en", "en-AU"),
    ("de", "de-DE"), ("de", "de-AT"), ("de", "de-CH"),
    ("pl", "pl-PL"), ("fr", "fr-FR"), ("es", "es-ES"), ("it", "it-IT"),
    ("nl", "nl-NL"), ("cs", "cs-CZ"), ("pt", "pt-PT"), ("sv", "sv-SE"),
    ("uk", "uk-UA"), ("ru", "ru-RU"),
]

TIMEZONES = [
    "UTC-08:00", "UTC-05:00", "UTC-04:00", "UTC+00:00", "UTC+01:00",
    "UTC+02:00", "UTC+03:00", "UTC+04:00", "UTC+05:00", "UTC+09:00",
]

RESOLUTIONS = [
    "1920x1080", "2560x1440", "3840x2160", "1728x1117", "1512x982", "1366x768",
    "1179x2556", "1290x2796", "1320x2868", "1170x2532",
    "1440x3120", "1080x2400", "1280x2856", "1220x2712",
]


def _pick_distinct(rng: random.Random, pool: list[str], used: set[str]) -> str:
    available = [x for x in pool if x not in used]
    choice = rng.choice(available if available else pool)
    used.add(choice)
    return choice


def generate_batch_isolated_fingerprints(count: int, archive_tag: str = "") -> list[IsolatedFingerprint]:
    """
    Генерирует для каждого аккаунта в пачке набор неповторяющихся параметров
    без общих шаблонов и совпадений внутри одной пачки.
    """
    rng = random.Random(os.urandom(32))
    used_models: set[str] = set()
    used_os: set[str] = set()
    used_apps: set[str] = set()
    used_locales: set[tuple[str, str]] = set()
    used_tz: set[str] = set()
    used_res: set[str] = set()
    used_ids: set[str] = set()

    fingerprints: list[IsolatedFingerprint] = []

    for idx in range(count):
        platform = PLATFORMS[(idx + rng.randint(0, 2)) % len(PLATFORMS)]

        if platform == "desktop":
            base_model = _pick_distinct(rng, DESKTOP_MODELS, used_models)
            model = f"{base_model}-{rng.randint(1000, 9999)}"
            os_ver = _pick_distinct(rng, DESKTOP_OS, used_os)
            app_ver = _pick_distinct(rng, DESKTOP_APPS, used_apps)
        elif platform == "ios":
            model = _pick_distinct(rng, IOS_MODELS, used_models)
            os_ver = _pick_distinct(rng, IOS_OS, used_os)
            app_ver = _pick_distinct(rng, IOS_APPS, used_apps)
        else:
            model = _pick_distinct(rng, ANDROID_MODELS, used_models)
            os_ver = _pick_distinct(rng, ANDROID_OS, used_os)
            app_ver = _pick_distinct(rng, ANDROID_APPS, used_apps)

        avail_locales = [loc for loc in LOCALES if loc not in used_locales]
        lang, sys_lang = rng.choice(avail_locales if avail_locales else LOCALES)
        used_locales.add((lang, sys_lang))

        tz = _pick_distinct(rng, TIMEZONES, used_tz)
        res = _pick_distinct(rng, RESOLUTIONS, used_res)

        build_code = f"bld_{rng.randbytes(4).hex()}"
        raw_entropy = f"{archive_tag}|{idx}|{model}|{os_ver}|{app_ver}|{lang}|{tz}|{res}|{build_code}|{os.urandom(16).hex()}"
        fp_id = hashlib.sha256(raw_entropy.encode("utf-8")).hexdigest()[:14]
        while fp_id in used_ids:
            fp_id = hashlib.sha256(f"{fp_id}|{os.urandom(8).hex()}".encode("utf-8")).hexdigest()[:14]
        used_ids.add(fp_id)

        ua = f"{platform.capitalize()}/{app_ver} ({model}; {os_ver}; {sys_lang}; {tz}; {res}; {build_code})"

        fingerprints.append(
            IsolatedFingerprint(
                acc_slot=idx + 1,
                fp_id=fp_id,
                platform=platform,
                device_model=model,
                system_version=os_ver,
                app_version=app_ver,
                lang_code=lang,
                system_lang_code=sys_lang,
                timezone=tz,
                screen_resolution=res,
                client_build=build_code,
                user_agent=ua,
            )
        )

    return fingerprints


def save_isolated_fingerprints(path: Path, items: list[IsolatedFingerprint]) -> None:
    path.write_text(
        json.dumps([asdict(item) for item in items], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
