# The bridge between Soloist's events and the core. Made-up names only.
import asyncio

import pytest

from gexis_soloist import main
from gexis_soloist.main import Bridge, metadata_of

STATE = {
    "type": "playback_state", "status": "playing",
    "item": {"uri": "spotify:track:x", "entity_type": "track", "decorations": {
        "identity": {"name": "A Song"},
        "visual_identity": {"cover": [{"url": "https://i/s", "size": "small"}, {"url": "https://i/l", "size": "large"}]},
        "parent": {"entity": {"uri": "spotify:album:y", "decorations": {"identity": {"name": "An Album"}}}},
        "creators": [{"entity": {"decorations": {"identity": {"name": "One"}}}},
                     {"entity": {"decorations": {"identity": {"name": "Two"}}}}],
        "playback": {"duration_ms": 200400}}},
    "position": {"position_ms": 10400, "speed": 1},
    "options": {"shuffle": False, "repeat": "context"},
    "volume": 40, "is_active": True,
}


def test_metadata_from_a_playback_state():
    m = metadata_of(STATE)
    assert m == {"track_id": "spotify:track:x", "title": "A Song", "artist": "One, Two", "album": "An Album",
                 "artwork": "https://i/l", "artwork_small": "https://i/s", "duration": 200, "position": 10,
                 "transport": "playing", "source_type": "stream", "shuffle": False, "repeat": "all"}
    assert metadata_of({"type": "playback_state"})["transport"] == "stopped"


class FakeCore:
    def __init__(self):
        self.sent = []

    async def event(self, t, **fields):
        self.sent.append((t, fields))


class HoldingCore(FakeCore):
    """A core whose `welcome` says it holds the level it hands (Gexis ADR-0194)."""
    start_held = True


class FakeSoloist:
    def __init__(self, is_active=True):
        self.calls = []
        self.asked = 0
        self.is_active = is_active

    async def ctl(self, *args):
        self.calls.append(args)
        return True

    async def now(self):
        self.asked += 1
        return {"type": "playback_state", "status": "playing", "is_active": self.is_active}


async def test_playing_acquires_once_and_moving_away_releases():
    bridge = Bridge()
    bridge.core = FakeCore()
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    await bridge.on_event({"type": "playback_state", **STATE})
    await bridge.on_event({"type": "playback_changed", "status": "paused"})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    kinds = [t for t, _ in bridge.core.sent]
    assert kinds.count("acquire") == 1, "paused is not released, so playing again is not a new acquisition"
    await bridge.on_event({"type": "device_changed", "is_active": False})
    assert bridge.core.sent[-1] == ("release", {})


async def test_the_apps_leftover_level_is_held_back_until_the_core_hands_one():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    await bridge.on_event({"type": "volume_changed", "volume": 90})
    assert ("volume", {"value": 90, "steps": 100}) not in bridge.core.sent
    await bridge.command("set_volume", {"value": 31, "steps": 100})
    assert bridge.soloist.calls[-1] == ("volume", "31")
    await bridge.on_event({"type": "volume_changed", "volume": 31})
    assert bridge.core.sent[-1] == ("volume", {"value": 31, "steps": 100})
    main_time = main.time.monotonic
    try:
        main.time.monotonic = lambda: main_time() + main.HANDED_HOLD_S + 1
        await bridge.on_event({"type": "volume_changed", "volume": 45})
    finally:
        main.time.monotonic = main_time
    assert bridge.core.sent[-1] == ("volume", {"value": 45, "steps": 100}), "after the window, the app's slider counts"


async def test_spotifys_stored_level_after_the_handed_one_is_set_back_not_reported():
    """sofapi, 2026-12-01: handed 29, then Spotify's servers set the device to
    the 100 they had stored, and the core put the DAC at full."""
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    await bridge.command("set_volume", {"value": 29, "steps": 100})
    await bridge.on_event({"type": "volume_changed", "volume": 100})
    assert ("volume", {"value": 100, "steps": 100}) not in bridge.core.sent
    assert bridge.soloist.calls[-1] == ("volume", "29")


def test_the_hold_ends_before_a_person_can_reach_the_slider():
    """sofapi, 2026-12-02: Spotify's level 0.08-0.2 s after the hand-over,
    the phone's slider from 1.4 s; 5 s set back a raise made at once."""
    assert 0.2 < main.HANDED_HOLD_S < 1.4


