from fastapi.testclient import TestClient

from main import app, closest_resolution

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
