"""Web server: runs the source and meter, streams readings to the browser UI."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import re
import socket
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from . import presets
from .engine import Meter
from .source import PIPE_KINDS, RAW_FORMATS, Source, SourceConfig, ffmpeg_protocols, list_devices
from .wsaudio import extract_audio

log = logging.getLogger("loudmeter")

STATIC = Path(__file__).parent / "static"
FRAME_INTERVAL = 1 / 25  # UI refresh rate
HISTORY_SECONDS = 24 * 3600


class Monitor:
    def __init__(self, state_path: Path, log_dir: Path | None, silence_db: float, silence_s: float):
        self.state_path = state_path
        self.log_dir = log_dir
        self.silence_db = silence_db
        self.silence_s = silence_s
        self.meter: Meter | None = None
        self.source: Source | None = None
        self.preset = presets.get(presets.DEFAULT_PRESET)
        self.clients: set[web.WebSocketResponse] = set()
        self.history: deque[list] = deque(maxlen=HISTORY_SECONDS)  # [t, M max, S, TP max] per second
        self._second: dict | None = None
        self.recording = True  # False pauses the history graph and CSV log
        self.history_mode = "always"  # or "stt": record only while transcribing
        self.stt_url = "http://127.0.0.1:80"
        self.floors = {"bar": -60, "hist": 0, "spec": -90}  # graph floors; hist 0 = follow target
        self._quiet_since: float | None = None
        self.session: str | None = None  # STT session id; readings are kept per session
        self.history_dirty = False  # browsers need the history resent
        self._reset_at = 0.0
        self.alarms: dict[str, bool] = {"silence": False, "no_signal": False}

    # --- persistent state -------------------------------------------------
    def load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def save_state(self) -> None:
        state = {"preset": self.preset["id"], "history_mode": self.history_mode, "stt_url": self.stt_url,
                 "floors": self.floors}
        if self.source:
            state["source"] = self.source.cfg.to_dict()
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(state, indent=2))
        except OSError as exc:
            log.warning("could not save state: %s", exc)

    # --- sessions -------------------------------------------------------------
    def set_session(self, sid: str | None) -> None:
        sid = re.sub(r"[^A-Za-z0-9_.-]", "_", sid) if sid else None
        if sid == self.session:
            return
        self.save_session()
        self.session = sid
        if sid is None:
            return
        log.info("STT session %s", sid)
        self.history.clear()
        self._second = None
        self._reset_at = 0.0
        if self.meter:
            self.meter.reset_integration()
            self.meter.reset_true_peak()
        self.alarms["true_peak"] = False
        self._restore_session(self.meter)
        self._load_history()

    def _session_file(self) -> Path | None:
        return self.log_dir / f"loudness-{self.session}.state.json" if self.log_dir and self.session else None

    def save_session(self) -> None:
        """Keep the running totals so a meter restart can carry on the same session."""
        path = self._session_file()
        if not path or not self.meter or not self.recording:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"reset_at": self._reset_at, **self.meter.dump_integration()}))
            tmp.replace(path)
        except OSError as exc:
            log.warning("could not save session: %s", exc)

    def _restore_session(self, meter: Meter | None) -> None:
        path = self._session_file()
        if not path or not path.is_file():
            return
        try:
            data = json.loads(path.read_text())
            self._reset_at = data["reset_at"]
            if meter:
                meter.restore_integration(data)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("could not restore session: %s", exc)

    def _load_history(self) -> None:
        path = self.log_dir / f"loudness-{self.session}.csv" if self.log_dir and self.session else None
        self.history_dirty = True
        if not path or not path.is_file():
            return
        num = lambda v: float(v) if v else None
        with path.open(newline="") as f:
            for r in csv.DictReader(f):
                try:
                    t = int(datetime.fromisoformat(r["time"]).timestamp())
                    if t > self._reset_at:
                        self.history.append([t, num(r["momentary_max"]), num(r["short_term"]),
                                             num(r["true_peak_max"])])
                except (KeyError, TypeError, ValueError):
                    continue

    # --- control ------------------------------------------------------------
    def set_source(self, cfg: SourceConfig) -> None:
        if self.source:
            self.source.stop()
        self.save_session()
        self.meter = None
        self.history.clear()
        self._load_history()
        self.source = Source(cfg, self._on_format, self._on_audio)
        self.source.start()
        if cfg.kind == "socketio":
            self.stt_url = cfg.target  # history follows the same STT server
        self.save_state()

    def set_preset(self, preset_id: str) -> None:
        self.preset = presets.get(preset_id)
        self.save_state()

    def reset(self) -> None:
        if self.meter:
            self.meter.reset_integration()
        self.history.clear()
        self._reset_at = time.time()
        self.save_session()

    def reset_warning(self) -> None:
        if self.meter:
            self.meter.reset_true_peak()
        self.alarms["true_peak"] = False

    def _on_format(self, rate: int, channels: int) -> None:
        log.info("format: %d Hz, %d channels", rate, channels)
        self.save_session()
        meter = Meter(rate, channels)
        self._restore_session(meter)
        self.meter = meter

    def _on_audio(self, frames) -> None:
        meter = self.meter
        if meter is not None:
            meter.process(frames)

    # --- periodic work --------------------------------------------------------
    def status(self) -> dict:
        return {
            "source": self.source.info() if self.source else None,
            "preset": self.preset,
            "presets": presets.PRESETS,
            "history_mode": self.history_mode,
            "stt_url": self.stt_url,
            "floors": self.floors,
            "alarms": self.alarms,
        }

    def frame(self) -> dict:
        now = time.time()
        live = bool(self.source and self.source.status_now() == "live")
        reading = self.meter.snapshot() if self.meter else None
        self._update_alarms(now, live, reading)
        self._update_history(now, reading)
        return {"t": now, "reading": reading, "recording": self.recording, **self.status()}

    def _update_alarms(self, now: float, live: bool, r: dict | None) -> None:
        self.alarms["no_signal"] = self.source is not None and not live
        st = r and r["short_term"]
        quiet = live and (st is None or st < self.silence_db)
        if not quiet:
            self._quiet_since = None
        elif self._quiet_since is None:
            self._quiet_since = now
        self.alarms["silence"] = bool(quiet and now - self._quiet_since >= self.silence_s)
        if r and any(v is not None and v > self.preset["max_tp"] for v in r["true_peak"]):
            self.alarms["true_peak"] = True

    def _update_history(self, now: float, r: dict | None) -> None:
        if r is None or not self.recording:
            self._second = None
            return
        sec = int(now)
        tp = max((v for v in r["true_peak"] if v is not None), default=None)
        cur = self._second
        if cur is None or cur["t"] != sec:
            if cur is not None:
                row = [cur["t"], cur["m"], cur["s"], cur["tp"]]
                self.history.append(row)
                self._log(row, r)
                if cur["t"] % 5 == 0:
                    self.save_session()
            cur = self._second = {"t": sec, "m": None, "s": None, "tp": None}
        cur["m"] = _max(cur["m"], r["momentary"])
        cur["s"] = r["short_term"]
        cur["tp"] = _max(cur["tp"], tp)

    def _log(self, row: list, r: dict) -> None:
        if not self.log_dir:
            return
        stamp = datetime.fromtimestamp(row[0])
        path = self.log_dir / f"loudness-{self.session or stamp.strftime('%Y-%m-%d')}.csv"
        new = not path.exists()
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "momentary_max", "short_term", "integrated", "lra",
                                "true_peak_max", "silence", "no_signal"])
                w.writerow([stamp.isoformat(timespec="seconds"), row[1], row[2], r["integrated"], r["lra"],
                            row[3], int(self.alarms["silence"]), int(self.alarms["no_signal"])])
        except OSError as exc:
            log.warning("log write failed: %s", exc)


def _max(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _json(obj) -> str:
    return json.dumps(obj, allow_nan=False, default=lambda o: None)


async def broadcaster(app: web.Application) -> None:
    mon: Monitor = app["monitor"]
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        try:
            msg = _json({"type": "frame", **mon.frame()})
            if mon.history_dirty:
                mon.history_dirty = False
                for ws in list(mon.clients):
                    try:
                        await ws.send_str(_json({"type": "history", "rows": list(mon.history)}))
                    except (ConnectionError, RuntimeError):
                        mon.clients.discard(ws)
            for ws in list(mon.clients):
                if ws.closed:
                    mon.clients.discard(ws)
                    continue
                try:
                    await ws.send_str(msg)
                except (ConnectionError, RuntimeError):
                    mon.clients.discard(ws)
        except Exception:
            log.exception("frame failed")
        await asyncio.sleep(max(0.0, FRAME_INTERVAL - (loop.time() - started)))


async def follow_stt(mon: Monitor) -> None:
    """In "stt" mode, record history only while the STT server says it is transcribing."""
    async with ClientSession(timeout=ClientTimeout(total=3)) as session:
        while True:
            running = True
            if mon.history_mode == "stt":
                try:
                    url = mon.stt_url.rstrip("/") + "/api/transcription/status"
                    async with session.get(url) as res:
                        state = (await res.json())["state"]
                        running = bool(state.get("running"))
                        if running and state.get("session_id"):
                            mon.set_session(state["session_id"])
                except Exception:
                    running = False
            if mon.history_mode != "stt":
                mon.set_session(None)
            mon.recording = running or mon.history_mode != "stt"
            await asyncio.sleep(2)


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    mon: Monitor = request.app["monitor"]
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    await ws.send_str(_json({"type": "history", "rows": list(mon.history)}))
    mon.clients.add(ws)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        mon.clients.discard(ws)
    return ws


async def ingest_handler(request: web.Request) -> web.StreamResponse:
    """Clients push audio here, e.g. a tee of what an app sends to a speech-to-text service.

    Query parameters (all optional) switch the meter to this input and describe the audio:
    format=s16le|f32le|mulaw|alaw|auto, rate=16000, channels=1, json_path=media.payload, token=…
    """
    mon: Monitor = request.app["monitor"]
    q = request.query
    token = request.app["ingest_token"]
    if token and q.get("token") != token:
        return web.json_response({"error": "bad or missing token"}, status=401)

    wanted = None
    if any(k in q for k in ("format", "rate", "channels", "json_path")):
        fmt = q.get("format", "auto")
        if fmt not in RAW_FORMATS + ("auto",):
            return web.json_response({"error": f"format must be one of {RAW_FORMATS + ('auto',)}"}, status=400)
        try:
            wanted = SourceConfig(kind="ingest", target="ingest", format=fmt,
                                  sample_rate=int(q.get("rate", 16000 if fmt in RAW_FORMATS else 0)),
                                  channels=int(q.get("channels", 1 if fmt in RAW_FORMATS else 0)),
                                  json_path=q.get("json_path", "auto"))
        except ValueError:
            return web.json_response({"error": "rate and channels must be integers"}, status=400)
    if wanted and (not mon.source or mon.source.cfg != wanted):
        await asyncio.to_thread(mon.set_source, wanted)
    src = mon.source
    if not src or src.cfg.kind != "ingest":
        return web.json_response(
            {"error": "meter is not set to WebSocket ingest; select it in the UI or pass ?format=…&rate=…"},
            status=409)

    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=0)
    await ws.prepare(request)
    log.info("ingest sender connected from %s", request.remote)
    src.new_ingest_session()
    async for msg in ws:
        if mon.source is not src:  # source changed under us
            await ws.close(message=b"meter input changed")
            break
        if msg.type in (WSMsgType.BINARY, WSMsgType.TEXT):
            data = extract_audio(msg.data, src.cfg.json_path)
            if data:
                src.feed(data)
        elif msg.type == WSMsgType.ERROR:
            break
    log.info("ingest sender disconnected")
    return ws


STT_HQ_JOIN, STT_HQ_AUDIO = "join_audio_stream_hq", "audio_chunk_hq"


def stt_defaults(cfg: SourceConfig, hq: bool | None = None) -> SourceConfig:
    """The STT server's audio rooms carry int16 LE PCM: 16 kHz mono (`audio_stream`, the feed
    Whisper and SongListener use) or, with `hq`, the full-quality room (48 kHz stereo unless the
    server's `audio.listen_stream` config says otherwise; then pass --rate/--channels)."""
    if hq is not None:
        cfg.join_event, cfg.audio_event = (STT_HQ_JOIN, STT_HQ_AUDIO) if hq else ("join_audio_stream", "audio_chunk")
    is_hq = cfg.join_event == STT_HQ_JOIN
    if cfg.format == "auto":
        cfg.format = "s16le"
        cfg.sample_rate = cfg.sample_rate or (48000 if is_hq else 16000)
        cfg.channels = cfg.channels or (2 if is_hq else 1)
    return cfg


def lan_addresses() -> list[str]:
    """This machine's LAN IPv4 addresses, primary first (what an encoder on the network should use)."""
    addrs = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packets are sent; this just picks the outbound interface
            addrs.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in addrs and not ip.startswith("127."):
                addrs.append(ip)
    except OSError:
        pass
    return addrs or ["127.0.0.1"]


async def get_netinfo(request: web.Request) -> web.Response:
    protocols = await asyncio.to_thread(ffmpeg_protocols)
    return web.json_response({"addresses": await asyncio.to_thread(lan_addresses),
                              "srt": "srt" in protocols, "rtmp": "rtmp" in protocols})


async def get_status(request: web.Request) -> web.Response:
    return web.json_response(request.app["monitor"].status(), dumps=_json)


async def get_devices(request: web.Request) -> web.Response:
    try:
        devices = await asyncio.to_thread(list_devices)
    except Exception as exc:
        return web.json_response({"error": str(exc), "devices": []}, status=500)
    return web.json_response({"devices": devices})


async def post_source(request: web.Request) -> web.Response:
    body = await request.json()
    cfg = SourceConfig.from_dict(body)
    if cfg.kind == "ingest":
        cfg.target = "ingest"
    if cfg.kind == "socketio":
        if not cfg.target.startswith(("http://", "https://")):
            return web.json_response({"error": "STT server address must start with http:// or https://"}, status=400)
        if cfg.join_event not in ("join_audio_stream", STT_HQ_JOIN):
            return web.json_response({"error": "unknown STT audio stream"}, status=400)
        cfg.audio_event = STT_HQ_AUDIO if cfg.join_event == STT_HQ_JOIN else "audio_chunk"
        stt_defaults(cfg)
    if cfg.kind == "push":
        cfg.target = cfg.push_path
        if cfg.protocol not in ("rtmp", "srt"):
            return web.json_response({"error": "protocol must be rtmp or srt"}, status=400)
        if cfg.protocol not in await asyncio.to_thread(ffmpeg_protocols):
            return web.json_response({"error": f"this ffmpeg build has no {cfg.protocol.upper()} support"}, status=400)
        if not 1 <= cfg.listen_port <= 65535:
            return web.json_response({"error": "port must be 1-65535"}, status=400)
    if cfg.kind not in ("url", "device", "push") + PIPE_KINDS or not str(cfg.target).strip():
        return web.json_response({"error": "kind must be url, device, ws, ingest or push; target is required"},
                                 status=400)
    if cfg.kind in PIPE_KINDS and cfg.format not in RAW_FORMATS + ("auto",):
        return web.json_response({"error": f"format must be one of {RAW_FORMATS + ('auto',)}"}, status=400)
    if cfg.kind == "ws" and not cfg.target.startswith(("ws://", "wss://")):
        return web.json_response({"error": "WebSocket URL must start with ws:// or wss://"}, status=400)
    cfg.target = str(cfg.target).strip()
    await asyncio.to_thread(request.app["monitor"].set_source, cfg)
    return web.json_response({"ok": True})


async def post_preset(request: web.Request) -> web.Response:
    body = await request.json()
    request.app["monitor"].set_preset(body.get("id", ""))
    return web.json_response({"ok": True})


async def post_settings(request: web.Request) -> web.Response:
    body = await request.json()
    mon: Monitor = request.app["monitor"]
    mode = body.get("history_mode")
    if mode not in ("always", "stt"):
        return web.json_response({"error": "unknown history mode"}, status=400)
    mon.history_mode = mode
    for key, value in (body.get("floors") or {}).items():
        if key in mon.floors and type(value) is int and -120 <= value <= 0:
            mon.floors[key] = value
    mon.save_state()
    return web.json_response({"ok": True})


async def post_reset(request: web.Request) -> web.Response:
    request.app["monitor"].reset()
    return web.json_response({"ok": True})


async def post_reset_warning(request: web.Request) -> web.Response:
    request.app["monitor"].reset_warning()
    return web.json_response({"ok": True})


def is_local(request: web.Request) -> bool:
    return request.remote in ("127.0.0.1", "::1", "localhost")


def can_control(request: web.Request) -> bool:
    return request.app["remote_control"] or is_local(request)


@web.middleware
async def control_guard(request: web.Request, handler):
    """Viewers on other machines get a read-only meter unless --allow-remote-control is set."""
    if request.method == "POST" and request.path.startswith("/api/") and not can_control(request):
        return web.json_response({"error": "view-only: settings can be changed on the meter machine"}, status=403)
    res = await handler(request)
    if request.path == "/" or request.path.startswith("/static/"):
        res.headers["Cache-Control"] = "no-cache"  # so updates show without a hard refresh
    return res


async def get_whoami(request: web.Request) -> web.Response:
    return web.json_response({"can_control": can_control(request)})


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC / "index.html")


