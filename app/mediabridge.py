import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import yaml

from app.config import DeviceConfig

MEDIAMTX_DIR = Path(__file__).resolve().parent.parent / "mediamtx"
MEDIAMTX_BIN = MEDIAMTX_DIR / "mediamtx"
RUNTIME_CONFIG_PATH = MEDIAMTX_DIR / "runtime.yml"

# This mediamtx sidecar's own local listener ports — not DVR config, just
# where this local service happens to expose HLS/WebRTC/its control API/
# the RTSP re-serve. Configurable in case one of these conflicts with
# something else already running on the host; defaults match what this
# project has always used.
HLS_PORT = int(os.environ.get("MEDIAMTX_HLS_PORT", 8888))
WEBRTC_PORT = int(os.environ.get("MEDIAMTX_WEBRTC_PORT", 8889))
API_PORT = int(os.environ.get("MEDIAMTX_API_PORT", 9997))
RTSP_PORT = int(os.environ.get("MEDIAMTX_RTSP_PORT", 8554))

# Unset (bare-metal run.sh, or a single-container deployment) means
# "127.0.0.1, and this MediaBridge spawns/owns the mediamtx process
# itself" — today's behavior, unchanged. Explicitly set (the Swarm
# split — MEDIAMTX_HOST=mediamtx, see docker-compose.swarm.yml) means
# mediamtx runs in its own container/service already managing itself;
# this MediaBridge only talks to it over the network and pushes paths
# via its config API instead of spawning/writing its config file. See
# PLAN.md "Chosen fix: split mediamtx into its own Swarm service".
_env_mediamtx_host = os.environ.get("MEDIAMTX_HOST")
MEDIAMTX_HOST = _env_mediamtx_host or "127.0.0.1"
MEDIAMTX_SELF_MANAGED = _env_mediamtx_host is None

# Gates mediamtx's own HLS/WebRTC listeners with the same AUTH_KEY the
# FastAPI side uses (see app/main.py) — video flows DVR -> mediamtx ->
# browser directly, never through FastAPI, so protecting only the API
# wouldn't secure the live view. AUTH_KEY presence is already validated
# by app.config.load_settings() before this module's start() ever runs.
# Usernames aren't secrets (AUTH_KEY is) — fixed since there's exactly
# one caller class per role (this app's own frontend for `viewer`,
# this app's own backend for `backend`).
MEDIAMTX_AUTH_USER = "viewer"
MEDIAMTX_BACKEND_USER = "backend"
AUTH_KEY = os.environ.get("AUTH_KEY")


def stream_path_name(channel_id: int, stream_id: str) -> str:
    suffix = "main" if stream_id.endswith("01") else "sub"
    return f"ch{channel_id}_{suffix}"


def _transcode_path(source_url: str, name: str) -> dict:
    """mediamtx can't transcode on its own — this path has no direct
    'source', so mediamtx instead runs ffmpeg on demand (only while a
    client is actually reading it) to pull the H.265 RTSP source and push
    a re-encoded H.264 stream back into this same path over its own
    loopback RTSP server."""
    push_url = f"rtsp://127.0.0.1:{RTSP_PORT}/{name}"
    cmd = (
        f"ffmpeg -rtsp_transport tcp -i {shlex.quote(source_url)} "
        f"-c:v libx264 -preset veryfast -tune zerolatency -an "
        f"-f rtsp {push_url}"
    )
    return {
        "source": "publisher",
        "runOnDemand": cmd,
        "runOnDemandRestart": True,
    }