async def test_the_cores_commands_become_soloists():
    bridge = Bridge()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.command("transport", {"command": "previous"})
    await bridge.command("transport", {"command": "seek", "argument": 12.5})
    await bridge.command("transport", {"command": "repeat", "argument": "one"})
    await bridge.command("transport", {"command": "shuffle", "argument": True})
    await bridge.command("activate", {})
    await bridge.command("release", {})
    assert bridge.soloist.calls == [("prev",), ("seek", "12500"), ("repeat", "track"), ("shuffle", "on"),
                                    ("activate",), ("play",), ("deactivate",)]
    with pytest.raises(ValueError):
        await bridge.command("transport", {"command": "eject"})


async def test_the_announcement_is_the_zeroconf_port_and_withdrawn_when_gone():
    bridge = Bridge()
    bridge.core = FakeCore()
    await bridge.announce(52749, "/zc")
    assert bridge.core.sent[-1] == ("announce", {"services": [
        {"type": "_spotify-connect._tcp", "port": 52749, "txt": {"VERSION": "1.0", "CPath": "/zc"}}]})
    await bridge.announce(None)
    assert bridge.core.sent[-1] == ("announce", {"services": []})


async def test_a_reconnect_says_everything_again():
    bridge = Bridge()
    await bridge.set_available(True)
    await bridge.set_key_row("done", main.KEY_ACCEPTED)
    await bridge.announce(1234)
    bridge.core = FakeCore()
    await bridge.say_all()
    kinds = [t for t, _ in bridge.core.sent]
    assert kinds == ["available", "row", "announce"]



ELSEWHERE = {**STATE, "is_active": False}


async def test_the_account_playing_on_another_player_is_not_taken_for_this_ones():
    """sofapi and guestpi, 2026-12-02: the account played on guestpi; Soloist
    on sofapi said `playing`, not active, and sofapi took its device in
    silence and showed guestpi's music."""
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=False)
    await bridge.on_event({"type": "auth_state", "logged_in": True, "is_active": False})
    await bridge.on_event({"type": "playback_state", **ELSEWHERE})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    await bridge.on_event({"type": "volume_changed", "volume": 70})
    kinds = [t for t, _ in bridge.core.sent]
    assert "acquire" not in kinds
    assert not any(t == "metadata" and f["metadata"].get("title") for t, f in bridge.core.sent)
    assert "volume" not in kinds
    assert bridge.soloist.asked == 1, "a playing before the device is said active is checked once"
    await bridge.command("release", {})
    assert ("pause",) not in bridge.soloist.calls, "pausing here would pause the other player"
    assert ("deactivate",) not in bridge.soloist.calls


async def test_playback_moved_here_is_taken_with_what_plays():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=False)
    await bridge.on_event({"type": "playback_state", **ELSEWHERE})
    await bridge.on_event({"type": "device_changed", "is_active": True})
    kinds = [t for t, _ in bridge.core.sent]
    assert kinds.count("acquire") == 1
    metas = [f["metadata"] for t, f in bridge.core.sent if t == "metadata"]
    assert metas and metas[-1]["title"] == "A Song" and metas[-1]["transport"] == "playing"


async def test_a_playing_said_before_the_device_is_active_is_checked_with_soloist():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=True)
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert [t for t, _ in bridge.core.sent].count("acquire") == 1


async def test_moving_away_releases_and_clears_what_plays():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "playback_state", **STATE})
    await bridge.on_event({"type": "device_changed", "is_active": False})
    assert bridge.core.sent[-1] == ("release", {})
    metas = [f["metadata"] for t, f in bridge.core.sent if t == "metadata"]
    assert metas[-1]["transport"] == "stopped" and not metas[-1].get("title")
    assert bridge.idle_for() >= 0 and bridge.status != "playing"


async def test_on_an_older_core_acquire_carries_nothing_more():
    bridge = Bridge()
    bridge.core = FakeCore()
    await bridge.on_event({"type": "volume_changed", "volume": 69})
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert ("acquire", {}) in bridge.core.sent


async def test_on_a_holding_core_acquire_carries_no_level_of_the_app():
    """ADR-0194: the level playing leads; the app's level heard just before is
    only logged."""
    bridge = Bridge()
    bridge.core = HoldingCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "volume_changed", "volume": 69})
    assert not [t for t, _ in bridge.core.sent if t == "volume"], "not ours yet: not reported"
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert ("acquire", {}) in bridge.core.sent
    assert "app_level" not in main.CAPABILITIES


