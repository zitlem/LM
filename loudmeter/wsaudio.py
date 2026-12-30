"""WebSocket audio: decoding messages from STT-style audio sockets.

Binary messages are taken as audio bytes. Text messages are parsed as JSON and
base64 audio is pulled from a field, e.g. Twilio Media Streams
(``media.payload``), OpenAI Realtime (``audio`` / ``delta`` on audio events),
or a custom ``{"audio": "..."}`` / ``{"data": "..."}`` envelope.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import threading
from typing import Callable

import aiohttp

log = logging.getLogger(__name__)

AUTO_PATHS = ["audio", "media.payload", "payload", "data", "chunk"]


def _dig(obj, path: str):
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _b64(value) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def extract_audio(message: str | bytes, json_path: str = "auto") -> bytes | None:
    """Audio bytes carried by one WebSocket message, or None for control messages."""
    if isinstance(message, (bytes, bytearray, memoryview)):
        return bytes(message)
    try:
        obj = json.loads(message)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if json_path and json_path != "auto":
        return _b64(_dig(obj, json_path))
    for path in AUTO_PATHS:
        if (data := _b64(_dig(obj, path))) is not None:
            return data
    # "delta" carries text as well as audio in some APIs; only trust it on audio events
    if "audio" in str(obj.get("type", "")):
        return _b64(obj.get("delta"))
    return None


def run_client(
    url: str,
    headers: dict[str, str],
    init_message: str,
    json_path: str,
    sink: Callable[[bytes], None],
    stop: threading.Event,
) -> None:
    """Connect to an audio WebSocket and pass audio to `sink` until it closes or `stop` is set.

    Raises on connection errors so the caller can report them and reconnect.
    """
    asyncio.run(_client(url, headers, init_message, json_path, sink, stop))


async def _client(url, headers, init_message, json_path, sink, stop) -> None:
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.ws_connect(url, headers=headers or None, heartbeat=20, max_msg_size=0) as ws:
            log.info("websocket connected: %s", url)
            if init_message:
                await ws.send_str(init_message)
            while not stop.is_set():
                try:
                    msg = await ws.receive(timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if msg.type in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.TEXT):
                    data = extract_audio(msg.data, json_path)
                    if data:
                        sink(data)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise ConnectionError(f"websocket error: {ws.exception()}")
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    raise ConnectionError(f"websocket closed by server (code {ws.close_code})")


def run_socketio(
    url: str,
    join_event: str,
    audio_event: str,
    sink: Callable[[bytes], None],
    stop,
    on_connect: Callable[[bool], None],
    on_level: Callable[[dict], None],
    on_info: Callable[[dict], None] = lambda info: None,
) -> None:
    """Join an STT server's Socket.IO audio room and pass binary audio events to `sink`.

    Matches the STT server SongListener uses: emit ``join_audio_stream``, receive
    ``audio_chunk`` (int16 LE PCM, 16 kHz mono, 1 s each, taken before VAD) and
    ``audio_level`` (``music_prob`` / ``audio_type``). Newer servers also send
    ``audio_stream_info`` (``sample_rate``, e.g. 48000 for the HQ feed), passed to
    `on_info`. Returns or raises when the connection ends so the caller can reconnect.
    """
    asyncio.run(_socketio(url, join_event, audio_event, sink, stop, on_connect, on_level, on_info))


async def _socketio(url, join_event, audio_event, sink, stop, on_connect, on_level, on_info) -> None:
    import socketio  # imported here so the other inputs work without it

    sio = socketio.AsyncClient(reconnection=False)
    closed = asyncio.Event()

    @sio.event
    async def connect():
        log.info("socket.io connected: %s", url)
        on_connect(True)
        if join_event:
            await sio.emit(join_event)

    @sio.event
    async def disconnect(*_):
        on_connect(False)
        closed.set()

    @sio.on(audio_event)
    async def audio(data, *_):
        if isinstance(data, (bytes, bytearray, memoryview)):
            sink(bytes(data))
        elif (decoded := extract_audio(json.dumps(data) if isinstance(data, dict) else data)) is not None:
            sink(decoded)

    @sio.on("audio_level")
    async def level(data, *_):
        if isinstance(data, dict):
            on_level(data)

    @sio.on("audio_stream_info")
    async def info(data, *_):
        if isinstance(data, dict):
            log.info("audio stream info: %s", data)
            on_info(data)

    try:
        await sio.connect(url, transports=["websocket"], wait_timeout=15)
        while not stop.is_set() and not closed.is_set():
            await asyncio.sleep(0.5)
        if not closed.is_set():
            if join_event.startswith("join_"):
                await sio.emit("leave_" + join_event[len("join_"):])
            await sio.disconnect()
        elif not stop.is_set():
            raise ConnectionError("STT server closed the connection")
    finally:
        on_connect(False)
        if sio.connected:
            await sio.disconnect()
