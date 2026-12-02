from __future__ import annotations

import importlib.util
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import yt_dlp
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("tiktok-downloader")

BASE_DIR = Path(__file__).resolve().parent
TEMP_DIR = Path(os.getenv("DOWNLOAD_DIR", str(BASE_DIR / "downloads" / "temp")))
TEMP_DIR.mkdir(parents=True, exist_ok=True)

TIKTOK_HOSTS = {
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
}
COOKIE_FILE = os.getenv("YT_DLP_COOKIE_FILE", "").strip()
COOKIES_FROM_BROWSER = os.getenv("YT_DLP_COOKIES_FROM_BROWSER", "").strip()
API_KEY = os.getenv("API_KEY", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
BATCH_PAUSE_EVERY = 4
BATCH_PAUSE_SECONDS = 3
ARCHIVE_RETENTION_SECONDS = 3600
batch_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="batch")
batch_jobs: dict[str, dict[str, Any]] = {}
batch_jobs_lock = threading.Lock()

app = FastAPI(
    title="Local TikTok Downloader API",
    description="Download publicly available TikTok media using yt-dlp.",
    version="1.0.0",
)


class URLRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def validate_tiktok_url(cls, value: str) -> str:
        value = value.strip()
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Enter a complete HTTP(S) TikTok URL.")
        if not any(hostname == host or hostname.endswith(f".{host}") for host in TIKTOK_HOSTS):
            raise ValueError("Only TikTok URLs are supported.")
        return value


class DownloadRequest(URLRequest):
    format: Literal["mp4", "mp3"] = "mp4"
    resolution: int | None = Field(default=None, ge=144, le=4320)


class BatchRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    links: str | None = None
    project_name: str = Field(..., min_length=1, max_length=80)
    format: Literal["mp4", "mp3"] = "mp4"
    resolution: int | None = Field(default=None, ge=144, le=4320)


async def require_api_key(
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="A valid X-API-Key header is required.")


async def require_admin_password(
    x_admin_password: Annotated[str | None, Header()] = None,
) -> None:
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=503, detail="Batch administration is not configured.")
    if x_admin_password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="A valid X-Admin-Password header is required.")


def base_ydl_options(use_impersonation: bool = True) -> dict[str, Any]:
    options: dict[str, Any] = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 2,
    }
    if use_impersonation and importlib.util.find_spec("curl_cffi") is not None:
        options["impersonate"] = "chrome"
    if COOKIE_FILE:
        options["cookiefile"] = COOKIE_FILE
    if COOKIES_FROM_BROWSER:
        options["cookiesfrombrowser"] = (COOKIES_FROM_BROWSER,)
    return options


