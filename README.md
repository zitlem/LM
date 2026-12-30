# loudmeter

A loudness meter in the spirit of the TC Clarity M, built from the public standards
(ITU-R BS.1770-4, EBU R128 / Tech 3341 / Tech 3342) instead of TC's firmware.
It monitors **network streams**, **WebSocket audio** (e.g. speech-to-text feeds) and
**physical/USB audio inputs** and shows the
result in a browser.

Measures: momentary, short-term and integrated loudness (LUFS), loudness range
(LRA), true peak (4× oversampled, per channel), sample peak, stereo correlation,
vectorscope, 1/3-octave spectrum and a loudness history. Mono, stereo, 5.0 and
5.1 (LFE excluded from loudness, surrounds weighted +1.5 dB).

Monitoring extras: auto-reconnect with back-off, stall detection (UDP/multicast
streams that silently stop), silence alarm, true-peak / short-term over alarms
per preset, per-second CSV logging, and the last source is remembered across
restarts.

## Run

Needs `ffmpeg` and [`uv`](https://docs.astral.sh/uv/).

```sh
uv run loudmeter --url https://example.com/live.m3u8      # any stream ffmpeg can open
uv run loudmeter --list-devices                            # find a USB / built-in input
uv run loudmeter --device "Scarlett 2i2 USB"               # macOS: device name
uv run loudmeter --device alsa:hw:1,0                      # Linux: ALSA card,device
uv run loudmeter --ingest                                  # receive WebSocket audio (see below)
uv run loudmeter --listen rtmp                             # let an ATEM / encoder stream to the meter
uv run loudmeter --stt http://192.168.2.62:80              # the STT server's audio feed
uv run loudmeter --stt http://192.168.2.62:80 --stt-hq     # …its full-quality stream (48 kHz stereo)
```

Then open http://localhost:8770. The **Source…** button switches between streams
and devices without restarting.

Stream examples: `http://host:8000/stream.mp3` (Icecast), `…/index.m3u8` (HLS),
`rtmp://…`, `srt://host:9000`, `udp://@239.1.1.1:5000` (multicast MPEG-TS),
`rtsp://…`, or a local file (looped at playback speed, handy for testing).

## Blackmagic ATEM / Web Presenter

Two ways to meter an ATEM Mini Pro / Extreme or a Blackmagic Web Presenter:

- **USB (recommended while you are also streaming live):** the ATEM's USB-C webcam
  output appears as an audio input. Pick it under **Audio device** (or
  `--device "Blackmagic Design"`, name as shown by `--list-devices`). This meters
  the program audio without touching your YouTube/Twitch stream.
- **Encoder push:** the meter acts as the streaming server and the ATEM streams to it:

  ```sh
  uv run loudmeter --listen rtmp --stream-path atem
  # Encoder should stream to: rtmp://192.168.x.x:1935/live  (stream key: atem)
  ```

  Enter that server URL and key as a custom RTMP destination in ATEM Software Control
  (Output → Live Stream) or Web Presenter Setup, then press **On Air**. This meters the
  encoded stream itself (what viewers would hear), but the ATEM can only stream to one
  destination, so use it for rehearsal/QC or on a second encoder. `--listen srt`
  (port 9000, listener mode) works if your ffmpeg build includes SRT; Homebrew's
  default build does not. macOS may ask once to allow incoming connections.

## STT server (same feed as SongListener)

```sh
uv run loudmeter --stt http://192.168.2.62:80
```

Joins the STT server's Socket.IO audio room (`join_audio_stream` → `audio_chunk`, int16 LE
PCM, 16 kHz mono, 1 s per chunk, taken before VAD) exactly like SongListener, and shows
the server's `music_prob` in the header. It runs alongside SongListener without affecting
it.

That feed is what Whisper hears, so it is band-limited and mono: the spectrum stops at
8 kHz, true peak under-reads, correlation and the vectorscope have nothing to show, and a
stereo source reads about 3 dB low after the downmix. For real metering add `--stt-hq`
(or tick **Full quality** under Source…). It joins `join_audio_stream_hq` → `audio_chunk_hq`:
interleaved int16 LE PCM, 48 kHz stereo, 100 ms per chunk. The STT server opens the input a
second time for it, only while someone is listening, so the 16 kHz feed SongListener uses is
unchanged. If the server's `audio.listen_stream` sets another rate or channel count, pass
`--rate` / `--channels` to match. The server only sends audio while transcription is running; until then the meter shows
"connected, no audio yet". To meter the STT feed and another input at the same time, run a
second copy on another port with its own state file:

```sh
uv run loudmeter --stt http://192.168.2.62:80 --port 8771 --state ~/.config/loudmeter/stt.json
```

