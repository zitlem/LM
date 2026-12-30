"""Audio input through ffmpeg: network streams, files, audio devices and WebSockets.

Everything is decoded by an ffmpeg subprocess to interleaved float32 PCM on
stdout, so any protocol or codec ffmpeg understands works (HTTP/Icecast, HLS,
RTMP, SRT, RTP/UDP multicast, RTSP, files), as do USB and built-in interfaces
via avfoundation (macOS) or ALSA/PulseAudio (Linux). WebSocket audio, which
ffmpeg cannot open itself, is bridged into ffmpeg's stdin.
"""

from __future__ import annotations

import functools
import logging
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace

import numpy as np

from .wsaudio import run_client, run_socketio

log = logging.getLogger(__name__)

CHUNK_FRAMES = 1024
STALL_REPORT_S = 2.0  # show "stalled" after this long without audio
STALL_RESTART_S = 10.0  # then restart ffmpeg
CONNECT_TIMEOUT_S = 30.0
DEVICE_POLL_S = 3.0  # how often to look for a device that isn't plugged in
PIPE_KINDS = ("ws", "ingest", "socketio")  # sources fed to ffmpeg through stdin
WAITING_KINDS = ("ingest", "push")  # sources that wait for a sender to connect to us
RAW_FORMATS = ("s16le", "s24le", "s32le", "f32le", "mulaw", "alaw")
PCM_BY_BIT_DEPTH = {16: "s16le", 24: "s24le", 32: "s32le"}
BYTES_PER_SAMPLE = {"s16le": 2, "s24le": 3, "s32le": 4, "f32le": 4, "mulaw": 1, "alaw": 1}
# Raw socket audio often arrives in bursts (the STT server sends 1 s per message); it is released
# to ffmpeg at playback speed in small slices so the meter moves smoothly instead of jumping.
PACE_SLICE_S = 0.02
PACE_MAX_BACKLOG_S = 3.0  # drop older audio beyond this so the meter stays close to live


@dataclass
class SourceConfig:
    # "url", "device", "ws" (connect to a socket), "ingest" (clients send to us over WebSocket),
    # "socketio" (an STT server's Socket.IO audio room) or "push" (an encoder such as an ATEM or
    # Web Presenter streams RTMP/SRT to us)
    kind: str = "url"
    target: str = ""  # stream URL / file path, device id, ws:// URL, or RTMP app/key path for "push"
    channels: int = 0  # 0 = keep the source's layout (streams) / stereo (devices)
    sample_rate: int = 0  # 0 = keep the source's rate (streams) / 48 kHz (devices)
    realtime: bool | None = None  # pace reading at playback speed; None = auto (files only)
    # WebSocket sources. For raw formats, channels/sample_rate describe the incoming audio.
    format: str = "auto"  # "auto" (WAV/WebM/Ogg/MP3… detected by ffmpeg) or one of RAW_FORMATS
    json_path: str = "auto"  # field holding base64 audio in JSON text messages, e.g. "media.payload"
    headers: dict | None = None  # extra HTTP headers for "ws", e.g. Authorization
    init_message: str = ""  # sent after connecting ("ws"), e.g. a subscribe request
    # "socketio" sources: events for joining the audio room and carrying the audio.
    join_event: str = "join_audio_stream"
    audio_event: str = "audio_chunk"
    # "push" sources: the meter listens and the encoder connects to it.
    protocol: str = "rtmp"  # "rtmp" or "srt"
    port: int = 0  # 0 = 1935 for RTMP, 9000 for SRT

    @property
    def listen_port(self) -> int:
        return self.port or (9000 if self.protocol == "srt" else 1935)

    @property
    def push_path(self) -> str:
        path = self.target.strip("/") or "meter"
        return path if "/" in path else f"live/{path}"  # RTMP needs app/key; a bare key goes under "live"

    @property
    def raw(self) -> bool:
        return self.kind in PIPE_KINDS and self.format in RAW_FORMATS

    @classmethod
    def from_dict(cls, d: dict) -> SourceConfig:
        fields = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in fields})

    def to_dict(self) -> dict:
        return asdict(self)


@functools.cache
def ffmpeg_protocols() -> frozenset[str]:
    out = subprocess.run([ffmpeg_bin(), "-hide_banner", "-protocols"], capture_output=True, text=True).stdout
    return frozenset(line.strip() for line in out.splitlines())


