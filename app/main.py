import asyncio
import hashlib
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.config import load_settings
from app.downloads import DOWNLOAD_MAX_SECONDS, DownloadManager, Job, ManagerError
from app.isapi import ISAPIClient
from app.mediabridge import HLS_PORT, WEBRTC_PORT, CaptureCancelled, MediaBridge, stream_path_name

settings = load_settings()
log = logging.getLogger(__name__)

DOWNLOAD_DIR = Path(__file__).resolve().parent.parent / "tmp" / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
# Download jobs search the DVR fresh at job start: up to 5 pages of 40 segments
# covers far more than a 30-minute range ever needs (segments are 27-90 min).
DOWNLOAD_SEARCH_PAGES = 5
DOWNLOAD_SEARCH_PAGE_SIZE = 40
# Pieces shorter than this are dropped; a gap longer than this between two
# pieces is logged (the final clip simply lacks that time).
CLIP_MIN_PIECE_SECONDS = 1.0
CLIP_MAX_GAP_SECONDS = 2.0

SNAPSHOT_DIR = Path(__file__).resolve().parent.parent / "tmp" / "snapshots"
SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)


async def _reconcile_paths_loop(bridge: MediaBridge) -> None:
    while True:
        await asyncio.sleep(30)
        recovered, removed = await asyncio.to_thread(bridge.reconcile_paths)
        for name in recovered:
            print(f"[reconcile] re-registered missing live-view path: {name}")
        for name in removed:
            print(f"[gc] removed abandoned playback path: {name}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    isapi = ISAPIClient(settings.device)
    app.state.isapi = isapi

    channels = _discover_channels(isapi)
    app.state.channels = channels

    bridge = MediaBridge()
    bridge.start(settings.device, channels)
    app.state.bridge = bridge

    downloads = DownloadManager(DOWNLOAD_DIR, run_job)
    downloads.start()
    app.state.downloads = downloads

    gc_task = asyncio.create_task(_reconcile_paths_loop(bridge))

    try:
        yield
    finally:
        gc_task.cancel()
        # Before bridge.stop(): cancelling a running job stops its ffmpeg via the bridge.
        downloads.shutdown()
        bridge.stop()
        isapi.close()


app = FastAPI(title="dvr-window", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


# Single choke point for API auth — deliberately middleware, not a
# per-route Depends(), since there's no APIRouter here, just 14 flat
# routes on the bare `app`; this is the one place a new route can't
# slip through unauthenticated. Everything NOT under /api/ (the page
# shells, /static/* assets, /healthz) stays open — no session/cookie/
# redirect machinery, just a header check on the actual data/control
# endpoints. This only covers the FastAPI side — the live video itself
# flows DVR -> mediamtx -> browser directly (never through here), so
# mediamtx has its own matching auth, see app/mediabridge.py.
#
# One narrow exception: GET /api/download/<job>/file is reached by a plain
# <a href> (no header), so it is authenticated by its own single-use token
# in the handler instead. The pattern is anchored and exact (32 hex job id,
# GET only), so nothing else is exempt and a token in the query string
# cannot open any other route.
_DOWNLOAD_FILE_PATH_RE = re.compile(r"^/api/download/[0-9a-f]{32}/file$")


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        if request.method == "GET" and _DOWNLOAD_FILE_PATH_RE.match(request.url.path):
            return await call_next(request)
        if request.headers.get("X-Auth-Key") != settings.auth_key:
            return JSONResponse(status_code=401, content={"detail": "Invalid or missing X-Auth-Key"})
    return await call_next(request)


# The UI is plain static files with no build step or hashed file names, and
# StaticFiles sends no Cache-Control. Browsers then cache them heuristically
# from Last-Modified, so after a deploy a browser can keep running the old
# playback.js for days against the new API (it once saved a download job's
# 202 JSON as the "clip"). `no-cache` makes them revalidate every time; the
# ETag/Last-Modified that StaticFiles already sends turns that into a cheap 304.
@app.middleware("http")
async def revalidate_ui_assets(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/playback") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/playback")
def playback_page():
    return FileResponse("static/playback.html")


def _streams_for_channel(streaming_channels: list[dict], match_key: str, channel_id: int) -> list[dict]:
    return [
        {
            "streamId": sc["id"],
            "codec": sc["Video"]["videoCodecType"],
            "width": int(sc["Video"]["videoResolutionWidth"]),
            "height": int(sc["Video"]["videoResolutionHeight"]),
            "audioEnabled": sc["Audio"]["enabled"] == "true",
        }
        for sc in streaming_channels
        if match_key in sc["Video"] and int(sc["Video"][match_key]) == channel_id
    ]


def _build_ptz(isapi: ISAPIClient, channel_id: int) -> dict | None:
    caps = isapi.get_ptz_capabilities(channel_id)
    if caps is None:
        return None
    return {
        "enabled": caps["enabled"] == "true",
        "controlProtocol": caps["controlProtocol"]["#text"] if isinstance(caps["controlProtocol"], dict) else caps["controlProtocol"],
    }


def _build_channel(isapi: ISAPIClient, video_input: dict, streaming_channels: list[dict]) -> dict:
    channel_id = int(video_input["id"])
    enabled = video_input["videoInputEnabled"] == "true"
    streams = _streams_for_channel(streaming_channels, "videoInputChannelID", channel_id)
    ptz = _build_ptz(isapi, channel_id) if enabled else None

    return {
        "id": channel_id,
        "name": video_input["name"],
        "enabled": enabled,
        "resolution": video_input["resDesc"],
        "streams": streams,
        "ptz": ptz,
    }


def _build_ip_channel(isapi: ISAPIClient, proxy_channel: dict, streaming_channels: list[dict]) -> dict:
    """IP-camera slots (ONVIF-proxied through the DVR — channels 9/10 on
    this unit) are discovered via a separate ISAPI list
    (/ISAPI/ContentMgmt/InputProxy/channels), not
    /ISAPI/System/Video/inputs/channels (analog-only), and key their
    streaming channels by dynVideoInputChannelID instead of
    videoInputChannelID. Confirmed once these channels came online — see
    MEMORY.md."""
    channel_id = int(proxy_channel["id"])
    streams = _streams_for_channel(streaming_channels, "dynVideoInputChannelID", channel_id)
    enabled = len(streams) > 0
    # get_ptz_capabilities always returns None for these channels (the DVR
    # rejects that specific endpoint for proxy-channel IDs), but the DVR
    # does proxy real PTZ *control* for them — confirmed by physically
    # observing a continuous-move command turn the camera (channel 9). Not
    # independently re-verified per-channel; assumed true for any enabled
    # proxy channel since it's the same ISAPI mechanism. See
    # ARCHITECTURE.md "PTZ for IP-proxy channels".
    ptz = {"enabled": True, "controlProtocol": "ONVIF"} if enabled else None
    source = proxy_channel["sourceInputPortDescriptor"]

    return {
        "id": channel_id,
        "name": proxy_channel["name"],
        "enabled": enabled,
        "resolution": f"{streams[0]['width']}*{streams[0]['height']}" if streams else "NO VIDEO",
        "streams": streams,
        "ptz": ptz,
        # Only IP-proxy channels have a network hop to measure — analog
        # channels (_build_channel above) never set these, which is what
        # get_ping below uses to tell the two apart generically, not a
        # hardcoded channel id.
        "ipAddress": source["ipAddress"],
        "managePort": int(source["managePortNo"]),
    }


def _discover_channels(isapi: ISAPIClient) -> list[dict]:
    streaming_channels = isapi.get_streaming_channels()
    channels = [_build_channel(isapi, vi, streaming_channels) for vi in isapi.get_video_input_channels()]
    channels += [_build_ip_channel(isapi, pc, streaming_channels) for pc in isapi.get_input_proxy_channels()]
    return channels


@app.get("/api/channels")
def get_channels():
    isapi: ISAPIClient = app.state.isapi
    return _discover_channels(isapi)


@app.get("/api/streams")
def get_streams():
    bridge: MediaBridge = app.state.bridge
    channels = []
    for channel in app.state.channels:
        if not channel["enabled"]:
            continue
        streams = []
        for stream in channel["streams"]:
            name = stream_path_name(channel["id"], stream["streamId"])
            kind = "main" if stream["streamId"].endswith("01") else "sub"
            streams.append({
                "kind": kind,
                "streamId": stream["streamId"],
                "hlsPath": bridge.stream_paths(name)["hlsPath"],
                "webrtcPath": bridge.stream_paths(name)["webrtcPath"],
            })
        channels.append({
            "id": channel["id"],
            "name": channel["name"],
            "streams": streams,
            "ptzEnabled": channel["ptz"]["enabled"] if channel["ptz"] else False,
        })

    return {"hlsPort": HLS_PORT, "webrtcPort": WEBRTC_PORT, "channels": channels}


async def _tcp_ping(host: str, port: int, timeout: float = 2.0) -> float | None:
    """Round-trip time of a bare TCP connect, as a network-responsiveness
    proxy for a camera — the DVR's own ISAPI has no ping/network-delay
    endpoint on this firmware (confirmed: `/ISAPI/System/Network/ping` and
    `/testNetworkDelay` both 404), so this measures the backend's own path
    to the camera's ONVIF manage port instead of the DVR's. Not literally
    ICMP: a plain TCP connect needs no elevated container privileges
    (CAP_NET_RAW), unlike raw ICMP sockets, and is close enough to ICMP RTT
    for a LAN link. None on timeout/refused/unreachable rather than
    raising — a single unreachable camera shouldn't break the whole
    response for the others being pinged concurrently."""
    start = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except (OSError, asyncio.TimeoutError):
        return None
    elapsed_ms = (time.monotonic() - start) * 1000
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return round(elapsed_ms, 1)


@app.get("/api/ping")
async def get_ping():
    """Only IP-proxy channels (ipAddress set by _build_ip_channel) have a
    network hop to measure — generic to however many a given DVR has, not
    hardcoded to channels 9/10 on this one. Pinged concurrently so one slow/
    unreachable camera doesn't delay the others."""
    targets = [ch for ch in app.state.channels if ch.get("ipAddress")]
    results = await asyncio.gather(*[_tcp_ping(ch["ipAddress"], ch["managePort"]) for ch in targets])
    return {"channels": [{"id": ch["id"], "pingMs": ms} for ch, ms in zip(targets, results)]}


def _main_track_id(channel_id: int) -> int:
    return channel_id * 100 + 1


def _main_stream_is_h265(channel_id: int) -> bool:
    """Whether this channel's main stream reports H.265, from the DVR's own
    discovered stream list (same detection _build_paths uses for live view),
    not a hardcoded channel."""
    track_id = str(_main_track_id(channel_id))
    for channel in app.state.channels:
        if channel["id"] == channel_id:
            return any(
                stream["streamId"] == track_id and stream["codec"] == "H.265"
                for stream in channel["streams"]
            )
    return False


class PTZMoveRequest(BaseModel):
    pan: int = Field(0, ge=-100, le=100)
    tilt: int = Field(0, ge=-100, le=100)
    zoom: int = Field(0, ge=-100, le=100)


@app.put("/api/ptz/{channel_id}/continuous")
def ptz_continuous(channel_id: int, req: PTZMoveRequest):
    isapi: ISAPIClient = app.state.isapi
    isapi.ptz_continuous_move(channel_id, req.pan, req.tilt, req.zoom)
    return {"status": "ok"}


@app.put("/api/ptz/{channel_id}/stop")
def ptz_stop(channel_id: int):
    isapi: ISAPIClient = app.state.isapi
    isapi.ptz_stop(channel_id)
    return {"status": "ok"}


def _to_dvr_compact(iso: str) -> str:
    """ISO "2026-07-12T14:05:00Z" -> DVR query-param form "20260712T140500Z"
    — pure string reformatting of the same literal digits, no timezone math
    (see the fake-UTC note in start_playback)."""
    return datetime.fromisoformat(iso.rstrip("Z")).strftime("%Y%m%dT%H%M%SZ")


def _rewrite_playback_window(playback_uri: str, start_time: str, end_time: str) -> str:
    """CMSearch matches return a segment's *own* full start/end in its
    playbackURI, not the caller's requested window (confirmed during Phase
    5: a search scoped to a 20s window still returned a segment spanning
    27 minutes, with starttime at the segment's own beginning). For a
    precise clip, keep the segment's name/size tokens (they identify which
    stored file to read) but overwrite starttime/endtime with what was
    actually requested."""
    parts = urlsplit(playback_uri)
    query = parse_qs(parts.query)
    query["starttime"] = [_to_dvr_compact(start_time)]
    query["endtime"] = [_to_dvr_compact(end_time)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


def _nudge_time(iso: str, seconds: int) -> str:
    """Add `seconds` to an ISAPI timestamp, treating it as a literal
    wall-clock value (no timezone math) — see the note in start_playback
    about why these "Z"-suffixed strings aren't actually UTC on this DVR."""
    naive = datetime.fromisoformat(iso.rstrip("Z"))
    return (naive + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


@app.get("/api/recordings")
def search_recordings(channelId: int, start: str, end: str):
    isapi: ISAPIClient = app.state.isapi
    track_id = _main_track_id(channelId)
    matches = isapi.search_recordings(track_id, start, end)
    return {"channelId": channelId, "trackId": track_id, "segments": matches}


class PlaybackStartRequest(BaseModel):
    channelId: int
    startTime: str
    endTime: str


@app.post("/api/playback/start")
def start_playback(req: PlaybackStartRequest):
    isapi: ISAPIClient = app.state.isapi
    bridge: MediaBridge = app.state.bridge

    # Playback URIs go stale after a while (confirmed during Phase 4 recon:
    # an hour-old URI got a 400 from the DVR's RTSP server) — re-search
    # right before playing so we hand mediamtx a fresh one.
    #
    # Nudge the start a couple seconds past the segment's exact boundary:
    # the DVR's CMSearch has a boundary bug where a startTime that exactly
    # matches a segment's start returns the *previous* segment instead
    # (confirmed by extracting a frame and reading the DVR's on-screen
    # timestamp — landed on the prior segment until nudged).
    track_id = _main_track_id(req.channelId)
    search_start = _nudge_time(req.startTime, seconds=2)
    matches = isapi.search_recordings(track_id, search_start, req.endTime, max_pages=1, page_size=1)
    if not matches:
        raise HTTPException(status_code=404, detail="No recording found for that time range")

    # Same as /api/download: a match's playbackURI carries the segment's
    # own full start/end, not the caller's requested window (see
    # _rewrite_playback_window and ARCHITECTURE.md) — rewrite starttime to
    # the caller's actual requested time so playback (e.g. "jump to time")
    # seeks there instead of always starting from the segment's beginning.
    # Keep the segment's own endTime rather than the caller's (which may
    # just be a loose upper bound used to locate the segment, e.g. "jump
    # to time" passes end-of-day) so playback runs to the segment's real end.
    #
    # Clamp to the match's own start rather than trusting req.startTime
    # blindly: continuous playback (chaining from one segment into the
    # next) deliberately requests a startTime that can fall in a real
    # recording gap before the next segment. Without this clamp, the DVR
    # would be asked to stream from a timestamp with no footage, which
    # reproduces the segment-end freeze bug (see ARCHITECTURE.md) instead
    # of cleanly landing on the next segment's actual start.
    match = matches[0]
    match_start = datetime.fromisoformat(match["startTime"].rstrip("Z"))
    requested_start = datetime.fromisoformat(req.startTime.rstrip("Z"))
    effective_start = max(requested_start, match_start).strftime("%Y-%m-%dT%H:%M:%SZ")

    playback_uri = _rewrite_playback_window(match["playbackURI"], effective_start, match["endTime"])
    device = settings.device
    source_url = playback_uri.replace(
        "rtsp://", f"rtsp://{device.username}:{device.password}@", 1
    )

    name = f"pb_ch{req.channelId}_{uuid.uuid4().hex[:8]}"
    # Chrome can't decode HEVC, so H.265 channels (e.g. IP camera 10 on
    # this DVR) get the same server-side H.264 transcode live view uses.
    bridge.add_playback_path(name, source_url, transcode=_main_stream_is_h265(req.channelId))

    return {
        "name": name,
        "hlsPath": f"/{name}/index.m3u8",
        "hlsPort": HLS_PORT,
        "segmentStartTime": effective_start,
        "segmentEndTime": match["endTime"],
    }


class PlaybackStopRequest(BaseModel):
    name: str


@app.post("/api/playback/stop")
def stop_playback(req: PlaybackStopRequest):
    bridge: MediaBridge = app.state.bridge
    bridge.remove_playback_path(req.name)
    return {"status": "stopped"}


@app.get("/api/snapshot")
def get_snapshot(channelId: int | None = None, name: str | None = None):
    # Not ISAPI's own /picture endpoint — see MediaBridge.capture_frame for
    # why (fixed 704x576 capture on this firmware, wrong aspect ratio).
    #
    # `name` lets the playback view snapshot the exact mediamtx path it's
    # already streaming (its pb_ch{id}_{uuid} playback path, handed back by
    # start_playback) — capture_frame just reads whatever path name it's
    # given over the RTSP re-serve, live or playback alike. Without it,
    # channelId falls back to the live main-stream path, as before.
    if name is None:
        if channelId is None:
            raise HTTPException(status_code=400, detail="channelId or name is required")
        name = stream_path_name(channelId, str(_main_track_id(channelId)))
    bridge: MediaBridge = app.state.bridge
    output_path = SNAPSHOT_DIR / f"{name}_{uuid.uuid4().hex[:8]}.jpg"
    try:
        bridge.capture_frame(name, output_path)
        jpeg = output_path.read_bytes()
    finally:
        output_path.unlink(missing_ok=True)
    return Response(content=jpeg, media_type="image/jpeg")


class DownloadRequest(BaseModel):
    channelId: int
    startTime: str
    endTime: str


def _parse_iso(value: str, field: str) -> datetime:
    try:
        return datetime.fromisoformat(value.rstrip("Z"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} is not a valid timestamp")


def _client_id(request: Request) -> str:
    """Owner key for download jobs: a hash of the caller's auth key, so the raw
    key is never stored. The middleware already rejected missing/wrong keys on
    every route that calls this, so "anon" only appears if that ever changes."""
    key = request.headers.get("X-Auth-Key")
    if not key:
        return "anon"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _plan_clip_pieces(
    segments: list[dict], start: datetime, end: datetime,
) -> tuple[list[tuple[datetime, datetime]], list[float]]:
    """Pure part of run_job: turn DVR segment matches into the pieces to capture.

    `segments` are search_recordings() dicts ({"startTime", "endTime", ...}, DVR
    wall-clock strings). Each segment is clamped to [start, end]; segments
    entirely outside the range and pieces shorter than CLIP_MIN_PIECE_SECONDS
    are dropped. Overlap between neighbouring segments is trimmed so no footage
    appears twice. Returns (pieces in time order, gap lengths in seconds for
    every gap longer than CLIP_MAX_GAP_SECONDS between consecutive pieces)."""
    windows = []
    for seg in segments:
        seg_start = datetime.fromisoformat(seg["startTime"].rstrip("Z"))
        seg_end = datetime.fromisoformat(seg["endTime"].rstrip("Z"))
        lo = max(seg_start, start)
        hi = min(seg_end, end)
        if (hi - lo).total_seconds() < CLIP_MIN_PIECE_SECONDS:
            continue
        windows.append((lo, hi))
    windows.sort()

    pieces: list[tuple[datetime, datetime]] = []
    gaps: list[float] = []
    for lo, hi in windows:
        if pieces:
            prev_hi = pieces[-1][1]
            if lo < prev_hi:
                lo = prev_hi  # overlapping segments: keep the earlier footage only
            else:
                gap = (lo - prev_hi).total_seconds()
                if gap > CLIP_MAX_GAP_SECONDS:
                    gaps.append(gap)
        if (hi - lo).total_seconds() < CLIP_MIN_PIECE_SECONDS:
            continue
        pieces.append((lo, hi))
    return pieces, gaps


def _fresh_piece_source(isapi: ISAPIClient, track_id: int, lo: datetime, hi: datetime) -> tuple[str, float]:
    """Re-search one piece right before capturing it (playback URIs go stale, and
    idle playback paths are garbage-collected). Returns the rtsp URL with device
    credentials embedded, plus the seconds that URL will actually deliver."""
    piece_start = lo.strftime("%Y-%m-%dT%H:%M:%SZ")
    piece_end = hi.strftime("%Y-%m-%dT%H:%M:%SZ")
    # Same CMSearch boundary nudge as start_playback (see the note there).
    search_start = _nudge_time(piece_start, seconds=2)
    search_end = max(piece_end, search_start)
    matches = isapi.search_recordings(track_id, search_start, search_end, max_pages=1, page_size=1)
    if not matches:
        raise RuntimeError("Recording for part of the range is no longer available")

    match = matches[0]
    match_start = datetime.fromisoformat(match["startTime"].rstrip("Z"))
    match_end = datetime.fromisoformat(match["endTime"].rstrip("Z"))
    eff_start = max(lo, match_start)
    eff_end = min(hi, match_end)
    seconds = (eff_end - eff_start).total_seconds()
    if seconds < CLIP_MIN_PIECE_SECONDS:
        raise RuntimeError("Recording for part of the range is no longer available")

    precise_uri = _rewrite_playback_window(
        match["playbackURI"],
        eff_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        eff_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    device = settings.device
    source_url = precise_uri.replace(
        "rtsp://", f"rtsp://{device.username}:{device.password}@", 1
    )
    return source_url, seconds


def _drop_playback_path(bridge: MediaBridge, name: str) -> None:
    try:
        bridge.remove_playback_path(name)
    except Exception:
        # Never let cleanup mask the real error; the idle GC sweep catches leftovers.
        log.warning("could not remove download playback path %s", name)


def run_job(job: Job, on_progress) -> Path:
    """Capture one download job. Runs on the download worker thread (app/downloads.py).

    Searches the DVR fresh, captures each recording piece through its own
    playback path, then stream-copies the pieces into one mp4. Pieces are
    removed on every exit path; the manager removes the final file on failure."""
    isapi: ISAPIClient = app.state.isapi
    bridge: MediaBridge = app.state.bridge
    manager: DownloadManager = app.state.downloads
    work_path = manager.work_path(job)

    start = datetime.fromisoformat(job.start.rstrip("Z"))
    end = datetime.fromisoformat(job.end.rstrip("Z"))
    track_id = _main_track_id(job.channel_id)

    segments = isapi.search_recordings(
        track_id, _nudge_time(job.start, seconds=2), job.end,
        max_pages=DOWNLOAD_SEARCH_PAGES, page_size=DOWNLOAD_SEARCH_PAGE_SIZE,
    )
    pieces, gaps = _plan_clip_pieces(segments, start, end)
    for gap in gaps:
        log.warning("download %s: %.0f s without recording inside the range; the clip skips it", job.id, gap)
    if not pieces:
        raise RuntimeError("No recording found for that time range")

    total = sum((hi - lo).total_seconds() for lo, hi in pieces)
    done = 0.0
    piece_paths: list[Path] = []
    try:
        for n, (lo, hi) in enumerate(pieces):
            if job.cancel_event.is_set():
                raise CaptureCancelled()
            piece_seconds = (hi - lo).total_seconds()
            piece_path = work_path.parent / f"{work_path.stem}.piece{n}.mp4"
            piece_paths.append(piece_path)
            name = f"dl_{job.id}_{n}"
            base = done

            def piece_progress(fraction: float, base: float = base, piece_seconds: float = piece_seconds) -> None:
                on_progress((base + fraction * piece_seconds) / total)

            source_url, window_seconds = _fresh_piece_source(isapi, track_id, lo, hi)
            try:
                bridge.add_playback_path(name, source_url)
                bridge.capture_clip_job(
                    name, window_seconds, piece_path,
                    on_progress=piece_progress, cancel_event=job.cancel_event,
                )
            finally:
                _drop_playback_path(bridge, name)
            done += piece_seconds

        if job.cancel_event.is_set():
            raise CaptureCancelled()
        bridge.concat_clips(piece_paths, work_path)
        return work_path
    finally:
        for piece_path in piece_paths:
            piece_path.unlink(missing_ok=True)


@app.post("/api/download", status_code=202)
def create_download(req: DownloadRequest, request: Request):
    downloads: DownloadManager = app.state.downloads

    start = _parse_iso(req.startTime, "startTime")
    end = _parse_iso(req.endTime, "endTime")
    duration = (end - start).total_seconds()
    if duration <= 0:
        raise HTTPException(status_code=400, detail="endTime must be after startTime")
    if start.date() != end.date():
        raise HTTPException(status_code=400, detail="range must not cross midnight")

    filename = f"ch{req.channelId}_{start.strftime('%Y%m%d_%H%M%S')}.mp4"
    try:
        job = downloads.submit(
            _client_id(request), req.channelId, req.startTime, req.endTime, duration, filename,
        )
    except ManagerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    status = downloads.status_dict(job)
    return {"jobId": job.id, "status": status["status"], "estimateSeconds": status["estimateSeconds"]}


@app.get("/api/download")
def list_downloads(request: Request):
    # The caller's own jobs, newest first (the Downloads panel's source of truth).
    downloads: DownloadManager = app.state.downloads
    jobs = downloads.list_for(_client_id(request))
    return {"jobs": [downloads.status_dict(job) for job in jobs]}


@app.get("/api/download/{job_id}")
def get_download(job_id: str, request: Request):
    downloads: DownloadManager = app.state.downloads
    job = downloads.get_for(job_id, _client_id(request))
    if job is None:
        raise HTTPException(status_code=404, detail="Download not found")
    return downloads.status_dict(job)


@app.delete("/api/download/{job_id}")
def cancel_download(job_id: str, request: Request):
    # Active job: cancelled. Finished job (done/error/cancelled): removed with its file.
    # A second DELETE for the same job finds nothing and gets 404, the same end state.
    downloads: DownloadManager = app.state.downloads
    if not downloads.dismiss(job_id, _client_id(request)):
        raise HTTPException(status_code=404, detail="Download not found")
    return {"ok": True}


@app.post("/api/download/{job_id}/token")
def issue_download_token(job_id: str, request: Request):
    downloads: DownloadManager = app.state.downloads
    try:
        token = downloads.issue_token(job_id, _client_id(request))
    except ManagerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return {"url": f"/api/download/{job_id}/file?token={token}"}


@app.get("/api/download/{job_id}/file")
def get_download_file(job_id: str, token: str = ""):
    # Authenticated only by the single-use token (see the middleware exemption).
    # Every failure gives the same answer, so a probe learns nothing.
    downloads: DownloadManager = app.state.downloads
    job = downloads.consume_token(job_id, token)
    if job is None or job.path is None or not job.path.is_file():
        raise HTTPException(status_code=404, detail="Download not found or link expired")
    # Streamed from disk by FileResponse; mark_served runs only after the body is sent.
    return FileResponse(
        job.path,
        media_type="video/mp4",
        filename=job.filename,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(downloads.mark_served, job_id),
    )


@app.get("/api/device")
def get_device():
    isapi: ISAPIClient = app.state.isapi
    return isapi.get_device_info()


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