async def simple_page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC / "simple.html")


async def history_page(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC / "history.html")


async def get_log_days(request: web.Request) -> web.Response:
    d = request.app["monitor"].log_dir
    days = sorted((p.stem[9:] for p in d.glob("loudness-*.csv")), reverse=True) if d else []
    return web.json_response({"days": days})


def read_log(path: Path) -> dict:
    num = lambda v: float(v) if v else None
    rows, integrated = [], None
    with path.open(newline="") as f:
        for r in csv.DictReader(f):
            try:
                t = int(datetime.fromisoformat(r["time"]).timestamp())
                rows.append([t, num(r["momentary_max"]), num(r["short_term"]), num(r["true_peak_max"])])
                integrated = num(r["integrated"])
            except (KeyError, TypeError, ValueError):
                continue
    return {"rows": rows, "integrated": integrated}


async def get_log(request: web.Request) -> web.Response:
    d = request.app["monitor"].log_dir
    day = request.match_info["day"]
    path = d / f"loudness-{day}.csv" if d else None
    if not path or not path.is_file():
        return web.json_response({"error": "no log for that day"}, status=404)
    return web.json_response(await asyncio.to_thread(read_log, path))


def make_app(mon: Monitor, ingest_token: str = "", remote_control: bool = False) -> web.Application:
    app = web.Application(middlewares=[control_guard])
    app["monitor"] = mon
    app["ingest_token"] = ingest_token
    app["remote_control"] = remote_control
    app.router.add_get("/", index)
    app.router.add_get("/simple", simple_page)
    app.router.add_get("/history", history_page)
    app.router.add_get("/api/logs", get_log_days)
    app.router.add_get(r"/api/logs/{day:[A-Za-z0-9_.-]+}", get_log)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/ingest", ingest_handler)
    app.router.add_get("/api/status", get_status)
    app.router.add_get("/api/devices", get_devices)
    app.router.add_get("/api/netinfo", get_netinfo)
    app.router.add_get("/api/whoami", get_whoami)
    app.router.add_post("/api/source", post_source)
    app.router.add_post("/api/preset", post_preset)
    app.router.add_post("/api/settings", post_settings)
    app.router.add_post("/api/reset", post_reset)
    app.router.add_post("/api/reset-warning", post_reset_warning)
    app.router.add_static("/static", STATIC)

    async def start_bg(app):
        app["broadcaster"] = asyncio.create_task(broadcaster(app))
        mon.recording = mon.history_mode != "stt"
        app["follower"] = asyncio.create_task(follow_stt(mon))

    async def stop_bg(app):
        app["broadcaster"].cancel()
        app["follower"].cancel()
        mon.save_session()
        if mon.source:
            await asyncio.to_thread(mon.source.stop)

    app.on_startup.append(start_bg)
    app.on_cleanup.append(stop_bg)
    return app


