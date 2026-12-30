"""Compliance cases from EBU Tech 3341 (loudness, true peak) and Tech 3342 (LRA)."""

import numpy as np
import pytest

from loudmeter.engine import Meter

FS = 48000


def tone(seconds, dbfs, freq=1000.0, fs=FS, channels=2, phase=0.0, fade=0.0):
    t = np.arange(int(round(seconds * fs))) / fs
    x = 10 ** (dbfs / 20) * np.sin(2 * np.pi * freq * t + phase)
    if fade:  # raised-cosine fade-in so the onset itself does not ring above the steady peak
        n = int(fade * fs)
        x[:n] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(n) / n)
    return np.repeat(x[:, None], channels, axis=1)


def run(x, fs=FS, channels=2, chunk=1024):
    m = Meter(fs, channels)
    for i in range(0, len(x), chunk):
        m.process(x[i : i + chunk])
    return m.snapshot()


@pytest.mark.parametrize("fs", [44100, 48000, 96000])
def test_case1_steady_tone(fs):
    # 3341 case 1: stereo 1 kHz at -23 dBFS -> M = S = I = -23.0 LUFS
    s = run(tone(20, -23, fs=fs), fs=fs)
    for key in ("momentary", "short_term", "integrated"):
        assert s[key] == pytest.approx(-23.0, abs=0.1), key


def test_case2_steady_tone_minus33():
    s = run(tone(20, -33))
    assert s["integrated"] == pytest.approx(-33.0, abs=0.1)


def test_case3_relative_gate():
    # 3341 case 3: -36 / -23 / -36 dBFS for 10 / 60 / 10 s -> I = -23.0
    x = np.concatenate([tone(10, -36), tone(60, -23), tone(10, -36)])
    assert run(x)["integrated"] == pytest.approx(-23.0, abs=0.1)


def test_case4_absolute_gate():
    # 3341 case 4: -72 / -36 / -23 / -36 / -72 dBFS for 10 / 10 / 60 / 10 / 10 s -> I = -23.0
    x = np.concatenate([tone(10, -72), tone(10, -36), tone(60, -23), tone(10, -36), tone(10, -72)])
    assert run(x)["integrated"] == pytest.approx(-23.0, abs=0.1)


def test_case5_loud_middle():
    # 3341 case 5: -26 / -20 / -26 dBFS for 20 / 20.1 / 20 s -> I = -23.0
    x = np.concatenate([tone(20, -26), tone(20.1, -20), tone(20, -26)])
    assert run(x)["integrated"] == pytest.approx(-23.0, abs=0.1)


def test_surround_weights():
    # 5.0 (L R C Ls Rs), all channels equal: 3 x 1.0 + 2 x 1.41 weighting -> +4.65 dB over one channel
    x = tone(20, -23.0 - 4.65, channels=5)
    assert run(x, channels=5)["integrated"] == pytest.approx(-23.0, abs=0.1)
    # Surrounds only: 2 x 1.41 -> +1.49 dB
    x[:, :3] = 0
    assert run(x * 10 ** ((4.65 - 1.49) / 20), channels=5)["integrated"] == pytest.approx(-23.0, abs=0.1)


def test_lfe_ignored():
    x = np.zeros((FS * 10, 6))
    x[:, 3] = tone(10, -6, freq=60, channels=1)[:, 0]
    assert run(x, channels=6)["integrated"] is None


@pytest.mark.parametrize(
    "parts, expected",
    [
        ([(20, -20), (20, -30)], 10.0),  # 3342 case 1
        ([(20, -20), (20, -15)], 5.0),  # 3342 case 2
        ([(20, -40), (20, -20)], 20.0),  # 3342 case 3
        ([(20, -50), (20, -35), (20, -20), (20, -35), (20, -50)], 15.0),  # 3342 case 4
    ],
)
def test_loudness_range(parts, expected):
    x = np.concatenate([tone(sec, lv) for sec, lv in parts])
    assert run(x)["lra"] == pytest.approx(expected, abs=1.0)


@pytest.mark.parametrize("phase_deg", [0, 22.5, 45, 67.5])
def test_true_peak_inter_sample(phase_deg):
    # A sine at fs/4 whose samples miss the crest; sample peak under-reads, true peak must not.
    x = tone(2, -6.0, freq=FS / 4, phase=np.deg2rad(phase_deg), fade=0.05)
    s = run(x)
    assert s["true_peak_max"] == pytest.approx(-6.0, abs=0.2)


def test_true_peak_above_full_scale():
    # Samples never exceed 0.99, but the crests between them reach ~+2.9 dBTP.
    x = tone(2, 0.0, freq=FS / 4, phase=np.pi / 4, fade=0.05) / np.sin(np.pi / 4) * 0.99
    s = run(x)
    assert s["true_peak_max"] == pytest.approx(20 * np.log10(0.99 / np.sin(np.pi / 4)), abs=0.3)


def test_correlation():
    x = tone(2, -20)
    assert run(x)["correlation"] == pytest.approx(1.0, abs=0.01)
    x[:, 1] *= -1
    assert run(x)["correlation"] == pytest.approx(-1.0, abs=0.01)


def test_spectrum_peak_band():
    s = run(tone(2, -10, freq=1000))
    band = max(s["spectrum"], key=lambda b: b[1])
    assert band[0] == 1000
    assert band[1] == pytest.approx(-10.0, abs=1.0)