def extract_info(url: str) -> dict[str, Any]:
    options = base_ydl_options()
    options["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception:
        if "impersonate" not in options:
            raise
        logger.info("Impersonated request failed; retrying without impersonation.")
        options.pop("impersonate")
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(url, download=False)


def available_formats(info: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in info.get("formats") or []:
        if item.get("vcodec") != "none" and item.get("acodec") != "none":
            result.append(
                {
                    "format_id": item.get("format_id"),
                    "ext": item.get("ext"),
                    "quality": item.get("format_note") or item.get("resolution"),
                    "width": item.get("width"),
                    "height": item.get("height"),
                    "filesize": item.get("filesize") or item.get("filesize_approx"),
                }
            )
    return result


def available_resolutions(info: dict[str, Any]) -> list[int]:
    heights = {
        int(item["height"])
        for item in info.get("formats") or []
        if item.get("vcodec") != "none" and item.get("height")
    }
    return sorted(heights, reverse=True)


def closest_resolution(info: dict[str, Any], requested: int) -> int:
    resolutions = available_resolutions(info)
    if not resolutions:
        raise RuntimeError("No video resolutions are available for this TikTok.")
    return min(resolutions, key=lambda height: (abs(height - requested), -height))


def metadata_payload(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": info.get("id"),
        "title": info.get("title") or info.get("description") or "TikTok video",
        "description": info.get("description"),
        "uploader": info.get("uploader") or info.get("channel"),
        "uploader_id": info.get("uploader_id") or info.get("channel_id"),
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "webpage_url": info.get("webpage_url"),
        "resolutions": available_resolutions(info),
        "formats": available_formats(info),
    }


def media_streams(path: Path) -> list[dict[str, str]]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RuntimeError("FFprobe is required to validate downloaded MP4 audio.")
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_type,codec_name",
                "-of",
                "json",
                str(path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not inspect downloaded media: {exc}") from exc
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("FFprobe returned invalid media information.") from exc
    return data.get("streams", [])


def normalize_mp4_audio(path: Path) -> None:
    streams = media_streams(path)
    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise RuntimeError("The downloaded MP4 does not contain a video stream.")
    audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
    if not audio_streams:
        raise RuntimeError("The downloaded MP4 does not contain an audio stream.")
    if audio_streams[0].get("codec_name") == "aac":
        logger.info("Downloaded MP4 already has AAC audio; skipping audio conversion.")
        return

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to make downloaded MP4 audio compatible.")

    normalized_path = path.with_name(f"{path.stem}.normalized.mp4")
    try:
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-map_metadata",
                "0",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(normalized_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
        after = media_streams(normalized_path)
        if not any(stream.get("codec_type") == "video" for stream in after) or not any(
            stream.get("codec_type") == "audio" and stream.get("codec_name") == "aac"
            for stream in after
        ):
            raise RuntimeError("The finalized MP4 is missing its video or audio stream.")
        normalized_path.replace(path)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not finalize MP4 audio: {exc}") from exc
    finally:
        normalized_path.unlink(missing_ok=True)


def download_media(
    url: str,
    media_format: Literal["mp4", "mp3"],
    requested_resolution: int | None = None,
    output_dir: Path = TEMP_DIR,
) -> Path:
    job_id = uuid.uuid4().hex
    output_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(output_dir / f"{job_id}.%(ext)s")
    options = base_ydl_options()
    format_selectors = ["bestaudio/best"] if media_format == "mp3" else [
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio",
        "best[ext=mp4]/best",
    ]
    if media_format == "mp4" and requested_resolution is not None:
        selected_resolution = closest_resolution(extract_info(url), requested_resolution)
        format_selectors = [
            f"bestvideo[height={selected_resolution}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height={selected_resolution}]+bestaudio",
            f"best[height={selected_resolution}][ext=mp4]/"
            f"best[height={selected_resolution}]/best[ext=mp4]/best",
        ]
        logger.info(
            "Requested %sp; using closest available %sp.",
            requested_resolution,
            selected_resolution,
        )
    options.update(
        {
            "outtmpl": output_template,
        }
    )
    if media_format == "mp4":
        options["merge_output_format"] = "mp4"
    if media_format == "mp3":
        options["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    last_error: Exception | None = None
    selected: Path | None = None
    for format_selector in format_selectors:
        for path in output_dir.glob(f"{job_id}*"):
            path.unlink(missing_ok=True)
        options["format"] = format_selector
        try:
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.download([url])
            except Exception:
                if "impersonate" not in options:
                    raise
                logger.info("Impersonated request failed; retrying without impersonation.")
                options.pop("impersonate")
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.download([url])

            candidates = [
                path
                for path in output_dir.glob(f"{job_id}*")
                if path.is_file() and not path.name.endswith((".part", ".ytdl"))
            ]
            preferred_extension = ".mp3" if media_format == "mp3" else ".mp4"
            preferred = [
                path for path in candidates if path.suffix.lower() == preferred_extension
            ]
            if not preferred:
                raise RuntimeError("yt-dlp did not produce the requested media file.")

            selected = preferred[0]
            if media_format == "mp4":
                normalize_mp4_audio(selected)
            for path in candidates:
                if path != selected:
                    path.unlink(missing_ok=True)
            break
        except Exception as exc:
            last_error = exc
            selected = None
            logger.warning("Download format attempt failed: %s", exc)
    if selected is None:
        for path in output_dir.glob(f"{job_id}*"):
            path.unlink(missing_ok=True)
        if last_error:
            raise RuntimeError(f"Could not create a valid {media_format.upper()} download: {last_error}") from last_error
        raise RuntimeError(f"Could not create a valid {media_format.upper()} download.")
    return selected


def remove_file(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not remove temporary file %s", path)


def schedule_archive_cleanup(path: str) -> None:
    timer = threading.Timer(ARCHIVE_RETENTION_SECONDS, remove_file, args=(path,))
    timer.daemon = True
    timer.start()


def cleanup_expired_archives() -> None:
    cutoff = time.time() - ARCHIVE_RETENTION_SECONDS
    for archive_path in TEMP_DIR.glob("*.zip"):
        try:
            if archive_path.stat().st_mtime < cutoff:
                remove_file(str(archive_path))
        except OSError:
            logger.exception("Could not inspect expired archive %s", archive_path)


def api_error(exc: Exception) -> HTTPException:
    logger.warning("yt-dlp request failed (%s): %r", type(exc).__name__, exc)
    message = str(exc).strip() or f"TikTok could not be processed ({type(exc).__name__})."
    return HTTPException(status_code=502, detail=message[-500:])


def parse_batch_urls(payload: BatchRequest) -> list[str]:
    raw_values = list(payload.urls)
    if payload.links:
        raw_values.append(payload.links)
    tokens = [
        token.strip()
        for value in raw_values
        for token in re.split(r"[\s,]+", value)
        if token.strip()
    ]
    urls: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        try:
            url = URLRequest(url=token).url
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if url not in seen:
            seen.add(url)
            urls.append(url)
    if not urls:
        raise HTTPException(status_code=422, detail="Provide at least one TikTok URL.")
    return urls


def safe_project_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_. -]+", "_", value.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:80] or "TikTok project"


def write_batch_reports(
    work_dir: Path,
    project_name: str,
    completed: set[int],
    files_by_number: dict[int, Path],
    urls: list[str],
    metadata_by_number: dict[int, dict[str, Any]],
    failures: dict[int, str],
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for number in range(1, len(urls) + 1):
        metadata = metadata_by_number.get(number, {})
        views = metadata.get("view_count")
        likes = metadata.get("like_count")
        records.append(
            {
                "number": number,
                "filename": files_by_number[number].name if number in files_by_number else "",
                "views": int(views) if isinstance(views, (int, float)) else None,
                "likes": int(likes) if isinstance(likes, (int, float)) else None,
                "title": metadata.get("title") or metadata.get("description") or "",
                "url": urls[number - 1],
                "status": "downloaded" if number in completed else "failed",
                "error": failures.get(number, ""),
            }
        )

    downloaded = [record for record in records if record["status"] == "downloaded"]
    views_ranking = sorted(
        downloaded,
        key=lambda record: (
            record["views"] is None,
            -(record["views"] if record["views"] is not None else 0),
            record["number"],
        ),
    )
    likes_ranking = sorted(
        downloaded,
        key=lambda record: (
            record["likes"] is None,
            -(record["likes"] if record["likes"] is not None else 0),
            record["number"],
        ),
    )
    view_rank = {record["number"]: rank for rank, record in enumerate(views_ranking, start=1)}
    like_rank = {record["number"]: rank for rank, record in enumerate(likes_ranking, start=1)}

    csv_path = work_dir / f"{project_name} - ranking.csv"
    fieldnames = [
        "view_rank", "like_rank", "number", "filename", "views", "likes",
        "title", "url", "status", "error",
    ]
    with csv_path.open("w", newline="", encoding="utf-8-sig") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
        writer.writeheader()
        csv_records = list(views_ranking)
        csv_records.extend(record for record in records if record["status"] == "failed")
        for record in csv_records:
            writer.writerow(
                {
                    "view_rank": view_rank.get(record["number"], ""),
                    "like_rank": like_rank.get(record["number"], ""),
                    "number": record["number"],
                    "filename": record["filename"],
                    "views": record["views"] if record["views"] is not None else "Unavailable",
                    "likes": record["likes"] if record["likes"] is not None else "Unavailable",
                    "title": record["title"],
                    "url": record["url"],
                    "status": record["status"],
                    "error": record["error"],
                }
            )

    txt_path = work_dir / f"{project_name} - ranking.txt"
    lines = [
        f"Batch ranking: {project_name}",
        "=" * (15 + len(project_name)),
        "",
        "RANKED BY HIGHEST VIEWS",
    ]
    for rank, record in enumerate(views_ranking, start=1):
        views = f"{record['views']:,}" if record["views"] is not None else "Unavailable"
        lines.append(f"{rank}. {record['filename']} — {views} views")
    lines.extend(["", "RANKED BY HIGHEST LIKES"])
    for rank, record in enumerate(likes_ranking, start=1):
        likes = f"{record['likes']:,}" if record["likes"] is not None else "Unavailable"
        lines.append(f"{rank}. {record['filename']} — {likes} likes")
    if failures:
        lines.extend(["", "FAILED DOWNLOADS"])
        for number in sorted(failures):
            lines.append(f"{number}. {urls[number - 1]} — {failures[number]}")
    txt_path.write_text("\n".join(lines), encoding="utf-8")

    def formatted(record: dict[str, Any], rank: int) -> dict[str, Any]:
        return {
            "rank": rank,
            "number": record["number"],
            "filename": record["filename"],
            "views": record["views"],
            "likes": record["likes"],
            "title": record["title"],
            "url": record["url"],
        }

    return {
        "highest_views": formatted(
            views_ranking[0], 1
        ) if views_ranking and views_ranking[0]["views"] is not None else None,
        "highest_likes": formatted(
            likes_ranking[0], 1
        ) if likes_ranking and likes_ranking[0]["likes"] is not None else None,
        "views_ranking": [
            {"rank": rank, "number": record["number"], "filename": record["filename"], "views": record["views"]}
            for rank, record in enumerate(views_ranking, start=1)
        ],
        "likes_ranking": [
            {"rank": rank, "number": record["number"], "filename": record["filename"], "likes": record["likes"]}
            for rank, record in enumerate(likes_ranking, start=1)
        ],
        "csv_file": csv_path.name,
        "txt_file": txt_path.name,
    }


def update_batch(job_id: str, **changes: Any) -> None:
    with batch_jobs_lock:
        batch_jobs[job_id].update(changes)


def run_batch(
    job_id: str,
    urls: list[str],
    project_name: str,
    media_format: Literal["mp4", "mp3"],
    resolution: int | None,
) -> None:
    work_dir = TEMP_DIR / f"batch-{job_id}"
    work_dir.mkdir(parents=True, exist_ok=True)
    completed: set[int] = set()
    failures: dict[int, str] = {}
    files_by_number: dict[int, Path] = {}
    metadata_by_number: dict[int, dict[str, Any]] = {}

    def download_one(number: int, url: str, attempts: int, phase: str) -> bool:
        for attempt in range(1, attempts + 1):
            update_batch(
                job_id,
                current={"number": number, "attempt": attempt, "phase": phase},
                completed_count=len(completed),
                failed_numbers=sorted(failures),
            )
            try:
                path = download_media(url, media_format, resolution, work_dir)
                final_path = work_dir / f"{project_name} {number:02d}{path.suffix.lower()}"
                path.replace(final_path)
                completed.add(number)
                files_by_number[number] = final_path
                try:
                    metadata_by_number[number] = extract_info(url)
                except Exception as metadata_exc:
                    logger.warning(
                        "Could not collect ranking metadata for batch video %s: %s",
                        number,
                        metadata_exc,
                    )
                    metadata_by_number[number] = {}
                failures.pop(number, None)
                update_batch(
                    job_id,
                    completed_count=len(completed),
                    failed_numbers=sorted(failures),
                    last_completed=number,
                )
                if len(completed) % BATCH_PAUSE_EVERY == 0:
                    logger.info(
                        "Pausing batch %s for %s seconds after %s completed downloads",
                        job_id,
                        BATCH_PAUSE_SECONDS,
                        len(completed),
                    )
                    time.sleep(BATCH_PAUSE_SECONDS)
                return True
            except Exception as exc:
                failures[number] = str(exc).strip() or type(exc).__name__
                logger.warning(
                    "Batch video %s failed on attempt %s/%s: %s",
                    number,
                    attempt,
                    attempts,
                    failures[number],
                )
        return False

    try:
        update_batch(job_id, status="running")
        for number, url in enumerate(urls, start=1):
            download_one(number, url, 5, "initial")
        first_failures = sorted(failures)
        for number in first_failures:
            download_one(number, urls[number - 1], 3, "retry")

        ranking = write_batch_reports(
            work_dir,
            project_name,
            completed,
            files_by_number,
            urls,
            metadata_by_number,
            failures,
        )
        successful_files = sorted(work_dir.glob("*"), key=lambda path: path.name)
        archive_base = TEMP_DIR / f"{project_name}-{job_id}"
        archive_path = Path(shutil.make_archive(str(archive_base), "zip", work_dir))
        update_batch(
            job_id,
            status="completed",
            completed_count=len(completed),
            ranking=ranking,
            failed_numbers=sorted(failures),
            failed_details=[
                {"number": number, "error": failures[number]} for number in sorted(failures)
            ],
            current=None,
            download_url=f"/api/batch/{job_id}/download",
            archive_path=str(archive_path),
            has_files=bool(successful_files),
        )
    except Exception as exc:
        logger.exception("Batch %s failed unexpectedly", job_id)
        update_batch(
            job_id,
            status="failed",
            error=str(exc).strip() or type(exc).__name__,
            current=None,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/admin", include_in_schema=False)
def admin_page() -> FileResponse:
    return FileResponse(BASE_DIR / "admin.html")


@app.post("/api/admin/verify")
def verify_admin(_: None = Depends(require_admin_password)) -> dict[str, bool]:
    return {"success": True}


@app.post("/api/info", dependencies=[Depends(require_api_key)])
def info(payload: URLRequest) -> dict[str, Any]:
    try:
        return {"success": True, "data": metadata_payload(extract_info(payload.url))}
    except Exception as exc:
        raise api_error(exc) from exc


@app.post("/api/download", dependencies=[Depends(require_api_key)])
def download(
    payload: DownloadRequest,
    background_tasks: BackgroundTasks,
) -> FileResponse:
    try:
        path = download_media(payload.url, payload.format, payload.resolution)
    except Exception as exc:
        raise api_error(exc) from exc
    filename = f"tiktok-{uuid.uuid4().hex[:8]}.{payload.format}"
    background_tasks.add_task(remove_file, str(path))
    return FileResponse(
        path,
        media_type="video/mp4" if payload.format == "mp4" else "audio/mpeg",
        filename=filename,
        background=background_tasks,
    )


@app.post(
    "/api/batch",
    status_code=202,
    dependencies=[Depends(require_admin_password)],
)
def batch(payload: BatchRequest) -> dict[str, Any]:
    cleanup_expired_archives()
    urls = parse_batch_urls(payload)
    job_id = uuid.uuid4().hex
    project_name = safe_project_name(payload.project_name)
    with batch_jobs_lock:
        batch_jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "total": len(urls),
            "completed_count": 0,
            "failed_numbers": [],
            "failed_details": [],
            "current": None,
            "download_url": None,
            "project_name": project_name,
        }
    batch_executor.submit(
        run_batch,
        job_id,
        urls,
        project_name,
        payload.format,
        payload.resolution,
    )
    return {"success": True, "job_id": job_id, "total": len(urls)}


@app.get(
    "/api/batch/{job_id}",
    dependencies=[Depends(require_admin_password)],
)
def batch_status(job_id: str) -> dict[str, Any]:
    with batch_jobs_lock:
        job = batch_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Batch job was not found.")
        return {key: value for key, value in job.items() if key != "archive_path"}


@app.get(
    "/api/batch/{job_id}/download",
    dependencies=[Depends(require_admin_password)],
)
def batch_download(job_id: str) -> FileResponse:
    cleanup_expired_archives()
    with batch_jobs_lock:
        job = batch_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Batch job was not found.")
        if job.get("status") != "completed":
            raise HTTPException(status_code=409, detail="This batch is not complete.")
        archive_path = Path(job["archive_path"])
    if not archive_path.is_file():
        raise HTTPException(status_code=404, detail="The batch archive is no longer available.")
    schedule_archive_cleanup(str(archive_path))
    return FileResponse(
        archive_path,
        media_type="application/zip",
        filename=f"{safe_project_name(job.get('project_name', 'tiktok-project'))}.zip",
    )


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception):
    logger.exception("Unhandled request error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


app.mount("/", StaticFiles(directory=BASE_DIR, html=True), name="frontend")

