"""Loudness measurement per ITU-R BS.1770-4, EBU Tech 3341 and EBU Tech 3342.

All processing is block based: feed float32 frames of shape (n, channels) to
`Meter.process()` from the audio thread and read results with `Meter.snapshot()`
from anywhere else.
"""

from __future__ import annotations

import math
import threading
from collections import deque

import numpy as np
from scipy import signal

ABS_GATE = -70.0  # LUFS
REL_GATE_I = -10.0  # LU, integrated loudness (BS.1770-4)
REL_GATE_LRA = -20.0  # LU, loudness range (EBU Tech 3342)

HIST_MIN = ABS_GATE
HIST_MAX = 10.0
HIST_STEP = 0.01  # LU per histogram bin; bounds the gating error
HIST_BINS = int(round((HIST_MAX - HIST_MIN) / HIST_STEP))

# Third-octave band centres for the spectrum display (IEC 61260).
THIRD_OCTAVES = [
    25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800,
    1000, 1250, 1600, 2000, 2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500,
    16000, 20000,
]


def power_to_lufs(p: float) -> float:
    return -0.691 + 10.0 * math.log10(p) if p > 0 else float("-inf")


def lufs_to_power(l: float) -> float:
    return 10.0 ** ((l + 0.691) / 10.0)


def k_weighting_sos(fs: float) -> np.ndarray:
    """Two-stage K-weighting filter of BS.1770, recomputed for any sample rate."""
    f0, gain, q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * f0 / fs)
    vh = 10.0 ** (gain / 20.0)
    vb = vh ** 0.4996667741545416
    a0 = 1.0 + k / q + k * k
    shelf = [
        (vh + vb * k / q + k * k) / a0,
        2.0 * (k * k - vh) / a0,
        (vh - vb * k / q + k * k) / a0,
        1.0,
        2.0 * (k * k - 1.0) / a0,
        (1.0 - k / q + k * k) / a0,
    ]
    f0, q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * f0 / fs)
    a0 = 1.0 + k / q + k * k
    highpass = [1.0, -2.0, 1.0, 1.0, 2.0 * (k * k - 1.0) / a0, (1.0 - k / q + k * k) / a0]
    return np.array([shelf, highpass])


def channel_weights(channels: int) -> np.ndarray:
    """BS.1770 weights. 5.1 is L R C LFE Ls Rs (LFE excluded); 5.0 is L R C Ls Rs."""
    if channels == 6:
        return np.array([1.0, 1.0, 1.0, 0.0, 1.41, 1.41])
    if channels == 5:
        return np.array([1.0, 1.0, 1.0, 1.41, 1.41])
    return np.ones(channels)


class TruePeak:
    """Polyphase oversampling true-peak detector (BS.1770-4 Annex 2)."""

    def __init__(self, fs: float, channels: int, taps_per_phase: int = 48):
        self.factor = 4 if fs < 96000 else 2 if fs < 192000 else 1
        n = self.factor * taps_per_phase + 1  # odd length -> integer group delay
        if self.factor > 1:
            h = signal.firwin(n, 0.92 / self.factor, window=("kaiser", 8.0)) * self.factor
        else:
            h = np.array([1.0])
        self.phases = [h[p :: self.factor] for p in range(self.factor)]
        self.zi = [np.zeros((len(ph) - 1, channels)) for ph in self.phases]

    def process(self, x: np.ndarray) -> np.ndarray:
        """Return the per-channel absolute true peak of this block (linear)."""
        peak = np.abs(x).max(axis=0)
        for i, ph in enumerate(self.phases):
            if len(ph) < 2:
                continue
            y, self.zi[i] = signal.lfilter(ph, [1.0], x, axis=0, zi=self.zi[i])
            np.maximum(peak, np.abs(y).max(axis=0), out=peak)
        return peak