def _build_paths(device: DeviceConfig, channels: list[dict]) -> dict:
    paths = {}
    for channel in channels:
        if not channel["enabled"]:
            continue
        for stream in channel["streams"]:
            name = stream_path_name(channel["id"], stream["streamId"])
            source = (
                f"rtsp://{device.username}:{device.password}@"
                f"{device.host}:{device.rtsp_port}/Streaming/Channels/{stream['streamId']}"
            )
            # Chrome/Chromium has no HEVC-via-MSE support (see
            # ARCHITECTURE.md "Known device quirks and bugs"), so any main
            # stream reporting H.265 needs server-side transcoding to play
            # in the browser — detected from the DVR's own reported codec
            # rather than a hardcoded channel, so this holds for whatever
            # channels/DVR happen to be configured, not just this one.
            # Limited to "main": the live-view frontend never requests a
            # sub-stream, so there's nothing to gain transcoding those too.
            if stream["codec"] == "H.265" and name.endswith("_main"):
                paths[name] = _transcode_path(source, name)
            else:
                paths[name] = {"source": source, "sourceOnDemand": True}
    return paths


class CaptureCancelled(Exception):
    """Raised by MediaBridge.capture_clip_job when its cancel_event is set.
    The partial output file has already been removed by the time this is raised."""


# Extra time past the clip length before capture_clip_job's watchdog kills
# ffmpeg. Module-level so the test script can shorten it.
CAPTURE_WATCHDOG_GRACE = 60.0


def _capture_cmd(input_url: str, duration_seconds: float, output_path: Path) -> list[str]:
    """ffmpeg argv for capture_clip_job. The RTSP-only input options are added
    only for rtsp:// inputs, so the same argv can be run against a local file
    in tests (ffmpeg rejects -timeout on a non-RTSP input)."""
    cmd = ["ffmpeg", "-y", "-v", "warning"]
    if input_url.startswith("rtsp://"):
        # -timeout is the RTSP socket timeout in microseconds: a stalled
        # DVR connection makes ffmpeg exit instead of blocking forever.
        cmd += ["-rtsp_transport", "tcp", "-timeout", "15000000"]
    cmd += [
        "-i", input_url,
        "-t", str(duration_seconds),
        "-c:v", "copy", "-an",
        # Fragmented mp4: a clip cut short (cancel, crash) stays playable.
        "-movflags", "+frag_keyframe+empty_moov",
        "-progress", "pipe:1", "-nostats",
        str(output_path),
    ]
    return cmd


def _stop_ffmpeg(proc: subprocess.Popen) -> None:
    """Ask ffmpeg to finish (q on stdin), then terminate, then kill. Always
    reaps the process, so no zombie is left behind."""
    try:
        if proc.stdin is not None:
            proc.stdin.write(b"q")
            proc.stdin.flush()
    except OSError:
        pass  # ffmpeg already exited and closed its stdin
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    proc.terminate()
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    proc.kill()
    proc.wait()


def _read_progress(stream, duration_seconds: float, on_progress, state: dict) -> None:
    """Drain ffmpeg's `-progress pipe:1` output until EOF. Runs in its own
    thread; it must keep reading even if on_progress misbehaves, otherwise
    ffmpeg blocks on a full stdout pipe."""
    current = None
    for raw in stream:
        key, _, value = raw.decode(errors="replace").strip().partition("=")
        if key in ("out_time_us", "out_time_ms"):
            # Both keys are microseconds in ffmpeg's progress output
            # (out_time_ms is misnamed). "N/A" shows up early; skip it.
            try:
                current = int(value) / 1_000_000
            except ValueError:
                pass
        elif key == "progress" and current is not None:
            # One `progress=` line closes each progress block.
            state["seconds"] = current
            if on_progress is not None and duration_seconds > 0:
                fraction = min(1.0, max(0.0, current / duration_seconds))
                try:
                    on_progress(fraction)
                except Exception:
                    pass  # a broken callback must not stall ffmpeg


def _read_tail(path: Path, nbytes: int = 2048) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - nbytes))
            return f.read().decode(errors="replace").strip()
    except OSError:
        return ""