def ffmpeg_bin(name: str = "ffmpeg") -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} not found on PATH; install ffmpeg first")
    return path


def list_devices() -> list[dict]:
    """Audio capture devices as [{id, name}], where id is what SourceConfig.target expects."""
    if sys.platform == "darwin":
        proc = subprocess.run(
            [ffmpeg_bin(), "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True, text=True, timeout=10,
        )
        devices, in_audio = [], False
        for line in proc.stderr.splitlines():
            if "audio devices" in line:
                in_audio = True
            elif "video devices" in line:
                in_audio = False
            elif in_audio and (m := re.search(r"\]\s*\[(\d+)\]\s*(.+)$", line)):
                # avfoundation accepts the device name, which stays valid when USB devices are renumbered
                devices.append({"id": m.group(2).strip(), "name": f"{m.group(2).strip()} [{m.group(1)}]"})
        return devices

    devices = [{"id": "pulse:default", "name": "System default (PulseAudio/PipeWire)"}]
    if shutil.which("arecord"):
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=10).stdout
        for m in re.finditer(r"card (\d+): \S+ \[(.+?)\], device (\d+): .*?\[(.*?)\]", out):
            card, cname, dev, dname = m.groups()
            devices.append({"id": f"alsa:hw:{card},{dev}", "name": f"{cname} – {dname} (hw:{card},{dev})"})
    return devices


def resolve_device(target: str) -> str | None:
    """Device id for `target`: an exact id, or the first device whose name contains it
    (case-insensitive), so "Blackmagic" finds the device whenever it is plugged in.
    Returns None while no such device is connected."""
    if target.startswith(("alsa:", "pulse:")):
        return target  # explicit Linux device ids are used as given
    devices = list_devices()
    for d in devices:
        if d["id"] == target:
            return d["id"]
    needle = target.lower()
    for d in devices:
        if needle in d["name"].lower():
            return d["id"]
    return None


def read_wav_header(stream) -> tuple[int, int]:
    """Parse the RIFF/WAVE header ffmpeg writes to a pipe; returns (sample_rate, channels)."""

    def exact(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = stream.read(n - len(buf))
            if not chunk:
                raise EOFError("stream ended before audio started")
            buf += chunk
        return buf

    riff = exact(12)
    if riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
        raise ValueError("ffmpeg did not produce a WAV stream")
    rate = channels = 0
    while True:
        cid, size = exact(4), struct.unpack("<I", exact(4))[0]
        if cid == b"data":
            if not rate:
                raise ValueError("WAV data before fmt chunk")
            return rate, channels
        body = exact(size + (size & 1))
        if cid == b"fmt ":
            channels, rate = struct.unpack("<HI", body[2:8])


def build_command(cfg: SourceConfig) -> list[str]:
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "warning", "-nostdin"]
    if cfg.kind == "device":
        backend, _, dev = cfg.target.partition(":") if ":" in cfg.target else ("", "", cfg.target)
        if sys.platform == "darwin":
            cmd += ["-f", "avfoundation", "-i", f":{cfg.target}"]
        elif backend == "pulse":
            cmd += ["-f", "pulse", "-i", dev or "default"]
        else:
            cmd += ["-f", "alsa", "-i", dev or cfg.target]
    elif cfg.kind == "push":
        cmd += ["-analyzeduration", "2000000"]
        if cfg.protocol == "srt":
            cmd += ["-i", f"srt://0.0.0.0:{cfg.listen_port}?mode=listener"]
        else:
            # any stream key is accepted (ffmpeg only warns when it differs)
            cmd += ["-listen", "1", "-i", f"rtmp://0.0.0.0:{cfg.listen_port}/{cfg.push_path}"]
    elif cfg.kind in PIPE_KINDS:
        if cfg.raw:
            cmd += ["-f", cfg.format, "-ar", str(cfg.sample_rate or 16000), "-ac", str(cfg.channels or 1)]
        cmd += ["-i", "pipe:0"]
        cmd += ["-flush_packets", "1"]  # don't let the pipe buffer re-chunk low-rate audio
    else:
        target = cfg.target
        is_file = os.path.exists(target)
        realtime = cfg.realtime if cfg.realtime is not None else is_file
        if realtime:
            cmd += ["-re"]
        if not is_file:
            cmd += ["-analyzeduration", "2000000"]  # default 5 s delays the start of live streams
        if target.startswith(("http://", "https://")):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        if is_file:
            cmd += ["-stream_loop", "-1"]  # keep test files playing like a stream
        cmd += ["-i", target]
    cmd += ["-vn", "-sn", "-dn", "-map", "0:a" if cfg.kind == "device" else "0:a:0"]
    if not cfg.raw:  # raw input already declares its layout; otherwise these convert the output
        channels = cfg.channels or (2 if cfg.kind == "device" else 0)
        rate = cfg.sample_rate or (48000 if cfg.kind == "device" else 0)
        if channels:
            cmd += ["-ac", str(channels)]
        if rate:
            cmd += ["-ar", str(rate)]
    cmd += ["-f", "wav", "-acodec", "pcm_f32le", "-rf64", "never", "pipe:1"]
    return cmd


