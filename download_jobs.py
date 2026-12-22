"""Persistent, user-scoped background media download jobs.

Jobs stream provider sources to a configured server-side download directory from a
bounded thread pool. They are deliberately separate from byte-range playback endpoints.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

router = APIRouter(prefix="/api/v1/providers/download-jobs", tags=["download-jobs"])
logger = logging.getLogger(__name__)
MAX_JOB_BYTES = int(os.getenv("HOMEAV_MAX_DOWNLOAD_JOB_BYTES", str(50 * 1024**3)))
MAX_ACTIVE_JOBS_PER_USER = int(os.getenv("HOMEAV_MAX_ACTIVE_DOWNLOAD_JOBS_PER_USER", "3"))
CHUNK_SIZE = 1024 * 1024


class User(Protocol):
    id: str


class DownloadSource(Protocol):
    filename: str
    media_type: str
    size_bytes: int | None
    def open(self, start: int = 0): ...


class JobResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    media_id: str
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    filename: str
    size_bytes: int | None
    bytes_written: int
    error: str | None = None
    created_at: int
    updated_at: int
    download_url: str | None = None


def get_current_user():
    raise HTTPException(401, "Authentication required")


def get_source(media_id: str, user):
    raise HTTPException(501, "Provider adapter not configured")


def get_music_source(song_id: str, user):
    raise HTTPException(501, "Navidrome adapter not configured")


def _safe_filename(value: str) -> str:
    name = Path(value.replace("\\", "/")).name
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .")[:180]
    return name or "media-download.bin"


class DownloadJobStore:
    def __init__(self, db_path: str | Path | None = None, download_dir: str | Path | None = None, workers: int = 2):
        local_data = Path(__file__).resolve().parent / "data"
        self.db_path = Path(db_path or os.getenv("HOMEAV_DOWNLOAD_JOBS_DB", str(local_data / "download-jobs.sqlite3")))
        self.download_dir = Path(download_dir or os.getenv("HOMEAV_DOWNLOAD_DIR", str(local_data / "downloads")))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=max(1, min(workers, 4)), thread_name_prefix="homeav-download")
        self._futures: dict[str, Future] = {}
        self._cancel: dict[str, threading.Event] = {}
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("""CREATE TABLE IF NOT EXISTS download_jobs (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, profile_id TEXT, media_id TEXT NOT NULL,
                status TEXT NOT NULL, filename TEXT NOT NULL, path TEXT NOT NULL,
                size_bytes INTEGER, bytes_written INTEGER NOT NULL DEFAULT 0,
                error TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            )""")
            cols = {row["name"] for row in db.execute("PRAGMA table_info(download_jobs)").fetchall()}
            if "profile_id" not in cols:
                db.execute("ALTER TABLE download_jobs ADD COLUMN profile_id TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS download_jobs_user_status_idx ON download_jobs(user_id, status)")
            db.execute("CREATE INDEX IF NOT EXISTS download_jobs_user_created_idx ON download_jobs(user_id, created_at DESC)")
            # Work cannot safely resume after process restart without provider credentials and a
            # resumable source offset, so mark interrupted jobs explicitly instead of lying.
            interrupted = db.execute("SELECT path FROM download_jobs WHERE status IN ('queued','running')").fetchall()
            for row in interrupted:
                try:
                    Path(row["path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            db.execute("UPDATE download_jobs SET status='failed', error='Backend restarted before job completed', updated_at=? WHERE status IN ('queued','running')", (int(time.time()),))

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA foreign_keys=ON")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _row(self, row, include_url=True) -> JobResponse:
        return JobResponse(
            id=row["id"], media_id=row["media_id"], status=row["status"], filename=row["filename"],
            size_bytes=row["size_bytes"], bytes_written=row["bytes_written"], error=row["error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            download_url=f"/api/v1/providers/download-jobs/{row['id']}/file" if include_url and row["status"] == "completed" else None,
        )

    def _get_row(self, job_id: str, user_id: str, profile_id: str | None = None):
        with self._connect() as db:
            if profile_id is not None:
                return db.execute(
                    "SELECT * FROM download_jobs WHERE id=? AND user_id=? AND profile_id=?",
                    (job_id, user_id, profile_id),
                ).fetchone()
            return db.execute("SELECT * FROM download_jobs WHERE id=? AND user_id=?", (job_id, user_id)).fetchone()

    def create(self, user_id: str, media_id: str, source: DownloadSource, profile_id: str | None = None) -> JobResponse:
        if source.size_bytes is not None and source.size_bytes > MAX_JOB_BYTES:
            raise HTTPException(413, f"Download exceeds the configured {MAX_JOB_BYTES}-byte job limit")
        now = int(time.time())
        job_id = str(uuid.uuid4())
        filename = _safe_filename(source.filename)
        destination = self.download_dir / f"{job_id}-{filename}"
        cancel = threading.Event()
        with self._lock:
            with self._connect() as db:
                active = db.execute("SELECT COUNT(*) FROM download_jobs WHERE user_id=? AND status IN ('queued','running')", (user_id,)).fetchone()[0]
                if active >= MAX_ACTIVE_JOBS_PER_USER:
                    raise HTTPException(429, "Too many active download jobs for this user", headers={"Retry-After": "30"})
                db.execute(
                    "INSERT INTO download_jobs(id,user_id,profile_id,media_id,status,filename,path,size_bytes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (job_id, user_id, profile_id, media_id, "queued", filename, str(destination), source.size_bytes, now, now),
                )
            self._cancel[job_id] = cancel
            self._futures[job_id] = self._executor.submit(self._run, job_id, user_id, source, destination, cancel)
        row = self._get_row(job_id, user_id, profile_id)
        return self._row(row)

    def _update(self, job_id: str, **fields):
        allowed = {"status", "bytes_written", "error", "updated_at", "size_bytes"}
        if not fields or not fields.keys() <= allowed:
            raise ValueError("Invalid job update fields")
        fields["updated_at"] = int(time.time())
        assignments = ",".join(f"{key}=?" for key in fields)
        with self._connect() as db:
            db.execute(f"UPDATE download_jobs SET {assignments} WHERE id=?", (*fields.values(), job_id))

    def _run(self, job_id: str, user_id: str, source: DownloadSource, destination: Path, cancel: threading.Event):
        written = 0
        last_reported = 0
        last_update = time.monotonic()
        try:
            self._update(job_id, status="running", error=None)
            if cancel.is_set():
                raise InterruptedError("Download cancelled by user")
            with destination.open("xb") as output, closing(source.open(0)) as stream:
                for chunk in stream:
                    if cancel.is_set():
                        raise InterruptedError("Download cancelled by user")
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > MAX_JOB_BYTES or (source.size_bytes is not None and written > source.size_bytes):
                        raise ValueError("Provider exceeded the declared download size limit")
                    output.write(chunk)
                    now = time.monotonic()
                    if written - last_reported >= CHUNK_SIZE or now - last_update >= 1:
                        self._update(job_id, bytes_written=written)
                        last_reported, last_update = written, now
                output.flush()
                os.fsync(output.fileno())
            if source.size_bytes is not None and written != source.size_bytes:
                raise IOError(f"Incomplete download: expected {source.size_bytes} bytes, received {written}")
            self._update(job_id, status="completed", bytes_written=written, size_bytes=written, error=None)
        except InterruptedError:
            destination.unlink(missing_ok=True)
            self._update(job_id, status="cancelled", error="Cancelled by user", bytes_written=written)
        except Exception:
            logger.exception("Download job %s failed", job_id)
            destination.unlink(missing_ok=True)
            # Avoid returning provider URLs, credentials, local paths or raw exception details.
            self._update(job_id, status="failed", error="Download failed. Check backend logs and provider connectivity.", bytes_written=written)
        finally:
            with self._lock:
                self._futures.pop(job_id, None)
                self._cancel.pop(job_id, None)

    def get(self, job_id: str, user_id: str, profile_id: str | None = None) -> JobResponse:
        row = self._get_row(job_id, user_id, profile_id)
        if row is None:
            raise HTTPException(404, "Download job not found")
        return self._row(row)

    def list(self, user_id: str, limit: int = 20, profile_id: str | None = None) -> list[JobResponse]:
        with self._connect() as db:
            if profile_id is not None:
                rows = db.execute(
                    "SELECT * FROM download_jobs WHERE user_id=? AND profile_id=? ORDER BY created_at DESC LIMIT ?",
                    (user_id, profile_id, limit),
                ).fetchall()
            else:
                rows = db.execute("SELECT * FROM download_jobs WHERE user_id=? ORDER BY created_at DESC LIMIT ?", (user_id, limit)).fetchall()
        return [self._row(row) for row in rows]

    def cancel(self, job_id: str, user_id: str, profile_id: str | None = None) -> JobResponse:
        row = self._get_row(job_id, user_id, profile_id)
        if row is None:
            raise HTTPException(404, "Download job not found")
        if row["status"] in ("completed", "failed", "cancelled"):
            try:
                Path(row["path"]).unlink(missing_ok=True)
            except OSError:
                pass
            with self._connect() as db:
                db.execute("DELETE FROM download_jobs WHERE id=? AND user_id=?", (job_id, user_id))
            return self._row(row, include_url=False)
        cancelled_before_start = False
        with self._lock:
            event = self._cancel.get(job_id)
            if event:
                event.set()
            future = self._futures.get(job_id)
            if future and future.cancel():
                self._futures.pop(job_id, None)
                self._cancel.pop(job_id, None)
                cancelled_before_start = True
        if cancelled_before_start:
            self._update(job_id, status="cancelled", error="Cancelled by user")
        return self.get(job_id, user_id, profile_id)

    def file(self, job_id: str, user_id: str, profile_id: str | None = None):
        row = self._get_row(job_id, user_id, profile_id)
        if row is None:
            raise HTTPException(404, "Download job not found")
        if row["status"] != "completed" or not Path(row["path"]).is_file():
            raise HTTPException(409, "Download is not complete")
        return FileResponse(row["path"], filename=row["filename"], media_type="application/octet-stream")


store = DownloadJobStore()


def _profile_scope(user) -> str | None:
    profile = getattr(user, "profile", None)
    if profile is None or getattr(profile, "is_owner", True):
        return None
    return getattr(profile, "id", None)


def _resolve_source(media_id: str, user):
    if media_id.startswith("music-"):
        song_id = media_id[6:]
        if not song_id or len(song_id) > 256:
            raise HTTPException(400, "Invalid media ID")
        return get_music_source(song_id, user)
    if not media_id or len(media_id) > 256:
        raise HTTPException(400, "Invalid media ID")
    return get_source(media_id, user)


@router.post("/{media_id}", response_model=JobResponse, status_code=202)
def create_job(media_id: str, user=Depends(get_current_user)):
    source = _resolve_source(media_id, user)  # verifies provider access before scheduling work
    profile = getattr(user, "profile", None)
    profile_id = getattr(profile, "id", None) if profile is not None else None
    return store.create(user.id, media_id, source, profile_id=profile_id)


@router.get("", response_model=list[JobResponse])
def list_jobs(user=Depends(get_current_user), limit: int = 20):
    if not 1 <= limit <= 100:
        raise HTTPException(422, "limit must be between 1 and 100")
    return store.list(user.id, limit, profile_id=_profile_scope(user))


@router.get("/{job_id}", response_model=JobResponse)
def get_job(job_id: str, user=Depends(get_current_user)):
    return store.get(job_id, user.id, profile_id=_profile_scope(user))


@router.delete("/{job_id}", response_model=JobResponse)
def cancel_job(job_id: str, user=Depends(get_current_user)):
    return store.cancel(job_id, user.id, profile_id=_profile_scope(user))


@router.get("/{job_id}/file")
def download_job_file(job_id: str, user=Depends(get_current_user)):
    return store.file(job_id, user.id, profile_id=_profile_scope(user))