async def test_on_a_holding_core_nothing_is_held_here():
    """ADR-0194: the core holds the level it hands, so Spotify's level after the
    takeover goes to it at once, and nothing is set back here."""
    bridge = Bridge()
    bridge.core = HoldingCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    await bridge.on_event({"type": "volume_changed", "volume": 69})
    assert bridge.core.sent[-1] == ("volume", {"value": 69, "steps": 100})
    await bridge.command("set_volume", {"value": 60, "steps": 100})
    assert bridge.soloist.calls[-1] == ("volume", "60")
    await bridge.on_event({"type": "volume_changed", "volume": 69})
    assert bridge.core.sent[-1] == ("volume", {"value": 69, "steps": 100}), "the core decides, not us"
    assert bridge.soloist.calls[-1] == ("volume", "60"), "nothing set back here"


async def test_a_core_that_only_says_app_level_gets_the_old_holds():
    """ADR-0193's preview core said `app_level` without `start_held`: this
    plugin no longer declares `app_level`, so to it that core is an older one."""
    class AppLevelOnly(FakeCore):
        app_level = True
    bridge = Bridge()
    bridge.core = AppLevelOnly()
    assert not bridge.core_holds()


async def test_a_release_lets_go_of_the_app_as_the_players_own_spotify_does():
    """George, 2026-12-06 (ADR-0190 D8): Lyrion took the player and the
    Spotify app still showed it; the player's own Spotify lets go."""
    assert main.hello()["release_action"] == "disconnect"
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing", "is_active": True})
    await bridge.command("release", {})
    assert bridge.soloist.calls[-1] == ("deactivate",)
    await bridge.on_event({"type": "device_changed", "is_active": False})
    assert [t for t, _ in bridge.core.sent].count("release") == 0, "the core's own release is not sent back"


def _acquires(bridge):
    return [t for t, _ in bridge.core.sent].count("acquire")


async def test_after_a_release_a_takeover_waiting_for_the_output_asks_for_it():
    """sofapi, 2026-12-06 (ADR-0190 B19), the events as traced: after the
    release's deactivate, sofapi chosen again while Lyrion played - Soloist
    said buffering, never playing, its sound waiting for the output."""
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert _acquires(bridge) == 1
    await bridge.command("release", {})
    await bridge.on_event({"type": "device_changed", "is_active": False})
    await bridge.on_event({"type": "playback_changed", "status": "paused"})
    await bridge.on_event({"type": "playback_state", "status": "paused", "is_active": False})
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "buffering"})
    await bridge.on_event({"type": "playback_state", "status": "buffering", "is_active": True})
    assert _acquires(bridge) == 1, "buffering alone is not a takeover"
    await bridge.output_wanted()
    assert _acquires(bridge) == 2
    await bridge.output_wanted()
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert _acquires(bridge) == 2, "asked once"


async def test_buffering_with_no_sound_takes_nothing():
    """15:59:28 the same day: buffering as the account's device, no sound."""
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "playback_state", "status": "paused", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "buffering"})
    await bridge.on_event({"type": "playback_state", "status": "buffering", "is_active": True})
    assert _acquires(bridge) == 0


async def test_a_sink_that_could_not_start_before_the_device_is_active_counts_a_while():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=False)
    await bridge.output_wanted()
    assert bridge.soloist.asked == 1 and _acquires(bridge) == 0
    await bridge.on_event({"type": "playback_changed", "status": "buffering", "is_active": False})
    await bridge.on_event({"type": "device_changed", "is_active": True})
    assert _acquires(bridge) == 1


async def test_an_old_failed_start_takes_nothing():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=False)
    await bridge.output_wanted()
    bridge.no_start_at -= main.NO_START_FRESH_S + 0.5
    await bridge.on_event({"type": "playback_changed", "status": "paused", "is_active": False})
    await bridge.on_event({"type": "device_changed", "is_active": True})
    assert _acquires(bridge) == 0


async def test_the_sink_not_starting_elsewhere_or_while_held_asks_nothing():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist(is_active=False)
    await bridge.output_wanted()
    assert _acquires(bridge) == 0, "not this device's: nothing taken"
    bridge.soloist.is_active = True
    await bridge.on_event({"type": "device_changed", "is_active": True})
    await bridge.on_event({"type": "playback_changed", "status": "playing"})
    assert _acquires(bridge) == 1
    asked = bridge.soloist.asked
    await bridge.output_wanted()
    assert _acquires(bridge) == 1 and bridge.soloist.asked == asked


async def test_the_hooks_word_reaches_the_bridge():
    bridge = Bridge()
    bridge.core = FakeCore()
    bridge.soloist = FakeSoloist()
    await bridge.on_event({"type": "device_changed", "is_active": True})
    bridge.sink_could_not_start()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert _acquires(bridge) == 1