class Source:
    """Runs ffmpeg, feeds decoded audio to a callback and restarts on failure."""

    def __init__(self, cfg: SourceConfig, on_format, on_audio):
        self.cfg = cfg
        self.on_format = on_format  # (sample_rate, channels) -> None, before first audio
        self.on_audio = on_audio  # (np.ndarray frames x channels) -> None
        self.status = "starting"
        self.error = ""
        self.rate = 0
        self.channels = 0
        self.connected_since: float | None = None
        self.restarts = 0
        self.device_name = ""
        self.level: dict | None = None  # latest "audio_level" from an STT server (music_prob etc.)
        # Format announced by the STT server's "audio_stream_info" (overrides the configured raw format)
        self._announced: tuple[int, int, str] | None = None
        self._format_changed = False
        self._feed_connected = False
        self._stderr: deque[str] = deque(maxlen=20)
        self._started = self._last_data = 0.0
        self._kill_reason = ""
        self._feed_error = ""
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=500)  # "ingest" audio from the server
        self._thread = threading.Thread(target=self._run, name="source", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
        self._thread.join(timeout=5)

    def info(self) -> dict:
        return {
            "config": self.cfg.to_dict(),
            "status": self.status_now(),
            "error": self.error,
            "sample_rate": self.rate,
            "channels": self.channels,
            "connected_since": self.connected_since,
            "restarts": self.restarts,
            "device_name": self.device_name,
            "level": self.level if self._feed_connected else None,
        }

    def feed(self, data: bytes) -> None:
        """Audio from an ingest WebSocket client. Never blocks; drops audio if ffmpeg falls behind."""
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            log.warning("ingest queue full; dropping audio")

    def new_ingest_session(self) -> None:
        """A sender connected: start a fresh decoder so a new container header is parsed cleanly."""
        proc = self._proc
        if proc and proc.poll() is None and self.status != "waiting":
            # A fresh queue so the old feeder thread can't swallow the new sender's first chunk.
            self._queue = queue.Queue(maxsize=500)
            self._kill_reason = "new sender connected"
            proc.kill()

    def status_now(self) -> str:
        idle = time.time() - self._last_data > STALL_REPORT_S
        if self.cfg.kind == "socketio" and self._feed_connected and (idle or self.status != "live"):
            return "waiting"  # connected; the STT server only sends audio while it is transcribing
        if self.status == "live" and idle:
            return "stalled"
        return self.status

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            was_live = False
            try:
                cfg = self.cfg
                if cfg.kind == "socketio" and self._announced:
                    rate, channels, fmt = self._announced
                    cfg = replace(cfg, sample_rate=rate, channels=channels, format=fmt)
                self._format_changed = False
                if cfg.kind == "device":
                    device = resolve_device(cfg.target)
                    if device is None:
                        self.status = "waiting"
                        self.error = f"device matching '{cfg.target}' not connected"
                        self._stop.wait(DEVICE_POLL_S)
                        continue
                    cfg = replace(cfg, target=device)
                    self.device_name = device
                cmd = build_command(cfg)
                log.info("starting: %s", " ".join(cmd))
                self.status = "waiting" if self.cfg.kind in WAITING_KINDS else "connecting"
                self._stderr.clear()
                self._started = self._last_data = time.time()
                stdin = subprocess.PIPE if self.cfg.kind in PIPE_KINDS else subprocess.DEVNULL
                self._proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                threading.Thread(target=self._drain_stderr, args=(self._proc,), daemon=True).start()
                if self.cfg.kind in PIPE_KINDS:
                    threading.Thread(target=self._feed_stdin, args=(self._proc, cfg), daemon=True).start()
                threading.Thread(target=self._watchdog, args=(self._proc,), daemon=True).start()
                if self._pump(self._proc):
                    backoff = 1.0  # it ran for a while; reconnect quickly
                was_live = self.connected_since is not None
                if self._proc.poll() is None:
                    self._proc.terminate()
                self._proc.wait()
                err = " | ".join(list(self._stderr)[-3:])
                self.error = self._kill_reason or self._feed_error or err or f"ffmpeg exited with code {self._proc.returncode}"
            except Exception as exc:  # keep the monitor alive whatever happens
                log.warning("source failed: %s", exc)
                self.error = " | ".join(list(self._stderr)[-3:]) or str(exc)
            self.connected_since = None
            if self._stop.is_set():
                break
            if self._format_changed:
                continue  # same sender, new format: restart the decoder straight away
            if self.cfg.kind == "ingest" or (self.cfg.kind == "push" and was_live):
                self._stop.wait(0.2)  # the sender went away; listen again straight away
            else:
                self.status = "reconnecting"
                self.restarts += 1
                log.warning("source lost (%s); retrying in %.0fs", self.error, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, DEVICE_POLL_S if cfg.kind == "device" else 30.0)
        self.status = "stopped"

    def _watchdog(self, proc: subprocess.Popen) -> None:
        """Kill ffmpeg if it stops delivering audio (UDP/multicast never signal EOF)."""
        self._kill_reason = ""
        while proc.poll() is None and not self._stop.is_set():
            idle = time.time() - self._last_data
            if (self.cfg.kind == "ingest" or (self.cfg.kind == "push" and self.status == "waiting")
                    or (self.cfg.kind == "socketio" and self._feed_connected)):
                time.sleep(0.5)  # waiting for a sender is normal, not a failure
                continue
            limit = STALL_RESTART_S if self.status == "live" else CONNECT_TIMEOUT_S
            if idle > limit:
                self._kill_reason = f"no audio for {idle:.0f}s"
                log.warning("%s; restarting ffmpeg", self._kill_reason)
                proc.kill()
                return
            time.sleep(0.5)

    def _feed_stdin(self, proc: subprocess.Popen, cfg: SourceConfig) -> None:
        """Bridge WebSocket audio into ffmpeg; closing stdin ends the ffmpeg run.

        `cfg` is the effective config (with any format the STT server announced)."""
        self._feed_error = ""
        assert proc.stdin is not None
        dead = threading.Event()  # stop the client when ffmpeg goes away too
        threading.Thread(target=lambda: (proc.wait(), dead.set()), daemon=True).start()

        def raw_write(data: bytes) -> None:
            proc.stdin.write(data)
            proc.stdin.flush()

        write = raw_write
        pacer = None
        if cfg.raw:
            frame_bytes = BYTES_PER_SAMPLE[cfg.format] * (cfg.channels or 1)
            pacer = _Pacer((cfg.sample_rate or 16000) * frame_bytes, frame_bytes, raw_write,
                           _AnyEvent(self._stop, dead))
            write = pacer.put

        try:
            if self.cfg.kind == "socketio":

                def connected(up: bool) -> None:
                    self._feed_connected = up
                    if not up:
                        self.level = None

                run_socketio(self.cfg.target, self.cfg.join_event, self.cfg.audio_event, write,
                             _AnyEvent(self._stop, dead), connected, self._set_level,
                             lambda info: self._set_stream_info(info, proc))
            elif self.cfg.kind == "ws":
                stop = _AnyEvent(self._stop, dead)
                run_client(self.cfg.target, self.cfg.headers or {}, self.cfg.init_message,
                           self.cfg.json_path, write, stop)
                if not self._stop.is_set() and not dead.is_set():
                    self._feed_error = "websocket closed"
            else:
                q = self._queue
                while proc.poll() is None and not self._stop.is_set():
                    try:
                        write(q.get(timeout=0.5))
                    except queue.Empty:
                        continue
        except (BrokenPipeError, ValueError):
            pass  # ffmpeg exited
        except Exception as exc:
            self._feed_error = f"websocket: {exc}"
            log.warning("%s", self._feed_error)
        finally:
            if pacer:
                pacer.close()
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _set_stream_info(self, info: dict, proc: subprocess.Popen) -> None:
        """Follow the sample rate the STT server announces (16 kHz normally, higher for its HQ feed)."""
        try:
            rate = int(info.get("sample_rate") or 0)
            channels = int(info.get("channels") or 1)
            bits = int(info.get("bit_depth") or 16)
        except (TypeError, ValueError):
            return
        fmt = PCM_BY_BIT_DEPTH.get(bits)
        if rate <= 0 or channels <= 0 or fmt is None:
            log.warning("ignoring unsupported audio_stream_info: %s", info)
            return
        current = self._announced or (self.cfg.sample_rate or 16000, self.cfg.channels or 1, self.cfg.format)
        self._announced = (rate, channels, fmt)
        if self._announced != current and proc.poll() is None:
            log.info("STT stream format is now %d Hz, %d ch, %s; restarting decoder", rate, channels, fmt)
            self._format_changed = True
            self._kill_reason = f"stream format changed to {rate} Hz"
            proc.kill()

    def _set_level(self, data: dict) -> None:
        self.level = data

    def _pump(self, proc: subprocess.Popen) -> bool:
        """Read PCM until EOF. Returns True if audio flowed for more than 10 s."""
        assert proc.stdout is not None
        rate, channels = read_wav_header(proc.stdout)
        if (rate, channels) != (self.rate, self.channels):
            self.rate, self.channels = rate, channels
            self.on_format(rate, channels)
        frame_bytes = 4 * channels
        want = CHUNK_FRAMES * frame_bytes
        pending = b""
        started = None
        while not self._stop.is_set():
            data = proc.stdout.read1(want)
            if not data:
                break
            self._last_data = time.time()
            if started is None:
                started = self.connected_since = self._last_data
                self.status = "live"
                self.error = ""
            pending += data
            usable = len(pending) - len(pending) % frame_bytes
            if usable:
                frames = np.frombuffer(pending[:usable], dtype="<f4").reshape(-1, channels)
                pending = pending[usable:]
                self.on_audio(frames)
        return started is not None and time.time() - started > 10

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line:
                self._stderr.append(line)
                log.debug("ffmpeg: %s", line)


class _AnyEvent:
    """Read-only view that is set when any of several events is set."""

    def __init__(self, *events: threading.Event):
        self.events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self.events)


