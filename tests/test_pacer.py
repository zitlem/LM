import threading
import time

from loudmeter.source import _Pacer


def collect():
    out, times = [], []

    def sink(data):
        out.append(data)
        times.append(time.monotonic())
    return out, times, sink


def test_burst_is_released_at_playback_speed():
    out, times, sink = collect()
    rate = 16000 * 2  # s16le 16 kHz mono, scaled down 4x so the test runs in ~0.25 s
    pacer = _Pacer(rate * 4, 2, sink, threading.Event())
    data = bytes(range(256)) * (rate // 256)
    start = time.monotonic()
    pacer.put(data)
    while sum(map(len, out)) < len(data) and time.monotonic() - start < 2:
        time.sleep(0.01)
    pacer.close()
    assert b"".join(out) == data
    assert all(len(c) % 2 == 0 for c in out)
    assert len(out) >= 10  # many small slices, not one burst
    assert 0.15 < times[-1] - start < 0.4


def test_backlog_is_trimmed():
    out, _, sink = collect()
    stop = threading.Event()
    pacer = _Pacer(1000, 2, sink, stop)
    pacer.put(bytes(10000))  # 10 s at once
    assert len(pacer._buf) <= 3000
    stop.set()
    pacer.close()


def test_stops_when_sink_breaks():
    def sink(_):
        raise BrokenPipeError
    pacer = _Pacer(1000, 2, sink, threading.Event())
    pacer.put(bytes(100))
    pacer._thread.join(timeout=1)
    assert not pacer._thread.is_alive()
