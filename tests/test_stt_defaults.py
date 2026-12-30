"""Which STT audio room is joined, and the PCM format assumed for it."""

from loudmeter.server import STT_HQ_AUDIO, STT_HQ_JOIN, stt_defaults
from loudmeter.source import SourceConfig


def stt(**kw):
    return SourceConfig(kind="socketio", target="http://stt:80", **kw)


def test_standard_feed_is_16k_mono():
    cfg = stt_defaults(stt())
    assert (cfg.join_event, cfg.audio_event) == ("join_audio_stream", "audio_chunk")
    assert (cfg.format, cfg.sample_rate, cfg.channels) == ("s16le", 16000, 1)


def test_hq_feed_is_48k_stereo():
    cfg = stt_defaults(stt(), hq=True)
    assert (cfg.join_event, cfg.audio_event) == (STT_HQ_JOIN, STT_HQ_AUDIO)
    assert (cfg.format, cfg.sample_rate, cfg.channels) == ("s16le", 48000, 2)


def test_hq_from_a_saved_source_keeps_its_room():
    saved = stt_defaults(stt(), hq=True).to_dict()
    saved.update(format="auto", sample_rate=0, channels=0)
    cfg = stt_defaults(SourceConfig.from_dict(saved))
    assert (cfg.sample_rate, cfg.channels) == (48000, 2)


def test_explicit_rate_and_channels_win():
    cfg = stt_defaults(stt(sample_rate=44100, channels=1), hq=True)
    assert (cfg.sample_rate, cfg.channels) == (44100, 1)