class GatedHistogram:
    """Histogram of block loudness for gated integration without unbounded memory."""

    def __init__(self):
        self.count = np.zeros(HIST_BINS, dtype=np.int64)
        self.energy = np.zeros(HIST_BINS)

    def add(self, power: float) -> None:
        lufs = power_to_lufs(power)
        if lufs < ABS_GATE:
            return
        b = min(int((lufs - HIST_MIN) / HIST_STEP), HIST_BINS - 1)
        self.count[b] += 1
        self.energy[b] += power

    def _relative_start(self, rel_gate: float) -> int | None:
        total = self.count.sum()
        if total == 0:
            return None
        threshold = power_to_lufs(self.energy.sum() / total) + rel_gate
        return max(0, int(math.ceil((threshold - HIST_MIN) / HIST_STEP)))

    def integrated(self) -> float | None:
        start = self._relative_start(REL_GATE_I)
        if start is None:
            return None
        n = self.count[start:].sum()
        return power_to_lufs(self.energy[start:].sum() / n) if n else None

    def loudness_range(self) -> float | None:
        start = self._relative_start(REL_GATE_LRA)
        if start is None:
            return None
        counts = self.count[start:]
        n = counts.sum()
        if n < 2:
            return None
        cum = np.cumsum(counts)
        lo = int(np.searchsorted(cum, 0.10 * n, side="left"))
        hi = int(np.searchsorted(cum, 0.95 * n, side="left"))
        return (hi - lo) * HIST_STEP


