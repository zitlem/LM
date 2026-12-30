from loudmeter import source
from loudmeter.source import SourceConfig, build_command, resolve_device

DEVICES = [
    {"id": "MacBook Pro Microphone", "name": "MacBook Pro Microphone [0]"},
    {"id": "Blackmagic Web Presenter 4K", "name": "Blackmagic Web Presenter 4K [1]"},
]


def test_resolve_device_by_partial_name(monkeypatch):
    monkeypatch.setattr(source, "list_devices", lambda: DEVICES)
    assert resolve_device("blackmagic") == "Blackmagic Web Presenter 4K"
    assert resolve_device("MacBook Pro Microphone") == "MacBook Pro Microphone"


def test_resolve_device_not_connected(monkeypatch):
    monkeypatch.setattr(source, "list_devices", lambda: DEVICES[:1])
    assert resolve_device("Blackmagic") is None


def test_explicit_linux_ids_pass_through(monkeypatch):
    monkeypatch.setattr(source, "list_devices", lambda: [])
    assert resolve_device("alsa:hw:1,0") == "alsa:hw:1,0"


def test_push_listener_command():
    cmd = build_command(SourceConfig(kind="push", target="atem"))
    assert cmd[cmd.index("-i") + 1] == "rtmp://0.0.0.0:1935/live/atem"
    assert "-listen" in cmd


def test_stt_stream_info_switches_format():
    import subprocess
    src = source.Source(SourceConfig(kind="socketio", target="http://stt", format="s16le",
                                     sample_rate=16000, channels=1), lambda *a: None, lambda *a: None)
    proc = subprocess.Popen(["sleep", "5"])
    src._set_stream_info({"sample_rate": 16000, "channels": 1, "bit_depth": 16}, proc)
    assert proc.poll() is None  # same format: keep running
    src._set_stream_info({"sample_rate": 48000, "channels": 1, "bit_depth": 24}, proc)
    proc.wait(timeout=2)  # new format: decoder restarted
    assert src._announced == (48000, 1, "s24le")
