from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from download_jobs import DownloadJobStore


class FakeSource:
    filename = "safe movie.mp4"
    media_type = "video/mp4"
    size_bytes = 10

    def open(self, start: int = 0):
        yield b"12345"
        yield b"67890"


def wait_for(store: DownloadJobStore, job_id: str, user: str, expected: str):
    deadline = time.time() + 3
    while time.time() < deadline:
        job = store.get(job_id, user)
        if job.status == expected:
            return job
        if job.status in {"failed", "cancelled"}:
            return job
        time.sleep(0.01)
    raise AssertionError("download job did not finish in time")


def test_job_runs_in_background_and_persists_file(tmp_path: Path):
    store = DownloadJobStore(tmp_path / "jobs.sqlite3", tmp_path / "downloads", workers=1)
    job = store.create("alice", "media-1", FakeSource())
    assert job.status in {"queued", "running", "completed"}
    result = wait_for(store, job.id, "alice", "completed")
    assert result.bytes_written == 10
    assert result.download_url.endswith(f"/{job.id}/file")
    file_response = store.file(job.id, "alice")
    assert Path(file_response.path).read_bytes() == b"1234567890"
    assert store.list("alice")[0].id == job.id


def test_jobs_are_scoped_to_owner(tmp_path: Path):
    store = DownloadJobStore(tmp_path / "jobs.sqlite3", tmp_path / "downloads", workers=1)
    job = store.create("alice", "media-2", FakeSource())
    with pytest.raises(HTTPException) as exc:
        store.get(job.id, "bob")
    assert exc.value.status_code == 404
    wait_for(store, job.id, "alice", "completed")


def test_rejects_oversized_declared_source(tmp_path: Path, monkeypatch):
    import download_jobs
    monkeypatch.setattr(download_jobs, "MAX_JOB_BYTES", 5)
    store = DownloadJobStore(tmp_path / "jobs.sqlite3", tmp_path / "downloads", workers=1)
    with pytest.raises(HTTPException) as exc:
        store.create("alice", "media-3", FakeSource())
    assert exc.value.status_code == 413


def test_incomplete_provider_stream_is_failed_and_removed(tmp_path: Path):
    class TruncatedSource(FakeSource):
        def open(self, start: int = 0):
            yield b"short"

    store = DownloadJobStore(tmp_path / "jobs.sqlite3", tmp_path / "downloads", workers=1)
    job = store.create("alice", "media-truncated", TruncatedSource())
    result = wait_for(store, job.id, "alice", "failed")
    assert result.status == "failed"
    assert result.error
    assert list((tmp_path / "downloads").iterdir()) == []


def test_cancelled_job_removes_partial_file(tmp_path: Path):
    class SlowSource(FakeSource):
        def __init__(self):
            self.waiting = threading.Event()
            self.release = threading.Event()

        def open(self, start: int = 0):
            yield b"12345"
            self.waiting.set()
            self.release.wait(timeout=2)
            yield b"67890"

    source = SlowSource()
    store = DownloadJobStore(tmp_path / "jobs.sqlite3", tmp_path / "downloads", workers=1)
    job = store.create("alice", "media-cancel", source)
    assert source.waiting.wait(timeout=1), "worker never began reading the provider stream"
    store.cancel(job.id, "alice")
    source.release.set()
    result = wait_for(store, job.id, "alice", "cancelled")
    assert result.status == "cancelled"
    assert list((tmp_path / "downloads").iterdir()) == []


def test_restart_marks_interrupted_jobs_failed_and_removes_partial_file(tmp_path: Path):
    db_path = tmp_path / "jobs.sqlite3"
    download_dir = tmp_path / "downloads"
    first = DownloadJobStore(db_path, download_dir, workers=1)
    partial = download_dir / "interrupted.bin"
    partial.write_bytes(b"partial")
    now = int(time.time())
    with first._connect() as db:
        db.execute(
            "INSERT INTO download_jobs(id,user_id,media_id,status,filename,path,size_bytes,bytes_written,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("interrupted", "alice", "media-4", "running", partial.name, str(partial), 10, 7, now, now),
        )

    restarted = DownloadJobStore(db_path, download_dir, workers=1)
    result = restarted.get("interrupted", "alice")
    assert result.status == "failed"
    assert result.error == "Backend restarted before job completed"
    assert not partial.exists()