class _Pacer:
    """Releases raw PCM to `sink` at playback speed in small slices, from its own thread."""

    def __init__(self, byte_rate: int, frame_bytes: int, sink, stop):
        self.byte_rate = byte_rate
        self.frame_bytes = frame_bytes
        self.slice = max(frame_bytes, int(byte_rate * PACE_SLICE_S) // frame_bytes * frame_bytes)
        self.max_backlog = max(self.slice, int(byte_rate * PACE_MAX_BACKLOG_S) // frame_bytes * frame_bytes)
        self.sink = sink
        self.stop = stop
        self._buf = bytearray()
        self._closed = False
        self._cond = threading.Condition()
        self._thread = threading.Thread(target=self._run, name="pacer", daemon=True)
        self._thread.start()

    def put(self, data: bytes) -> None:
        with self._cond:
            self._buf += data
            excess = len(self._buf) - self.max_backlog
            if excess > 0:
                excess += -excess % self.slice  # keep slices frame-aligned
                del self._buf[:excess]
                log.warning("audio backlog over %.0fs; dropped %.2fs", PACE_MAX_BACKLOG_S, excess / self.byte_rate)
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()
        self._thread.join(timeout=2)

    def _run(self) -> None:
        due = time.monotonic()
        while True:
            with self._cond:
                while len(self._buf) < self.frame_bytes and not self._closed and not self.stop.is_set():
                    self._cond.wait(0.25)
                if self._closed or self.stop.is_set():
                    return
                n = min(self.slice, len(self._buf) - len(self._buf) % self.frame_bytes)
                chunk = bytes(self._buf[:n])
                del self._buf[:n]
            now = time.monotonic()
            if now > due + 0.25:
                due = now  # a gap between bursts: start again from now rather than catching up
            elif due > now:
                time.sleep(due - now)
            try:
                self.sink(chunk)
            except (BrokenPipeError, ValueError, OSError):
                return  # ffmpeg exited
            due += len(chunk) / self.byte_rate
