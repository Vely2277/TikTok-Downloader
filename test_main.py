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
