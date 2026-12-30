"""Delivery targets. Values follow the published specifications, not TC's preset files."""

PRESETS = [
    {"id": "ebu-r128", "name": "EBU R128 (broadcast)", "target": -23.0, "tolerance": 1.0, "max_tp": -1.0},
    {"id": "ebu-r128-s1", "name": "EBU R128 s1 (short-form / ads)", "target": -23.0, "tolerance": 1.0,
     "max_tp": -1.0, "max_short_term": -18.0},
    {"id": "atsc-a85", "name": "ATSC A/85 (US)", "target": -24.0, "tolerance": 2.0, "max_tp": -2.0},
    {"id": "op-59", "name": "OP-59 (Australia)", "target": -24.0, "tolerance": 1.0, "max_tp": -2.0},
    {"id": "arib-trb32", "name": "ARIB TR-B32 (Japan)", "target": -24.0, "tolerance": 1.0, "max_tp": -1.0},
    {"id": "gyt-282", "name": "GY/T 282 (China)", "target": -24.0, "tolerance": 2.0, "max_tp": -2.0},
    {"id": "netflix", "name": "Film / streaming drama (-27)", "target": -27.0, "tolerance": 2.0, "max_tp": -2.0},
    {"id": "podcast", "name": "Podcast / Apple (-16)", "target": -16.0, "tolerance": 1.0, "max_tp": -1.0},
    {"id": "streaming-14", "name": "Music streaming / YouTube (-14)", "target": -14.0, "tolerance": 1.0,
     "max_tp": -1.0},
]

DEFAULT_PRESET = "ebu-r128"


def get(preset_id: str) -> dict:
    return next((p for p in PRESETS if p["id"] == preset_id), PRESETS[0])
