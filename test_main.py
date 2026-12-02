from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from main import (
    BatchRequest,
    app,
    closest_resolution,
    parse_batch_urls,
    write_batch_reports,
)

client = TestClient(app)


def test_health() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_info_rejects_non_tiktok_url() -> None:
    response = client.post("/api/info", json={"url": "https://example.com/video"})
    assert response.status_code == 422


def test_download_rejects_invalid_format() -> None:
    response = client.post(
        "/api/download",
        json={"url": "https://www.tiktok.com/@creator/video/123", "format": "wav"},
    )
    assert response.status_code == 422


def test_closest_resolution_prefers_nearest_available_height() -> None:
    info = {"formats": [{"vcodec": "h264", "height": 720}, {"vcodec": "h264", "height": 1080}]}
    assert closest_resolution(info, 480) == 720
    assert closest_resolution(info, 720) == 720
    assert closest_resolution(info, 900) == 1080


def test_batch_links_accept_mixed_separators_and_remove_duplicates() -> None:
    payload = BatchRequest(
        project_name="Test project",
        links=(
            "https://www.tiktok.com/@a/video/1, "
            "https://www.tiktok.com/@b/video/2\n"
            "https://www.tiktok.com/@a/video/1"
        ),
    )
    assert parse_batch_urls(payload) == [
        "https://www.tiktok.com/@a/video/1",
        "https://www.tiktok.com/@b/video/2",
    ]


def test_batch_links_are_not_limited_to_ten_urls() -> None:
    urls = [f"https://www.tiktok.com/@creator/video/{index}" for index in range(11)]
    assert parse_batch_urls(BatchRequest(project_name="Large project", urls=urls)) == urls


def test_batch_archive_download_returns_zip(monkeypatch, tmp_path) -> None:
    archive = tmp_path / "batch.zip"
    archive.write_bytes(b"zip-content")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "test-password")
    monkeypatch.setattr(main, "schedule_archive_cleanup", lambda _: None)
    main.batch_jobs["test-job"] = {
        "status": "completed",
        "archive_path": str(archive),
        "project_name": "Test project",
    }
    try:
        response = client.get(
            "/api/batch/test-job/download",
            headers={"X-Admin-Password": "test-password"},
        )
        assert response.status_code == 200
        assert response.content == b"zip-content"
    finally:
        main.batch_jobs.pop("test-job", None)


def test_batch_ranking_reports_are_created(tmp_path) -> None:
    first = tmp_path / "Project 01.mp4"
    second = tmp_path / "Project 02.mp4"
    first.write_bytes(b"first")
    second.write_bytes(b"second")

    ranking = write_batch_reports(
        tmp_path,
        "Project",
        completed={1, 2},
        files_by_number={1: first, 2: second},
        urls=[
            "https://www.tiktok.com/@creator/video/1",
            "https://www.tiktok.com/@creator/video/2",
        ],
        metadata_by_number={
            1: {"title": "First", "view_count": 100, "like_count": 30},
            2: {"title": "Second", "view_count": 250, "like_count": 80},
        },
        failures={},
    )

    assert ranking["highest_views"]["filename"] == "Project 02.mp4"
    assert ranking["highest_likes"]["filename"] == "Project 02.mp4"
    assert (tmp_path / "Project - ranking.csv").is_file()
    assert (tmp_path / "Project - ranking.txt").is_file()


def test_mp4_audio_is_normalized_to_aac_without_reencoding_video(monkeypatch, tmp_path) -> None:
    media = tmp_path / "video.mp4"
    media.write_bytes(b"original")
    ffmpeg_args = []

    def fake_run(args, **kwargs):
        if args[0] == "ffmpeg":
            ffmpeg_args.extend(args)
            Path(args[-1]).write_bytes(b"normalized")
        codec = "aac" if args[0] == "ffprobe" and ".normalized." in args[-1] else "opus"
        return main.subprocess.CompletedProcess(
            args,
            0,
            stdout=(
                '{"streams":[{"codec_type":"video","codec_name":"h264"},'
                f'{{"codec_type":"audio","codec_name":"{codec}"}}]}}'
            ),
            stderr="",
        )

    monkeypatch.setattr(main.shutil, "which", lambda executable: executable)
    monkeypatch.setattr(main.subprocess, "run", fake_run)

    main.normalize_mp4_audio(media)

    assert media.read_bytes() == b"normalized"
    assert "-c:v" in ffmpeg_args and ffmpeg_args[ffmpeg_args.index("-c:v") + 1] == "copy"
    assert "-c:a" in ffmpeg_args and ffmpeg_args[ffmpeg_args.index("-c:a") + 1] == "aac"
    assert "+faststart" in ffmpeg_args


def test_mp4_without_audio_is_rejected(monkeypatch, tmp_path) -> None:
    media = tmp_path / "silent.mp4"
    media.write_bytes(b"video-only")
    monkeypatch.setattr(main.shutil, "which", lambda executable: executable)
    monkeypatch.setattr(
        main.subprocess,
        "run",
        lambda args, **kwargs: main.subprocess.CompletedProcess(
            args,
            0,
            stdout='{"streams":[{"codec_type":"video","codec_name":"h264"}]}',
            stderr="",
        ),
    )

    with pytest.raises(RuntimeError, match="does not contain an audio stream"):
        main.normalize_mp4_audio(media)


def test_mp4_with_aac_audio_skips_ffmpeg(monkeypatch, tmp_path) -> None:
    media = tmp_path / "already-aac.mp4"
    media.write_bytes(b"already-compatible")
    monkeypatch.setattr(main.shutil, "which", lambda executable: executable)

    def fake_run(args, **kwargs):
        assert args[0] == "ffprobe"
        return main.subprocess.CompletedProcess(
            args,
            0,
            stdout='{"streams":[{"codec_type":"video","codec_name":"h264"},'
            '{"codec_type":"audio","codec_name":"aac"}]}',
            stderr="",
        )

    monkeypatch.setattr(main.subprocess, "run", fake_run)

    main.normalize_mp4_audio(media)

    assert media.read_bytes() == b"already-compatible"
