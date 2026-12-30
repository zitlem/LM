import base64
import json

from loudmeter.wsaudio import extract_audio

PCM = b"\x01\x02\x03\x04"
B64 = base64.b64encode(PCM).decode()


def test_binary_passthrough():
    assert extract_audio(PCM) == PCM


def test_twilio_media_message():
    msg = json.dumps({"event": "media", "streamSid": "MZ1", "media": {"track": "inbound", "payload": B64}})
    assert extract_audio(msg) == PCM


def test_twilio_control_messages_ignored():
    assert extract_audio(json.dumps({"event": "start", "start": {"mediaFormat": {"encoding": "audio/x-mulaw"}}})) is None


def test_openai_realtime_style():
    assert extract_audio(json.dumps({"type": "input_audio_buffer.append", "audio": B64})) == PCM
    assert extract_audio(json.dumps({"type": "response.output_audio.delta", "delta": B64})) == PCM
    # text deltas must not be mistaken for audio
    assert extract_audio(json.dumps({"type": "response.text.delta", "delta": "aGVsbG8="})) is None


def test_explicit_json_path():
    msg = json.dumps({"payload": {"chunk": B64}, "audio": "not used"})
    assert extract_audio(msg, "payload.chunk") == PCM


def test_non_json_text_ignored():
    assert extract_audio("hello") is None
