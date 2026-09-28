"""Тесты announcements.py: порядок вызовов, подгонка громкости и восстановление."""

from __future__ import annotations

from unittest import mock

from radio.announcements import announce

SINK = "bluez_output.AA_BB_CC_DD_EE_FF.1"


def _mpd(calls: list, state: str = "play", volume: int | None = 50):
    mpd = mock.MagicMock()
    mpd.state.side_effect = lambda: (calls.append("state"), state)[1]
    mpd.pause.side_effect = lambda value: calls.append(("pause", value))
    mpd.get_volume.side_effect = lambda: (calls.append("get_volume"), volume)[1]
    return mpd


def _run(calls: list, sink_pct: int = 70):
    def run(args, **_kw):
        calls.append(tuple(args))
        if args[:2] == ["pactl", "get-default-sink"]:
            return mock.Mock(stdout=SINK + "\n")
        if args[:2] == ["pactl", "get-sink-volume"]:
            return mock.Mock(stdout=f"Volume: front-left: 45875 / {sink_pct}% / -9.29 dB\n")
        return mock.Mock(stdout="")

    return run


def test_announce_matches_volume_restores_and_resumes(cfg):
    calls: list = []
    mpd = _mpd(calls, state="play", volume=50)
    with mock.patch("radio.announcements.subprocess.run") as run:
        run.side_effect = _run(calls, sink_pct=70)
        announce("/tmp/voice.mp3", cfg, mpd)

    assert calls == [
        "state",
        ("pause", True),
        "get_volume",
        ("pactl", "get-default-sink"),
        ("pactl", "get-sink-volume", SINK),
        ("pactl", "set-sink-volume", SINK, "35%"),  # round(50 * 70 / 100)
        (cfg.announcements.player, "/tmp/voice.mp3"),
        ("pactl", "set-sink-volume", SINK, "70%"),  # восстановление
        ("pause", False),
    ]


def test_announce_does_not_resume_if_not_playing(cfg):
    calls: list = []
    mpd = _mpd(calls, state="stop", volume=80)
    with mock.patch("radio.announcements.subprocess.run") as run:
        run.side_effect = _run(calls)
        announce("/tmp/voice.mp3", cfg, mpd)

    assert ("pause", False) not in calls
    # громкость всё равно подгонялась и вернулась
    assert ("pactl", "set-sink-volume", SINK, "56%") in calls  # round(80 * 70 / 100)
    assert ("pactl", "set-sink-volume", SINK, "70%") in calls


def test_announce_swallows_player_error_but_restores_and_resumes(cfg):
    calls: list = []
    mpd = _mpd(calls, state="play", volume=50)
    with mock.patch("radio.announcements.subprocess.run") as run:
        real = _run(calls)

        def flaky(args, **kw):
            if args and args[0] == cfg.announcements.player:
                raise RuntimeError("pw-play not found")
            return real(args, **kw)

        run.side_effect = flaky
        announce("/tmp/voice.mp3", cfg, mpd)  # не должно бросить

    assert ("pactl", "set-sink-volume", SINK, "70%") in calls  # восстановили
    assert ("pause", False) in calls


def test_announce_skips_volume_match_when_disabled(cfg):
    cfg.announcements.match_mpd_volume = False
    calls: list = []
    mpd = _mpd(calls, state="play", volume=50)
    with mock.patch("radio.announcements.subprocess.run") as run:
        run.side_effect = _run(calls)
        announce("/tmp/voice.mp3", cfg, mpd)

    assert calls == [
        "state",
        ("pause", True),
        (cfg.announcements.player, "/tmp/voice.mp3"),
        ("pause", False),
    ]


def test_announce_plays_normally_when_mpd_volume_unknown(cfg):
    calls: list = []
    mpd = _mpd(calls, state="play", volume=None)
    with mock.patch("radio.announcements.subprocess.run") as run:
        run.side_effect = _run(calls)
        announce("/tmp/voice.mp3", cfg, mpd)

    assert ("pactl", "get-default-sink") not in calls
    assert (cfg.announcements.player, "/tmp/voice.mp3") in calls
    assert ("pause", False) in calls


# --- тематические объявления по кнопке (погода/праздники) ----------------

class FakeLock:
    """Подмена ``_LOCK``: свободен/занят без потоков."""

    def __init__(self, free: bool = True) -> None:
        self.free = free

    def acquire(self, blocking: bool = True) -> bool:
        if self.free:
            self.free = False
            return True
        return False

    def release(self) -> None:
        self.free = True


def test_announce_kind_weather(monkeypatch):
    from radio import announcements as ann

    played: list[str] = []
    monkeypatch.setattr(ann.weather, "get_weather_text", lambda cfg: "Сейчас ясно.")
    monkeypatch.setattr(ann.tts, "synthesize", lambda text, cfg: "/tmp/w.mp3")
    monkeypatch.setattr(ann, "announce", lambda path, cfg, mpd: played.append(path))

    assert ann.announce_kind("weather", object(), object()) is True
    assert played == ["/tmp/w.mp3"]


def test_announce_kind_holidays(monkeypatch):
    from radio import announcements as ann

    played: list[str] = []
    monkeypatch.setattr(ann.holidays, "get_holiday_text", lambda cfg: "Сегодня праздник.")
    monkeypatch.setattr(ann.tts, "synthesize", lambda text, cfg: "/tmp/h.mp3")
    monkeypatch.setattr(ann, "announce", lambda path, cfg, mpd: played.append(path))

    assert ann.announce_kind("holidays", object(), object()) is True
    assert played == ["/tmp/h.mp3"]


def test_announce_kind_unknown():
    from radio import announcements as ann

    assert ann.announce_kind("news", object(), object()) is False


def test_announce_kind_synth_failure(monkeypatch):
    from radio import announcements as ann

    monkeypatch.setattr(ann.weather, "get_weather_text", lambda cfg: "текст")
    monkeypatch.setattr(ann.tts, "synthesize", lambda text, cfg: None)

    assert ann.announce_kind("weather", object(), object()) is False


def test_announce_kind_nonblocking_when_busy(monkeypatch):
    from radio import announcements as ann

    monkeypatch.setattr(ann, "_LOCK", FakeLock(free=False))

    assert ann.announce_kind("weather", object(), object(), blocking=False) is False


def test_is_busy(monkeypatch):
    from radio import announcements as ann

    monkeypatch.setattr(ann, "_LOCK", FakeLock(free=False))
    assert ann.is_busy() is True

    monkeypatch.setattr(ann, "_LOCK", FakeLock(free=True))
    assert ann.is_busy() is False
