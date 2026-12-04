import asyncio
import os
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
import uvicorn

from archive_proxy_runner import ParsedProxy
from telethon_premium_client import check_session_and_ping_premium_bot

load_dotenv()

WORKER_TOKEN = os.getenv("WORKER_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "8000"))
DEFAULT_API_ID = int(os.getenv("TG_API_ID", "0") or "0")
DEFAULT_API_HASH = os.getenv("TG_API_HASH", "").strip()

BASE_DIR = Path(__file__).resolve().parent
JOBS_DIR = BASE_DIR / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Premium VPS Worker")
job_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
jobs_status: dict[str, dict[str, Any]] = {}


def verify_token(x_worker_token: str | None) -> None:
    if not WORKER_TOKEN or x_worker_token != WORKER_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid worker token")


def _parse_proxy_line(line: str) -> ParsedProxy | None:
    """
    Парсит строку вида:
    socks5://user:pass@host:port или host:port:user:pass или host:port
    """
    raw = line.strip()
    if not raw or raw.startswith("#"):
        return None

    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        scheme = scheme.lower()
        if "@" in rest:
            creds, hostport = rest.rsplit("@", 1)
            username, password = (creds.split(":", 1) + [None])[:2]
        else:
            username, password = None, None
            hostport = rest
        host, port_str = hostport.rsplit(":", 1)
        return ParsedProxy(
            scheme=scheme,
            host=host,
            port=int(port_str),
            username=username,
            password=password,
        )

    parts = raw.split(":")
    if len(parts) == 2:
        return ParsedProxy(scheme="socks5", host=parts[0], port=int(parts[1]), username=None, password=None)
    if len(parts) == 4:
        return ParsedProxy(scheme="socks5", host=parts[0], port=int(parts[1]), username=parts[2], password=parts[3])
    return None


def _load_proxies(extract_dir: Path, fallback_proxy: str | None) -> list[ParsedProxy]:
    proxies: list[ParsedProxy] = []
    for candidate in [extract_dir / "proxies.txt", extract_dir / "proxy.txt"]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                p = _parse_proxy_line(line)
                if p:
                    proxies.append(p)
    if not proxies and fallback_proxy:
        p = _parse_proxy_line(fallback_proxy)
        if p:
            proxies.append(p)
    return proxies


async def notify_railway(callback_url: str | None, payload: dict[str, Any]) -> None:
    if not callback_url:
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            await client.post(
                callback_url,
                json=payload,
                headers={"X-Worker-Token": WORKER_TOKEN},
            )
    except Exception as exc:
        print(f"[NOTIFY ERROR] {exc}")


async def process_single_account(
    session_file: Path,
    json_file: Path | None,
    parsed_proxy: ParsedProxy | None,
    api_id: int,
    api_hash: str,
    ping_bot: bool,
) -> dict[str, Any]:
    if parsed_proxy is None:
        return {
            "account": session_file.stem,
            "ok": False,
            "error": "Не передан прокси (добавь proxies.txt в архив или proxy в задачу)",
            "is_premium": False,
        }
    if not api_id or not api_hash:
        return {
            "account": session_file.stem,
            "ok": False,
            "error": "Не заданы TG_API_ID / TG_API_HASH",
            "is_premium": False,
        }

    res = await check_session_and_ping_premium_bot(
        session_path=str(session_file),
        json_path=str(json_file) if json_file and json_file.exists() else None,
        parsed_proxy=parsed_proxy,
        api_id=api_id,
        api_hash=api_hash,
        ping_bot=ping_bot,
    )
    res["account"] = session_file.stem
    return res


async def worker_loop() -> None:
    while True:
        job = await job_queue.get()
        job_id = job["job_id"]
        extract_dir: Path = job["extract_dir"]
        callback_url: str | None = job.get("callback_url")
        api_id: int = job.get("api_id") or DEFAULT_API_ID
        api_hash: str = job.get("api_hash") or DEFAULT_API_HASH
        ping_bot: bool = job.get("ping_bot", True)

        jobs_status[job_id]["state"] = "running"
        await notify_railway(callback_url, {"job_id": job_id, "state": "running"})

        try:
            session_files = sorted(
                p for p in extract_dir.rglob("*.session") if "__MACOSX" not in p.parts
            )
            proxies = _load_proxies(extract_dir, job.get("proxy"))

            for idx, sess_file in enumerate(session_files):
                json_candidate = sess_file.with_suffix(".json")
                proxy_item = proxies[idx % len(proxies)] if proxies else None

                res = await process_single_account(
                    session_file=sess_file,
                    json_file=json_candidate if json_candidate.exists() else None,
                    parsed_proxy=proxy_item,
                    api_id=api_id,
                    api_hash=api_hash,
                    ping_bot=ping_bot,
                )
                jobs_status[job_id]["results"].append(res)
                await notify_railway(
                    callback_url,
                    {
                        "job_id": job_id,
                        "state": "progress",
                        "index": idx + 1,
                        "total": len(session_files),
                        "result": res,
                    },
                )

            jobs_status[job_id]["state"] = "completed"
            await notify_railway(
                callback_url,
                {
                    "job_id": job_id,
                    "state": "completed",
                    "results": jobs_status[job_id]["results"],
                },
            )
        except Exception as exc:
            jobs_status[job_id]["state"] = "failed"
            jobs_status[job_id]["error"] = str(exc)
            await notify_railway(
                callback_url,
                {"job_id": job_id, "state": "failed", "error": str(exc)},
            )
        finally:
            shutil.rmtree(extract_dir.parent, ignore_errors=True)
            job_queue.task_done()


@app.on_event("startup")
async def on_startup() -> None:
    asyncio.create_task(worker_loop())


@app.get("/health")
async def health(x_worker_token: str | None = Header(default=None)):
    verify_token(x_worker_token)
    return {"ok": True, "queue_size": job_queue.qsize()}


@app.post("/jobs")
async def create_job(
    archive: UploadFile = File(...),
    chat_id: int = Form(...),
    proxy: str | None = Form(default=None),
    api_id: int | None = Form(default=None),
    api_hash: str | None = Form(default=None),
    ping_bot: bool = Form(default=True),
    callback_url: str | None = Form(default=None),
    x_worker_token: str | None = Header(default=None),
):
    verify_token(x_worker_token)

    job_id = str(uuid.uuid4())[:8]
    job_dir = JOBS_DIR / job_id
    extract_dir = job_dir / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    archive_path = job_dir / (archive.filename or "batch.zip")
    archive_path.write_bytes(await archive.read())

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            zf.extractall(extract_dir)
    except zipfile.BadZipFile:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="Invalid ZIP archive")
    finally:
        archive_path.unlink(missing_ok=True)

    jobs_status[job_id] = {
        "job_id": job_id,
        "chat_id": chat_id,
        "state": "queued",
        "results": [],
    }
    await job_queue.put(
        {
            "job_id": job_id,
            "chat_id": chat_id,
            "extract_dir": extract_dir,
            "proxy": proxy,
            "api_id": api_id,
            "api_hash": api_hash,
            "ping_bot": ping_bot,
            "callback_url": callback_url,
        }
    )

    return {"ok": True, "job_id": job_id, "queued": job_queue.qsize()}


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, x_worker_token: str | None = Header(default=None)):
    verify_token(x_worker_token)
    if job_id not in jobs_status:
        raise HTTPException(status_code=404, detail="Job not found")
    return jobs_status[job_id]


if __name__ == "__main__":
    uvicorn.run("worker:app", host="0.0.0.0", port=PORT, reload=False)
