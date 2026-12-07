"""Background download jobs for DVR clips.

Pure job manager: stdlib only, threads (no asyncio), no FastAPI imports.
All DVR-specific behaviour is injected:

- ``run_job(job, on_progress) -> Path`` captures the clip. It should write to
  ``DownloadManager.work_path(job)`` (any path inside ``download_dir`` is
  accepted), call ``on_progress(fraction)`` with values in 0..1, and raise
  ``CaptureCancelled`` once ``job.cancel_event`` is set.
- ``disk_free(path) -> int`` reports free bytes (injectable for tests).

Lifecycle: queued -> running -> done | error | cancelled. One worker thread
runs jobs FIFO. A done job's file is served once via a single-use token
(``issue_token`` -> ``consume_token``); the caller streams ``job.path`` and then
calls ``mark_served(job_id)`` so the SERVED_TTL clock starts.
"""

from __future__ import annotations

import hmac
import logging
import os
import queue
import re
import secrets
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


def _env_int(name: str, default: int, lo: int, hi: int | None = None) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        value = default
    value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def _now() -> float:
    # Indirection so tests can patch the clock (dl._now = fake_clock).
    return time.monotonic()


DOWNLOAD_MAX_SECONDS = _env_int("DOWNLOAD_MAX_SECONDS", 1800, lo=1, hi=3600)
DOWNLOAD_QUEUE_MAX = _env_int("DOWNLOAD_QUEUE_MAX", 3, lo=0)

DONE_TTL = 1800          # seconds after done, while not yet served
SERVED_TTL = 600         # seconds after fully served
ERROR_TTL = 300          # seconds after error/cancelled
TOKEN_TTL = 120          # seconds a download token stays valid
SWEEP_INTERVAL = 60      # seconds between sweeper runs

EST_BITRATE_BPS = 4_000_000   # disk estimate assumes 4 Mbps...
DISK_SAFETY_FACTOR = 1.5      # ...with 50% headroom
ERROR_MAX_CHARS = 300

ORPHAN_PATTERNS = ("dl_*", "*.mp4", ".capture-*.log", "*.concat*")
ACTIVE_STATUSES = ("queued", "running")

_RTSP_CREDS_RE = re.compile(r"rtsp://[^@\s]*@")


class _FallbackCaptureCancelled(Exception):
    """Used only when app.mediabridge cannot be imported (e.g. no httpx)."""


def _capture_cancelled_type() -> type[BaseException]:
    # Imported lazily so this module stays importable without httpx/yaml.
    try:
        from app.mediabridge import CaptureCancelled
    except Exception:
        return _FallbackCaptureCancelled
    return CaptureCancelled


def _safe_error(exc: BaseException) -> str:
    """Error text for API/UI: credentials in rtsp URLs redacted, length capped."""
    msg = str(exc) or type(exc).__name__
    msg = _RTSP_CREDS_RE.sub("rtsp://***@", msg)
    return msg[:ERROR_MAX_CHARS]