class Meter:
    def __init__(self, fs: int, channels: int):
        self.fs = fs
        self.channels = channels
        self.lock = threading.Lock()
        self.weights = channel_weights(channels)
        self.sos = k_weighting_sos(fs)
        self.true_peak = TruePeak(fs, channels)
        self.sub_len = int(round(fs * 0.1))  # 100 ms sub-blocks; 75 % overlap of 400 ms blocks
        self.vis_len = 4096
        self.spec_len = 8192 if fs <= 48000 else 16384
        self._spec_bands = self._band_edges()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.zi = np.zeros((self.sos.shape[0], 2, self.channels))
            self.acc_sum = 0.0
            self.acc_n = 0
            self.subblocks: deque[float] = deque(maxlen=30)
            self.hist_i = GatedHistogram()
            self.hist_lra = GatedHistogram()
            self.momentary: float | None = None
            self.short_term: float | None = None
            self.max_momentary = float("-inf")
            self.max_short_term = float("-inf")
            self.tp_max = np.zeros(self.channels)
            self.tp_window = np.zeros(self.channels)
            self.sp_window = np.zeros(self.channels)
            self.frames = 0
            self.corr_sums = np.zeros(3)  # LR, LL, RR, exponentially smoothed
            self.vis = np.zeros((self.vis_len, min(self.channels, 2)), dtype=np.float32)
            self.spec_buf = np.zeros(self.spec_len, dtype=np.float32)

    def reset_integration(self) -> None:
        """Restart integrated loudness, LRA and maxima but keep the filters running."""
        with self.lock:
            self.hist_i = GatedHistogram()
            self.hist_lra = GatedHistogram()
            self.max_momentary = float("-inf")
            self.max_short_term = float("-inf")
            self.tp_max = np.zeros(self.channels)
            self.frames = 0

    def dump_integration(self) -> dict:
        """Everything behind integrated loudness, LRA and maxima, as plain JSON types."""
        with self.lock:
            hist = lambda h: {int(i): [int(h.count[i]), float(h.energy[i])] for i in np.nonzero(h.count)[0]}
            return {"i": hist(self.hist_i), "lra": hist(self.hist_lra), "frames_s": self.frames / self.fs,
                    "max_m": _num(self.max_momentary), "max_s": _num(self.max_short_term),
                    "tp": self.tp_max.tolist()}

    def restore_integration(self, d: dict) -> None:
        with self.lock:
            for h, key in ((self.hist_i, "i"), (self.hist_lra, "lra")):
                for i, (count, energy) in d[key].items():
                    h.count[int(i)], h.energy[int(i)] = count, energy
            self.frames = int(d["frames_s"] * self.fs)
            self.max_momentary = float("-inf") if d["max_m"] is None else d["max_m"]
            self.max_short_term = float("-inf") if d["max_s"] is None else d["max_s"]
            if len(d["tp"]) == self.channels:
                self.tp_max = np.array(d["tp"], dtype=float)

    def reset_true_peak(self) -> None:
        """Clear the held true-peak maximum without restarting other measurements."""
        with self.lock:
            self.tp_max = np.zeros(self.channels)
            self.tp_window = np.zeros(self.channels)

    def _band_edges(self):
        freqs = np.fft.rfftfreq(self.spec_len, 1.0 / self.fs)
        bands = []
        for fc in THIRD_OCTAVES:
            lo, hi = fc / 2 ** (1 / 6), fc * 2 ** (1 / 6)
            if lo >= self.fs / 2:
                break
            idx = np.nonzero((freqs >= lo) & (freqs < hi))[0]
            if idx.size == 0:  # band narrower than an FFT bin: use the nearest bin
                idx = np.array([int(np.argmin(np.abs(freqs - fc)))])
            bands.append((fc, idx))
        return bands

    def process(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float64)
        if x.ndim == 1:
            x = x[:, None]
        with self.lock:
            self._process(x)

    def _process(self, x: np.ndarray) -> None:
        n = x.shape[0]
        self.frames += n
        y, self.zi = signal.sosfilt(self.sos, x, axis=0, zi=self.zi)
        power = (y * y) @ self.weights

        pos = 0
        while pos < n:
            take = min(self.sub_len - self.acc_n, n - pos)
            self.acc_sum += float(power[pos : pos + take].sum())
            self.acc_n += take
            pos += take
            if self.acc_n == self.sub_len:
                self._close_subblock(self.acc_sum / self.sub_len)
                self.acc_sum = 0.0
                self.acc_n = 0

        tp = self.true_peak.process(x)
        np.maximum(self.tp_window, tp, out=self.tp_window)
        np.maximum(self.tp_max, tp, out=self.tp_max)
        np.maximum(self.sp_window, np.abs(x).max(axis=0), out=self.sp_window)

        stereo = x[:, :2]
        if self.channels >= 2:
            l, r = stereo[:, 0], stereo[:, 1]
            decay = math.exp(-n / (0.3 * self.fs))  # ~300 ms integration
            self.corr_sums = self.corr_sums * decay + np.array([l @ r, l @ l, r @ r])
        self._push(self.vis, stereo.astype(np.float32))
        self._push(self.spec_buf, stereo.mean(axis=1).astype(np.float32))

    @staticmethod
    def _push(buf: np.ndarray, data: np.ndarray) -> None:
        k = min(len(data), len(buf))
        buf[:-k] = buf[k:]
        buf[-k:] = data[-k:]

    def _close_subblock(self, mean_power: float) -> None:
        self.subblocks.append(mean_power)
        blocks = list(self.subblocks)
        if len(blocks) >= 4:
            p = sum(blocks[-4:]) / 4
            self.momentary = power_to_lufs(p)
            self.max_momentary = max(self.max_momentary, self.momentary)
            self.hist_i.add(p)
        if len(blocks) == 30:
            p = sum(blocks) / 30
            self.short_term = power_to_lufs(p)
            self.max_short_term = max(self.max_short_term, self.short_term)
            self.hist_lra.add(p)

    def snapshot(self) -> dict:
        """Current readings. Per-window peaks are cleared on every call."""
        with self.lock:
            tp_window, self.tp_window = self.tp_window, np.zeros(self.channels)
            sp_window, self.sp_window = self.sp_window, np.zeros(self.channels)
            lr, ll, rr = self.corr_sums
            corr = lr / math.sqrt(ll * rr) if ll * rr > 1e-12 else 0.0
            vis = self.vis[:: max(1, self.vis_len // 512)].copy()
            spec = self.spec_buf.copy()
            out = {
                "fs": self.fs,
                "channels": self.channels,
                "duration": self.frames / self.fs,
                "momentary": _num(self.momentary),
                "short_term": _num(self.short_term),
                "integrated": _num(self.hist_i.integrated()),
                "lra": _num(self.hist_lra.loudness_range()),
                "max_momentary": _num(self.max_momentary),
                "max_short_term": _num(self.max_short_term),
                "true_peak_max": _db(self.tp_max.max()),
                "true_peak_max_ch": [_db(v) for v in self.tp_max],
                "true_peak": [_db(v) for v in tp_window],
                "sample_peak": [_db(v) for v in sp_window],
                "correlation": round(float(corr), 3) if self.channels >= 2 else None,
            }
        out["spectrum"] = self._spectrum(spec)
        out["vectorscope"] = np.round(vis, 4).tolist()
        return out

    def _spectrum(self, buf: np.ndarray) -> list:
        win = np.hanning(len(buf))
        mag = np.abs(np.fft.rfft(buf * win)) ** 2
        scale = 4.0 / (len(buf) * (win * win).sum())  # band power; full-scale sine -> 0 dBFS
        res = []
        for fc, idx in self._spec_bands:
            p = mag[idx].sum() * scale
            res.append([fc, round(10 * math.log10(p), 1) if p > 1e-14 else -140.0])
        return res


def _num(v):
    return None if v is None or not math.isfinite(v) else round(v, 2)


def _db(v):
    return round(20 * math.log10(v), 2) if v > 1e-7 else None