def _probe_duration(path: Path) -> float | None:
    if shutil.which("ffprobe") is None:
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return None
        return float(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


class MediaBridge:
    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self.stream_names: list[str] = []
        # name -> path config, as pushed at start() — kept around so
        # reconcile_paths (Phase 16) can re-push a live-view path that
        # disappeared from mediamtx without this process restarting.
        self._live_paths: dict[str, dict] = {}
        # name -> monotonic last-active timestamp, for reconcile_paths.
        self._playback_paths: dict[str, float] = {}
        # Guards _playback_paths: written by the job worker thread (add/remove)
        # and the GC sweep (reconcile_paths). Never held across mediamtx API calls.
        self._playback_lock = threading.Lock()
        # Supports one active capture at a time (the live ffmpeg, so stop() can
        # kill it). The app must run a single uvicorn worker: each worker has its
        # own MediaBridge, so a second worker would not see this capture.
        self._active_lock = threading.Lock()
        self._active_ffmpeg: subprocess.Popen | None = None

    def start(self, device: DeviceConfig, channels: list[dict]) -> None:
        paths = _build_paths(device, channels)
        self.stream_names = list(paths.keys())
        self._live_paths = paths

        if not MEDIAMTX_SELF_MANAGED:
            # mediamtx is already running as its own Swarm service (see
            # docker-compose.swarm.yml/mediamtx/base.yml) — just wait
            # for it and push this deployment's live-view paths onto
            # it, the same pattern add_playback_path already uses for
            # playback paths.
            self._wait_until_ready()
            for name, path_config in paths.items():
                self._add_path(name, path_config)
            return

        self._start_self_managed(paths)

    def _start_self_managed(self, paths: dict) -> None:
        config = {
            "logLevel": "info",
            # RTSP re-serve is loopback-only and exists purely so the
            # backend can capture download clips with ffmpeg without
            # HLS's segment-pruning getting in the way (see
            # ARCHITECTURE.md) — not meant for LAN/browser access.
            "rtsp": True,
            "rtspAddress": f"127.0.0.1:{RTSP_PORT}",
            "rtspTransports": ["tcp"],
            "rtmp": False,
            "srt": False,
            "moq": False,
            "api": True,
            "apiAddress": f"127.0.0.1:{API_PORT}",
            # HLS/WebRTC bind on all interfaces (no host prefix), unlike
            # the two above — the browser (possibly from elsewhere on the
            # LAN) needs to reach these directly, not just this host.
            "hlsAddress": f":{HLS_PORT}",
            "webrtcAddress": f":{WEBRTC_PORT}",
            # authInternalUsers REPLACES mediamtx's own default user list,
            # it doesn't merge with it (confirmed directly against the
            # binary — env-var overrides merge onto the compiled-in
            # defaults per-index instead, which is why the Swarm-split
            # deployment's own config, mediamtx/base.yml, uses a full
            # file too rather than env vars — see PLAN.md). Same 3-entry
            # shape as that file, kept identical here so self-managed
            # (bare-metal/single-container) and network mode (the Swarm
            # split) behave the same way:
            #   - `viewer`/read: real LAN browsers, via static/auth.js.
            #   - `backend`/api: add_playback_path/remove_playback_path
            #     and (network mode only) pushing this same `paths` dict
            #     after boot — see MediaBridge.start(). Unrestricted by
            #     IP: in network mode these calls come from a different
            #     container's overlay-network IP, not loopback, so it
            #     can't be an IP-based exemption the way it used to be.
            #   - `any`/publish, loopback-only, passwordless: the H.265
            #     transcode's ffmpeg (_transcode_path below) publishing
            #     back into this same RTSP server — always spawned by
            #     mediamtx itself in its own process/container, so this
            #     one stays genuinely loopback in both modes.
            # capture_clip's ffmpeg *reads* from the RTSP re-serve —
            # needs `read`, not covered by any of the above, so it
            # explicitly authenticates as `viewer` instead (see
            # capture_clip below).
            "authMethod": "internal",
            "authInternalUsers": [
                {
                    "user": MEDIAMTX_AUTH_USER,
                    "pass": AUTH_KEY,
                    "ips": [],
                    "permissions": [{"action": "read", "path": ""}],
                },
                {
                    "user": MEDIAMTX_BACKEND_USER,
                    "pass": AUTH_KEY,
                    "ips": [],
                    "permissions": [{"action": "api", "path": ""}],
                },
                {
                    "user": "any",
                    "pass": "",
                    "ips": ["127.0.0.1", "::1"],
                    "permissions": [{"action": "publish", "path": ""}],
                },
            ],
            "paths": paths,
        }
        RUNTIME_CONFIG_PATH.write_text(yaml.safe_dump(config))

        self._proc = subprocess.Popen(
            [str(MEDIAMTX_BIN), str(RUNTIME_CONFIG_PATH)],
            cwd=MEDIAMTX_DIR,
        )

        self._wait_until_ready()

    def _wait_until_ready(self, timeout: float = 30.0) -> None:
        # Longer than self-managed mode strictly needs (mediamtx starts
        # in well under a second as a local subprocess) — network mode
        # (the Swarm split) also has to tolerate mediamtx's own image
        # still being pulled/scheduled on a cold `docker stack deploy`,
        # since Swarm doesn't guarantee inter-service start order.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                httpx.get(f"http://{MEDIAMTX_HOST}:{HLS_PORT}/", timeout=1.0)
                return
            except httpx.HTTPError:
                time.sleep(0.2)
        raise RuntimeError("mediamtx did not become ready in time")

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None
        with self._active_lock:
            active = self._active_ffmpeg
        if active is not None and active.poll() is None:
            active.kill()
            try:
                active.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

    def _add_path(self, name: str, path_config: dict) -> None:
        # Shared by add_playback_path below and by start()'s network-mode
        # branch, which pushes the live-view paths the same way. Always
        # authenticates as `backend` — no loopback exemption for `api`
        # in either mode's authInternalUsers now (see start()'s config
        # comment / mediamtx/base.yml), so this needs real credentials
        # regardless of whether mediamtx is self-managed or a separate
        # Swarm service.
        #
        # `replace`, not `add`: confirmed directly against a running
        # mediamtx that `add` 400s if the path already exists, which it
        # will on every dvr-window restart in network mode where
        # mediamtx itself didn't also restart (e.g. a rolling redeploy
        # of just this service) — start()'s network-mode branch would
        # otherwise crash app startup every time. `replace` is a true
        # upsert (tested against both an already-existing and a
        # brand-new path name, 200 either way).
        resp = httpx.post(
            f"http://{MEDIAMTX_HOST}:{API_PORT}/v3/config/paths/replace/{name}",
            json=path_config,
            auth=(MEDIAMTX_BACKEND_USER, AUTH_KEY),
            timeout=5.0,
        )
        resp.raise_for_status()

    def add_playback_path(self, name: str, source_url: str, transcode: bool = False) -> None:
        # transcode=True is for H.265 recordings: Chrome has no HEVC-via-MSE
        # support, so the same runOnDemand ffmpeg re-encode live view uses
        # (_transcode_path) is applied to the playback path too, otherwise
        # hls.js hits a fatal error on the HEVC stream.
        if transcode:
            path_config = _transcode_path(source_url, name)
        else:
            path_config = {"source": source_url, "sourceOnDemand": True}
        self._add_path(name, path_config)
        with self._playback_lock:
            self._playback_paths[name] = time.monotonic()

    def remove_playback_path(self, name: str) -> None:
        httpx.delete(
            f"http://{MEDIAMTX_HOST}:{API_PORT}/v3/config/paths/delete/{name}",
            auth=(MEDIAMTX_BACKEND_USER, AUTH_KEY),
            timeout=5.0,
        )
        with self._playback_lock:
            self._playback_paths.pop(name, None)

    def reconcile_paths(self, idle_ttl: float = 60.0) -> tuple[list[str], list[str]]:
        """Called every 30s from the background sweep in app/main.py — does
        two independent jobs against one shared `GET /v3/paths/list` call
        rather than two separate polls:

        1. Re-push any live-view path (ch{id}_main/sub) missing from
           mediamtx (Phase 16). Covers mediamtx restarting on its own in
           network mode — a crash, OOM-kill, or a redeploy of just that
           service — while this process keeps running: MediaBridge.start()
           only ever pushes these paths once, at this process's own
           startup, so the previous behavior was a fresh mediamtx coming
           up with none of them registered and live view staying broken
           until this process also restarted (see ARCHITECTURE.md "Known
           gap: mediamtx restarting alone loses live-view paths"). Bounds
           the outage to one sweep interval instead. Self-managed mode
           (bare-metal/single-container) has no such gap — mediamtx there
           is a direct child subprocess sharing this process's lifetime —
           so this only runs in network mode.

           No special-casing needed for "mediamtx just hasn't been pushed
           to yet" (e.g. right after a fresh `docker stack deploy` of both
           services together): start() already pushes every path and
           awaits mediamtx being ready before this loop's first sweep can
           even run 30s later, so a path still missing by then is a real
           gap, not a startup race.
        2. The original playback-path GC: delete a playback/download path
           nobody has read in idle_ttl seconds, covering a client
           abandoning playback without calling /api/playback/stop (closed
           tab, dead network) — otherwise leaks the mediamtx path forever.
           A brand-new path's tracked timestamp starts at creation time,
           so it already gets a full idle_ttl of grace before a client has
           to connect — no separate "just created" grace period needed.

        Returns (live_paths_recovered, playback_paths_removed).
        """
        # Snapshot BEFORE the list call: a path added concurrently by the job
        # worker is then either absent from this snapshot, or was created before
        # the GET and so shows up in `items`. Taking it after the GET would let a
        # brand-new path look "gone" and lose its bookkeeping.
        with self._playback_lock:
            playback_snapshot = list(self._playback_paths.items())
        if MEDIAMTX_SELF_MANAGED and not playback_snapshot:
            return [], []
        try:
            resp = httpx.get(
                f"http://{MEDIAMTX_HOST}:{API_PORT}/v3/paths/list",
                auth=(MEDIAMTX_BACKEND_USER, AUTH_KEY),
                timeout=5.0,
            )
            resp.raise_for_status()
            items = {item["name"]: item for item in resp.json()["items"]}
        except httpx.HTTPError:
            return [], []

        recovered = []
        if not MEDIAMTX_SELF_MANAGED:
            for name, path_config in self._live_paths.items():
                if name not in items:
                    self._add_path(name, path_config)
                    recovered.append(name)

        now = time.monotonic()
        removed = []
        for name, last_active in playback_snapshot:
            item = items.get(name)
            if item is None:
                # Already gone some other way (e.g. explicit stop raced this
                # sweep) — drop the bookkeeping, nothing to delete.
                with self._playback_lock:
                    self._playback_paths.pop(name, None)
                continue
            if item.get("readers"):
                with self._playback_lock:
                    self._playback_paths[name] = now
                continue
            if now - last_active >= idle_ttl:
                self.remove_playback_path(name)
                removed.append(name)

        return recovered, removed

    def capture_clip(self, name: str, duration_seconds: float, output_path: Path) -> None:
        """Capture `duration_seconds` of video from a playback path into an
        MP4 file.

        The DVR doesn't reliably stop at the RTSP source's `endtime` (found
        during Phase 5 testing — playback kept going well past a requested
        30-second window), so the cutoff is enforced here with ffmpeg's
        `-t` instead. Video-only: transcoding this DVR's G.711 audio to
        AAC for the mp4 container reliably hung ffmpeg (packets stopped
        flowing entirely) — dropping audio was the reliable fix, and most
        channels here don't have it enabled on their main stream anyway.
        """
        # RTSP read falls under the `read` permission, which the
        # loopback-exempt authInternalUsers entry deliberately doesn't
        # grant (see the comment in start() above) — needs real
        # credentials here, unlike the control-API calls above.
        cmd = [
            "ffmpeg", "-y", "-v", "warning",
            "-rtsp_transport", "tcp",
            "-i", f"rtsp://{MEDIAMTX_AUTH_USER}:{AUTH_KEY}@{MEDIAMTX_HOST}:{RTSP_PORT}/{name}",
            "-t", str(duration_seconds),
            "-c:v", "copy", "-an",
            str(output_path),
        ]
        result = subprocess.run(cmd, timeout=duration_seconds + 20, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg capture failed: {result.stderr.decode(errors='replace')}")

    def capture_clip_job(
        self,
        name: str,
        duration_seconds: float,
        output_path: Path,
        on_progress=None,
        cancel_event: threading.Event | None = None,
    ) -> float:
        """Background-job version of capture_clip: same stream and cut-off, but
        cancellable, reports progress, and cannot hang.

        on_progress(fraction) gets a float in 0..1 as ffmpeg writes progress.
        Setting cancel_event stops ffmpeg (q, then terminate, then kill), removes
        the partial file and raises CaptureCancelled. Raises RuntimeError on
        failure or if ffmpeg is still running after duration + CAPTURE_WATCHDOG_GRACE.
        Returns the captured length in seconds.
        """
        # Same RTSP re-serve and credentials as capture_clip (see its comment).
        url = f"rtsp://{MEDIAMTX_AUTH_USER}:{AUTH_KEY}@{MEDIAMTX_HOST}:{RTSP_PORT}/{name}"
        cmd = _capture_cmd(url, duration_seconds, output_path)
        return self._run_capture(cmd, duration_seconds, output_path, on_progress, cancel_event)

    def _run_capture(
        self,
        cmd: list[str],
        duration_seconds: float,
        output_path: Path,
        on_progress,
        cancel_event: threading.Event | None,
    ) -> float:
        # stderr goes to a temp file rather than a pipe, so ffmpeg can never
        # block on a full pipe buffer nobody is reading.
        fd, log_name = tempfile.mkstemp(prefix=".capture-", suffix=".log", dir=output_path.parent)
        log_path = Path(log_name)
        progress: dict = {"seconds": None}
        proc = None
        try:
            with os.fdopen(fd, "wb") as log_file:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log_file,
                )
            with self._active_lock:
                self._active_ffmpeg = proc
            reader = threading.Thread(
                target=_read_progress,
                args=(proc.stdout, duration_seconds, on_progress, progress),
                daemon=True,
            )
            reader.start()

            deadline = time.monotonic() + duration_seconds + CAPTURE_WATCHDOG_GRACE
            try:
                while True:
                    try:
                        returncode = proc.wait(timeout=0.5)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if cancel_event is not None and cancel_event.is_set():
                        _stop_ffmpeg(proc)
                        output_path.unlink(missing_ok=True)
                        raise CaptureCancelled()
                    if time.monotonic() > deadline:
                        proc.kill()
                        proc.wait()
                        output_path.unlink(missing_ok=True)
                        raise RuntimeError("capture timed out")
            finally:
                if proc.poll() is None:
                    _stop_ffmpeg(proc)  # safety net for unexpected exceptions
                reader.join(timeout=5)
                proc.stdout.close()
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except OSError:
                    pass
                with self._active_lock:
                    if self._active_ffmpeg is proc:
                        self._active_ffmpeg = None

            if returncode != 0:
                tail = _read_tail(log_path)
                output_path.unlink(missing_ok=True)
                raise RuntimeError(f"ffmpeg capture failed: {tail}")
        finally:
            log_path.unlink(missing_ok=True)

        probed = _probe_duration(output_path)
        if probed is not None:
            return probed
        if progress["seconds"] is not None:
            return progress["seconds"]
        return float(duration_seconds)

    def concat_clips(self, piece_paths: list[Path], output_path: Path) -> None:
        """Join already-captured mp4 pieces into output_path with stream copy."""
        if not piece_paths:
            raise ValueError("concat_clips needs at least one piece")
        if len(piece_paths) == 1:
            os.replace(piece_paths[0], output_path)
            return

        fd, list_name = tempfile.mkstemp(prefix=".concat-", suffix=".txt", dir=output_path.parent)
        list_path = Path(list_name)
        try:
            with os.fdopen(fd, "w") as f:
                for piece in piece_paths:
                    # concat demuxer quoting: wrap in single quotes, and write
                    # each embedded ' as '\'' .
                    escaped = str(Path(piece).resolve()).replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")
            try:
                result = subprocess.run(
                    ["ffmpeg", "-y", "-v", "warning", "-f", "concat", "-safe", "0",
                     "-i", str(list_path), "-c", "copy", "-movflags", "+faststart",
                     str(output_path)],
                    timeout=300, capture_output=True,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("ffmpeg concat timed out") from exc
            if result.returncode != 0:
                raise RuntimeError(f"ffmpeg concat failed: {result.stderr.decode(errors='replace')}")
        finally:
            list_path.unlink(missing_ok=True)

    def capture_frame(self, name: str, output_path: Path) -> None:
        """Grab one real frame from a live path via the RTSP re-serve, for
        `/api/snapshot`.

        Not using the DVR's own ISAPI `/picture` endpoint: confirmed
        empirically that on this firmware it always returns a fixed
        704x576 (4:3) capture regardless of the channel's actual
        configured main-stream resolution (1920x1080/1280x720, 16:9) —
        squashing the real 16:9 sensor image into that frame produces a
        visibly distorted snapshot. Grabbing a frame from the same
        stream the live view actually plays avoids this entirely.
        """
        url = f"rtsp://{MEDIAMTX_AUTH_USER}:{AUTH_KEY}@{MEDIAMTX_HOST}:{RTSP_PORT}/{name}"

        fast_cmd = [
            "ffmpeg", "-y", "-v", "warning",
            "-rtsp_transport", "tcp",
            "-i", url,
            "-frames:v", "1",
            str(output_path),
        ]
        result = subprocess.run(fast_cmd, timeout=15, capture_output=True)
        if result.returncode == 0:
            return

        # One IP-proxy channel (confirmed empirically, not every source)
        # only sends H.264 parameter sets every few seconds — too
        # infrequent for an instant single-frame grab, which fails fast
        # with "Could not find codec parameters" instead of waiting.
        # Fall back to a short stream-copy capture (reliably long enough
        # to catch a parameter set/keyframe) and extract the still frame
        # from that local file instead.
        with tempfile.NamedTemporaryFile(suffix=".mp4", dir=output_path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            clip_cmd = [
                "ffmpeg", "-y", "-v", "warning",
                "-rtsp_transport", "tcp",
                "-i", url,
                "-t", "4",
                "-c:v", "copy", "-an",
                str(tmp_path),
            ]
            clip_result = subprocess.run(clip_cmd, timeout=20, capture_output=True)
            if clip_result.returncode != 0:
                raise RuntimeError(f"ffmpeg snapshot capture failed: {clip_result.stderr.decode(errors='replace')}")

            frame_cmd = ["ffmpeg", "-y", "-v", "warning", "-i", str(tmp_path), "-frames:v", "1", str(output_path)]
            frame_result = subprocess.run(frame_cmd, timeout=15, capture_output=True)
            if frame_result.returncode != 0:
                raise RuntimeError(f"ffmpeg snapshot capture failed: {frame_result.stderr.decode(errors='replace')}")
        finally:
            tmp_path.unlink(missing_ok=True)

    def stream_paths(self, name: str) -> dict:
        """Path portion of the mediamtx URLs for this stream — the frontend
        combines these with the request host and the ports below, since
        mediamtx serves HLS/WebRTC directly (not proxied through FastAPI)."""
        return {
            "hlsPath": f"/{name}/index.m3u8",
            "webrtcPath": f"/{name}/whep",
        }
