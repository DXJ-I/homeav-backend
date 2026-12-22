from __future__ import annotations
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient


class FakeSource:
    filename = "queued-test.bin"
    media_type = "application/octet-stream"
    size_bytes = 5

    def open(self, start: int = 0):
        yield b"hello"[start:]


def test_download_job_api_is_mounted_with_auth_and_provider_adapters(monkeypatch, tmp_path):
    monkeypatch.setenv("HOMEAV_AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("HOMEAV_DOWNLOAD_JOBS_DB", str(tmp_path / "jobs.sqlite3"))
    monkeypatch.setenv("HOMEAV_DOWNLOAD_DIR", str(tmp_path / "downloads"))

    import app_main
    import download_jobs
    import providers

    paths = {route.path for route in app_main.app.routes}
    assert "/api/v1/providers/download-jobs" in paths
    assert "/api/v1/providers/download-jobs/{media_id}" in paths
    assert "/api/v1/providers/download-jobs/{job_id}/file" in paths
    assert app_main.app.dependency_overrides[download_jobs.get_current_user] is app_main.auth.get_current_user
    assert download_jobs.get_source is providers.get_jellyfin_download_source
    assert download_jobs.get_music_source is providers.get_navidrome_download_source

    monkeypatch.setattr(download_jobs, "store", download_jobs.DownloadJobStore(
        tmp_path / "api-jobs.sqlite3", tmp_path / "api-downloads", workers=1
    ))
    monkeypatch.setattr(download_jobs, "get_source", lambda media_id, user: FakeSource())
    monkeypatch.setitem(app_main.app.dependency_overrides, download_jobs.get_current_user,
                        lambda: SimpleNamespace(id="test-user"))

    with TestClient(app_main.app) as client:
        created = client.post("/api/v1/providers/download-jobs/movie-1")
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        deadline = time.time() + 3
        while time.time() < deadline:
            current = client.get(f"/api/v1/providers/download-jobs/{job_id}")
            assert current.status_code == 200
            if current.json()["status"] == "completed":
                break
            time.sleep(0.01)
        assert current.json()["status"] == "completed"
        assert current.json()["bytes_written"] == 5
        downloaded = client.get(f"/api/v1/providers/download-jobs/{job_id}/file")
        assert downloaded.status_code == 200
        assert downloaded.content == b"hello"