## WebSocket audio (speech-to-text pipelines)

ffmpeg can't open WebSockets, so the meter bridges them itself. Two modes:

**Receive (`--ingest`)**: the meter listens on `ws://HOST:8770/ingest`. Have your app
send a copy of the audio chunks it sends to the STT service. This is usually the right
choice, because an STT provider's socket only carries audio *to* them. The sender can
describe its audio in the URL, which also switches the meter to this input:

```
ws://meter:8770/ingest?format=s16le&rate=16000&channels=1     # linear16, Deepgram/AssemblyAI/Google style
ws://meter:8770/ingest?format=mulaw&rate=8000&channels=1      # Twilio / telephony
ws://meter:8770/ingest?format=auto                            # WebM/Opus from MediaRecorder, WAV, Ogg, MP3
```

```js
// e.g. next to your existing STT socket
const meter = new WebSocket("ws://localhost:8770/ingest?format=s16le&rate=16000&channels=1");
function onAudioChunk(buf) { stt.send(buf); if (meter.readyState === 1) meter.send(buf); }
```

**Connect (`--ws URL`)**: the meter connects to a socket that *serves* audio, such as a
relay, a Twilio Media Streams fan-out or a TTS/realtime API output:

```sh
uv run loudmeter --ws wss://relay.example/media --format mulaw --rate 8000 --channels 1 \
    --header "Authorization: Bearer …" --init-message '{"event":"subscribe"}'
```

Both modes accept binary messages (raw audio bytes) and JSON text messages carrying
base64 audio. The field is found automatically (`audio`, `media.payload`, `payload`,
`data`, `chunk`, or `delta` on `*audio*` events) or set with `--json-path`. Control
messages (Twilio `start`/`stop`, transcripts, etc.) are ignored. Use `--ingest-token`
to require `?token=…` when the meter listens on a network address.

Notes: telephony and STT audio is band-limited (8/16 kHz), so the spectrum stops at
4/8 kHz. Senders that only transmit during speech (VAD) leave gaps that show as
"stalled"; integrated loudness simply covers the audio that was sent. Headers for
`--ws` are saved in the state file (`~/.config/loudmeter/state.json`).

Useful options:

| Option | |
|---|---|
| `--preset atsc-a85` | Target: `ebu-r128`, `ebu-r128-s1`, `atsc-a85`, `op-59`, `arib-trb32`, `gyt-282`, `netflix`, `podcast`, `streaming-14` |
| `--channels 6` | Force a layout (default: follow the stream; devices default to stereo) |
| `--log-dir ./logs` | Write `loudness-YYYY-MM-DD.csv`, one row per second |
| `--host 0.0.0.0` | Let other machines on the network open the meter (view-only for them) |
| `--allow-remote-control` | Also let other machines change source, preset and reset |
| `--silence-db -60 --silence-seconds 10` | Silence alarm threshold |

Integrated loudness keeps running across stream dropouts; press **Reset** to start
a new measurement.

## Tests

```sh
uv run pytest
```

The tests reproduce the EBU Tech 3341 loudness/gating cases, Tech 3342 LRA cases,
inter-sample true-peak cases and surround weighting. Readings also match ffmpeg's
`ebur128` filter to within 0.05 LU on noise, music-like and 5.1 AC-3 material.

## Dedicated hardware box (Raspberry Pi)

A Pi 4/5 with a USB interface (one with S/PDIF or AES input if you need digital
in) and the official 7″ display makes a stand-alone meter:

```sh
sudo apt install ffmpeg alsa-utils
curl -LsSf https://astral.sh/uv/install.sh | sh
uv run loudmeter --list-devices
```

`/etc/systemd/system/loudmeter.service`:

```ini
[Unit]
Description=Loudness meter
After=network-online.target sound.target

[Service]
User=pi
WorkingDirectory=/home/pi/loudmeter
ExecStart=/home/pi/.local/bin/uv run loudmeter --host 0.0.0.0 --log-dir /home/pi/loudness-logs
Restart=always

[Install]
WantedBy=multi-user.target
```

Then run Chromium in kiosk mode at boot: `chromium-browser --kiosk http://localhost:8770`.

## Layout

```
loudmeter/engine.py   BS.1770 K-weighting, gating, LRA, true peak, spectrum, correlation
loudmeter/source.py   ffmpeg input (streams/devices/WebSockets), reconnect + stall watchdog
loudmeter/wsaudio.py  WebSocket client and message decoding (binary, base64-in-JSON)
loudmeter/server.py   aiohttp server, WebSocket push (25 fps), alarms, CSV log
loudmeter/presets.py  delivery targets
loudmeter/static/     browser UI (no build step, no external dependencies)
```