def main() -> None:
    p = argparse.ArgumentParser(description="Loudness meter for audio streams and devices")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--url", help="stream URL or file to monitor (anything ffmpeg can open)")
    src.add_argument("--device", help="capture device id (see --list-devices)")
    src.add_argument("--ws", metavar="URL", help="connect to a WebSocket that streams audio (ws:// or wss://)")
    src.add_argument("--ingest", action="store_true",
                     help="receive audio pushed to ws://HOST:PORT/ingest (e.g. a copy of STT audio)")
    src.add_argument("--stt", metavar="URL",
                     help="join an STT server's Socket.IO audio stream, e.g. http://192.168.2.62:80 (as SongListener)")
    src.add_argument("--listen", choices=("rtmp", "srt"),
                     help="receive a stream pushed by an encoder (ATEM, Web Presenter, OBS) over RTMP or SRT")
    p.add_argument("--stt-hq", action="store_true",
                   help="with --stt: the full-quality stream (48 kHz stereo) instead of the 16 kHz mono feed")
    p.add_argument("--listen-port", type=int, default=0, help="port for --listen (default 1935 RTMP, 9000 SRT)")
    p.add_argument("--stream-path", default="live/meter", help="RTMP app/key path for --listen")
    p.add_argument("--format", default="auto", choices=RAW_FORMATS + ("auto",),
                   help="WebSocket audio encoding; raw formats also need --rate and --channels")
    p.add_argument("--json-path", default="auto", help="JSON field with base64 audio, e.g. media.payload")
    p.add_argument("--header", action="append", default=[], metavar="'Name: value'",
                   help="extra header for --ws (repeatable), e.g. 'Authorization: Bearer …'")
    p.add_argument("--init-message", default="", help="text message sent after --ws connects")
    p.add_argument("--ingest-token", default="", help="require ?token=… on /ingest")
    p.add_argument("--list-devices", action="store_true", help="print capture devices and exit")
    p.add_argument("--channels", type=int, default=0, help="force channel count (default: follow source)")
    p.add_argument("--rate", type=int, default=0, help="force sample rate (default: follow source)")
    p.add_argument("--preset", help="target preset id, e.g. ebu-r128, atsc-a85, streaming-14")
    p.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 to allow other machines)")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--allow-remote-control", action="store_true",
                   help="let other machines change source/preset/reset (default: they can only view)")
    p.add_argument("--log-dir", type=Path, help="write a per-second CSV loudness log here")
    p.add_argument("--history-follows", metavar="URL", default="",
                   help="default to recording history only while this STT server transcribes")
    p.add_argument("--silence-db", type=float, default=-60.0, help="silence alarm threshold, LUFS short-term")
    p.add_argument("--silence-seconds", type=float, default=10.0)
    p.add_argument("--state", type=Path, default=Path.home() / ".config" / "loudmeter" / "state.json",
                   help="where the last source/preset are remembered")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.list_devices:
        for d in list_devices():
            print(f"{d['id']:>16}  {d['name']}")
        return

    mon = Monitor(args.state, args.log_dir, args.silence_db, args.silence_seconds)
    state = mon.load_state()
    mon.preset = presets.get(args.preset or state.get("preset", presets.DEFAULT_PRESET))

    if args.history_follows:
        mon.history_mode, mon.stt_url = "stt", args.history_follows
    mon.history_mode = state.get("history_mode", mon.history_mode)  # the Settings menu wins
    mon.stt_url = state.get("stt_url", mon.stt_url)
    mon.floors.update(state.get("floors", {}))
    saved = state.get("source") or {}
    if saved.get("kind") == "socketio":
        mon.stt_url = saved["target"]

    ws_opts = dict(format=args.format, json_path=args.json_path, channels=args.channels, sample_rate=args.rate)
    if args.url or args.device:
        cfg = SourceConfig(kind="url" if args.url else "device", target=args.url or args.device,
                           channels=args.channels, sample_rate=args.rate)
    elif args.ws:
        headers = dict(h.split(":", 1) for h in args.header if ":" in h)
        cfg = SourceConfig(kind="ws", target=args.ws, init_message=args.init_message,
                           headers={k.strip(): v.strip() for k, v in headers.items()}, **ws_opts)
    elif args.stt:
        cfg = stt_defaults(SourceConfig(kind="socketio", target=args.stt, **ws_opts), hq=args.stt_hq)
    elif args.listen:
        cfg = SourceConfig(kind="push", protocol=args.listen, port=args.listen_port, target=args.stream_path,
                           channels=args.channels, sample_rate=args.rate)
        print(f"Encoder should stream to: {args.listen}://{lan_addresses()[0]}:{cfg.listen_port}"
              + (f"/{cfg.push_path.rsplit('/', 1)[0]}  (stream key: {cfg.push_path.rsplit('/', 1)[-1]})"
                 if args.listen == "rtmp" else ""), flush=True)
    elif args.ingest:
        cfg = SourceConfig(kind="ingest", target="ingest", **ws_opts)
    elif state.get("source"):
        cfg = SourceConfig.from_dict(state["source"])
    else:
        cfg = None
    if cfg:
        mon.set_source(cfg)

    print(f"Loudness meter UI: http://localhost:{args.port}", flush=True)
    if args.host in ("0.0.0.0", "::"):
        for ip in lan_addresses():
            print(f"  on the network: http://{ip}:{args.port}"
                  + ("" if args.allow_remote_control else "  (view-only from other machines)"), flush=True)
    web.run_app(make_app(mon, args.ingest_token, args.allow_remote_control), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