class ManagerError(Exception):
    """Refusal with an HTTP-style status code (400, 404, 409, 429, 507, 503)."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass
class Job:
    id: str
    client: str
    channel_id: int
    start: str
    end: str
    duration: float
    filename: str
    status: str = "queued"
    progress: float = 0.0
    error: str | None = None
    path: Path | None = None
    created: float = field(default_factory=lambda: _now())
    finished: float | None = None
    size: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    token: str | None = None
    token_expires: float | None = None
    served: bool = False
    created_wall: float = field(default_factory=time.time)   # epoch seconds, for the UI only


class DownloadManager:
    def __init__(
        self,
        download_dir: Path,
        run_job: Callable[[Job, Callable[[float], None]], Path],
        disk_free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
    ):
        self.download_dir = Path(download_dir)
        self._run_job = run_job
        self._disk_free = disk_free
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []          # queued job ids, FIFO
        self._queue: queue.Queue[str] = queue.Queue()
        self._current: Job | None = None     # the running job, if any
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._sweeper: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Create the download dir, wipe orphans from a previous run, start threads."""
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._wipe_orphans()
        with self._lock:
            self._ensure_threads()

    def shutdown(self, timeout: float = 10.0) -> None:
        """Cancel queued and running jobs and stop the worker and sweeper threads."""
        with self._lock:
            self._stop.set()
            for job_id in list(self._order):
                job = self._jobs.get(job_id)
                if job is not None:
                    job.cancel_event.set()
                    self._mark_cancelled(job)
            self._order.clear()
            if self._current is not None:
                self._current.cancel_event.set()
            threads = [t for t in (self._worker, self._sweeper) if t is not None]
        for t in threads:
            if t is not threading.current_thread():
                t.join(timeout)

    def _ensure_threads(self) -> None:
        # Caller holds self._lock.
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._worker_loop, name="download-worker", daemon=True)
            self._worker.start()
        if self._sweeper is None or not self._sweeper.is_alive():
            self._sweeper = threading.Thread(target=self._sweeper_loop, name="download-sweeper", daemon=True)
            self._sweeper.start()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                job_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._run_one(job_id)
            except Exception:  # the worker must never die
                log.exception("download worker: unexpected error")

    def _sweeper_loop(self) -> None:
        while not self._stop.wait(SWEEP_INTERVAL):
            try:
                self.sweep()
            except Exception:
                log.exception("download sweeper: unexpected error")

    # ------------------------------------------------------------------ execution

    def _run_one(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "queued":
                return  # already cancelled while queued
            self._dequeue(job_id)
            if job.cancel_event.is_set():
                self._mark_cancelled(job)
                return
            job.status = "running"
            self._current = job

        cancelled_exc = _capture_cancelled_type()
        try:
            path = self._run_job(job, lambda f: self._set_progress(job, f))
            self._finish_ok(job, Path(path))
        except cancelled_exc:
            self._finish_failed(job, cancelled=True, error=None)
        except Exception as exc:
            message = _safe_error(exc)
            log.warning("download %s failed: %s", job.id, message)
            self._finish_failed(job, cancelled=False, error=message)
        finally:
            with self._lock:
                self._current = None

    def _set_progress(self, job: Job, fraction: float) -> None:
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            return
        if value != value:  # NaN
            return
        value = min(1.0, max(0.0, value))
        with self._lock:
            if job.status == "running" and value > job.progress:
                job.progress = value

    def _finish_ok(self, job: Job, path: Path) -> None:
        with self._lock:
            if not self._is_inside(path):
                raise ValueError("run_job returned a path outside download_dir")
            if job.cancel_event.is_set():
                # Cancel raced with completion: honour the cancel, drop the file.
                self._mark_cancelled(job, extra_path=path)
                return
            job.size = path.stat().st_size
            job.path = path
            job.progress = 1.0
            job.status = "done"
            job.finished = _now()

    def _finish_failed(self, job: Job, cancelled: bool, error: str | None) -> None:
        with self._lock:
            self._remove_files(job)
            job.status = "cancelled" if cancelled else "error"
            job.error = error
            job.finished = _now()

    # ------------------------------------------------------------------ API

    def work_path(self, job: Job) -> Path:
        """Where run_job should write this job's clip."""
        return self.download_dir / f"dl_{job.id}.mp4"

    def submit(self, client: str, channel_id: int, start: str, end: str,
               duration: float, filename: str) -> Job:
        duration = float(duration)
        if not duration > 0:
            raise ManagerError(400, "endTime must be after startTime")
        if duration > DOWNLOAD_MAX_SECONDS:
            raise ManagerError(400, f"Range too long — max {DOWNLOAD_MAX_SECONDS}s per download")

        with self._lock:
            if self._stop.is_set():
                raise ManagerError(503, "Download service is shutting down")
            if any(j.client == client and j.status in ACTIVE_STATUSES for j in self._jobs.values()):
                raise ManagerError(429, "You already have a download in progress — wait for it or cancel it")
            if len(self._order) >= DOWNLOAD_QUEUE_MAX:
                raise ManagerError(429, "Download queue is full — try again later")
            needed = int(EST_BITRATE_BPS / 8 * duration * DISK_SAFETY_FACTOR)
            if self._disk_free(self.download_dir) < needed:
                raise ManagerError(507, "Not enough disk space")

            job = Job(id=uuid.uuid4().hex, client=client, channel_id=channel_id,
                      start=start, end=end, duration=duration, filename=filename)
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._queue.put(job.id)
            self._ensure_threads()
            return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def get_for(self, job_id: str, client: str) -> Job | None:
        """Owner-only lookup; None for unknown or foreign jobs (API should 404)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.client != client:
                return None
            return job

    def list_for(self, client: str) -> list[Job]:
        """Owner-only: this client's jobs still in the registry (finished ones too),
        newest first. Empty for an unknown client."""
        with self._lock:
            mine = [j for j in self._jobs.values() if j.client == client]
        # Reversed insertion order first, so ties (same clock tick) stay newest-first too.
        return sorted(reversed(mine), key=lambda j: j.created, reverse=True)

    def status_dict(self, job: Job) -> dict:
        with self._lock:
            return {
                "id": job.id,
                "status": job.status,
                "progress": round(job.progress, 3),
                "error": job.error,
                "filename": job.filename,
                "size": job.size,
                "position": self._position(job),
                "estimateSeconds": self._estimate(job),
                "channelId": job.channel_id,
                "start": job.start,
                "end": job.end,
                "created": round(job.created_wall, 3),
                "served": job.served,
            }

    def cancel(self, job_id: str, client: str) -> bool:
        """Owner-only. Queued -> cancelled now; running -> stop (worker finishes
        the transition); done and not yet served -> file deleted, job dropped.
        Returns False for unknown/foreign jobs or when nothing can be cancelled."""
        with self._lock:
            job = self.get_for(job_id, client)
            if job is None:
                return False
            if job.status == "queued":
                job.cancel_event.set()
                self._dequeue(job.id)
                self._mark_cancelled(job)
                return True
            if job.status == "running":
                job.cancel_event.set()
                return True
            if job.status == "done" and not job.served:
                self._remove_files(job)
                job.token = None
                job.token_expires = None
                del self._jobs[job.id]
                return True
            return False

    def dismiss(self, job_id: str, client: str) -> bool:
        """Owner-only DELETE semantics. Active jobs (queued/running) are cancelled as in
        cancel(). Finished jobs (done, error, cancelled) are removed from the registry
        and their file deleted, so the panel can dismiss rows. Returns False for
        unknown or foreign jobs (already removed counts as unknown)."""
        with self._lock:
            job = self.get_for(job_id, client)
            if job is None:
                return False
            if job.status in ACTIVE_STATUSES:
                return self.cancel(job_id, client)
            self._remove_files(job)
            job.token = None
            job.token_expires = None
            del self._jobs[job.id]
            return True

    def issue_token(self, job_id: str, client: str) -> str:
        """Single-use download token, valid TOKEN_TTL seconds. Replaces any previous one."""
        with self._lock:
            job = self.get_for(job_id, client)
            if job is None:
                raise ManagerError(404, "Download not found")
            if job.status != "done":
                raise ManagerError(409, "Download is not ready")
            job.token = secrets.token_urlsafe(24)
            job.token_expires = _now() + TOKEN_TTL
            return job.token

    def consume_token(self, job_id: str, token: str) -> Job | None:
        """Validate and burn the token (constant-time compare). Returns the job
        to stream from job.path, or None if the token is wrong, expired, already
        used, or the job is not done. The caller must stream job.path and then
        call mark_served(job_id)."""
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "done" or job.token is None:
                return None
            if job.token_expires is None or _now() > job.token_expires:
                job.token = None
                job.token_expires = None
                return None
            if not hmac.compare_digest(job.token.encode(), token.encode()):
                return None
            job.token = None          # single use
            job.token_expires = None
            return job

    def mark_served(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.served = True
            job.finished = _now()     # starts SERVED_TTL
            job.token = None
            job.token_expires = None

    def sweep(self) -> int:
        """Delete files and drop jobs past their TTL. Returns the number removed."""
        now = _now()
        removed = 0
        with self._lock:
            for job in list(self._jobs.values()):
                if job.status == "done":
                    ttl = SERVED_TTL if job.served else DONE_TTL
                elif job.status in ("error", "cancelled"):
                    ttl = ERROR_TTL
                else:
                    continue
                if job.finished is None or now - job.finished <= ttl:
                    continue
                self._remove_files(job)
                del self._jobs[job.id]
                removed += 1
        return removed

    # ------------------------------------------------------------------ helpers (lock held by caller)

    def _dequeue(self, job_id: str) -> None:
        if job_id in self._order:
            self._order.remove(job_id)

    def _mark_cancelled(self, job: Job, extra_path: Path | None = None) -> None:
        self._remove_files(job)
        self._safe_unlink(extra_path)
        job.status = "cancelled"
        job.error = None
        job.finished = _now()

    def _position(self, job: Job) -> int:
        if job.status != "queued" or job.id not in self._order:
            return 0
        return self._order.index(job.id) + 1

    def _estimate(self, job: Job) -> int | None:
        if job.status == "running":
            return int(round(job.duration * (1 - job.progress)))
        if job.status == "queued" and job.id in self._order:
            total = 0.0
            if self._current is not None:
                total += self._current.duration * (1 - self._current.progress)
            for job_id in self._order[: self._order.index(job.id)]:
                ahead = self._jobs.get(job_id)
                if ahead is not None:
                    total += ahead.duration
            return int(round(total + job.duration))
        return None

    def _remove_files(self, job: Job) -> None:
        self._safe_unlink(self.work_path(job))
        self._safe_unlink(job.path)
        job.path = None
        job.size = 0

    def _is_inside(self, path: Path) -> bool:
        try:
            return path.resolve().parent == self.download_dir.resolve()
        except OSError:
            return False

    def _safe_unlink(self, path: Path | None) -> None:
        if path is None:
            return
        if not self._is_inside(path):
            log.warning("refusing to delete a path outside download_dir")
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not delete download file: %s", exc)

    def _wipe_orphans(self) -> int:
        removed = 0
        for pattern in ORPHAN_PATTERNS:
            for path in self.download_dir.glob(pattern):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    path.unlink()
                    removed += 1
                except OSError as exc:
                    log.warning("could not remove orphan download file: %s", exc)
        return removed
