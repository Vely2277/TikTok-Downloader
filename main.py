from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import uuid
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
    urls: list[str] = Field(..., min_length=1, max_length=10)

    @field_validator("urls")
    @classmethod
    def validate_urls(cls, values: list[str]) -> list[str]:
        return [URLRequest(url=value).url for value in values]


async def require_api_key(
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="A valid X-API-Key header is required.")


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


def download_media(
    url: str,
    media_format: Literal["mp4", "mp3"],
    requested_resolution: int | None = None,
) -> Path:
    job_id = uuid.uuid4().hex
    output_template = str(TEMP_DIR / f"{job_id}.%(ext)s")
    options = base_ydl_options()
    format_selector = (
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo+bestaudio/best[ext=mp4]/best"
        if media_format == "mp4"
        else "bestaudio/best"
    )
    if media_format == "mp4" and requested_resolution is not None:
        selected_resolution = closest_resolution(extract_info(url), requested_resolution)
        format_selector = (
            f"bestvideo[height={selected_resolution}][ext=mp4]+bestaudio[ext=m4a]/"
            f"bestvideo[height={selected_resolution}]+bestaudio/"
            f"best[height={selected_resolution}][ext=mp4]/"
            f"best[height={selected_resolution}]/"
            f"{format_selector}"
        )
        logger.info(
            "Requested %sp; using closest available %sp.",
            requested_resolution,
            selected_resolution,
        )
    options.update(
        {
            "outtmpl": output_template,
            "format": format_selector,
        }
    )
    if media_format == "mp4":
        options["merge_output_format"] = "mp4"
    if media_format == "mp3":
        options["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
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
    except Exception:
        for path in TEMP_DIR.glob(f"{job_id}*"):
            path.unlink(missing_ok=True)
        raise

    candidates = [
        path
        for path in TEMP_DIR.glob(f"{job_id}*")
        if path.is_file() and not path.name.endswith((".part", ".ytdl"))
    ]
    preferred_extension = ".mp3" if media_format == "mp3" else ".mp4"
    preferred = [path for path in candidates if path.suffix.lower() == preferred_extension]
    if not preferred:
        for path in candidates:
            path.unlink(missing_ok=True)
        raise RuntimeError("yt-dlp did not produce the requested media file.")
    selected = preferred[0]
    for path in candidates:
        if path != selected:
            path.unlink(missing_ok=True)
    return selected


def remove_file(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not remove temporary file %s", path)


def api_error(exc: Exception) -> HTTPException:
    logger.warning("yt-dlp request failed (%s): %r", type(exc).__name__, exc)
    message = str(exc).strip() or f"TikTok could not be processed ({type(exc).__name__})."
    return HTTPException(status_code=502, detail=message[-500:])


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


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


@app.post("/api/batch", dependencies=[Depends(require_api_key)])
def batch(payload: BatchRequest) -> FileResponse:
    archive_id = uuid.uuid4().hex
    work_dir = TEMP_DIR / archive_id
    work_dir.mkdir()
    archive_base = TEMP_DIR / f"tiktok-batch-{archive_id}"
    try:
        for index, url in enumerate(payload.urls, start=1):
            path = download_media(url, "mp4")
            shutil.move(str(path), str(work_dir / f"video-{index}.mp4"))
        archive_path = Path(shutil.make_archive(str(archive_base), "zip", work_dir))
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        for path in TEMP_DIR.glob(f"tiktok-batch-{archive_id}*"):
            path.unlink(missing_ok=True)
        raise api_error(exc) from exc
    shutil.rmtree(work_dir, ignore_errors=True)
    cleanup = BackgroundTasks()
    cleanup.add_task(remove_file, str(archive_path))
    return FileResponse(
        archive_path,
        media_type="application/zip",
        filename="tiktok-videos.zip",
        background=cleanup,
    )


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception):
    logger.exception("Unhandled request error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


app.mount("/", StaticFiles(directory=BASE_DIR, html=True), name="frontend")

