# SPDX-License-Identifier: GPL-3.0-or-later
"""**The plugin**: Spotify Soloist on one side, the Gexis contract on the other
(Gexis ADR-0190).

It owns one judgement - *when has Soloist taken the audio device, and when
has it given it up* - and everything else is translation. A phone choosing
this player and playing turns Soloist's status `playing`: that is the
acquisition (ADR-0027 in gexis-player: a deliberate act). Its opposite is
the phone moving playback elsewhere (`device_changed`, not active). Paused
is not released - a paused renderer still means to play - though Soloist's
PipeWire lets the device go a second after the music stops.

**Only while this device is the account's active one.** Soloist reports the
account's playback wherever it plays: with the account playing on another
player its status reads `playing` and `is_active` false (sofapi and guestpi,
2026-12-02). Taken as its own, that made this player show another's music
and take its device in silence. So status, metadata and volume count only
while Soloist says it is active, and nothing is paused from here otherwise.

**Or when its sound is waiting for the output.** Soloist says `playing`
only once its sound runs; with another source holding the output a fresh
load stays `buffering` (sofapi, 2026-12-06, ADR-0190 B19). So the sink's
failed start, said by the plugin's WirePlumber hook, asks for the device
too - while Soloist says this device is its own, or does within
`NO_START_FRESH_S`. `buffering` alone does not: Soloist once said it for
two hours with no sound.

Soloist, PipeWire and WirePlumber run as this process's children; when
Soloist ends for good the plugin ends with it, and the unit starts all of
them again.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
import urllib.request

from gexis_soloist import software
from gexis_soloist.contract import Core, Refused, RECONNECT_S
from gexis_soloist.soloist import (Events, Paths, Soloist, accounts_needing_prefs, crash_reports,
                                   fingerprint, prepare_prefs, read_state, store_key, write_state)
from gexis_soloist.sound import Sound

logger = logging.getLogger("gexis_soloist")

ID = "soloist"
NAME = "Spotify Soloist"
NAME_FALLBACK = "Gexis"

CAPABILITIES = {
    "audio_connection": "output",
    "acquisition_events": ["playing from the Spotify app"],
    "supports_artwork": True,
    # Soloist's events carry neither the rate nor the bit depth.
    "supports_sample_rate": False,
    # ADR-0190 C3: the app's slider is the player's level. Soloist's own
    # stream is held at full (the client rule), so its number is all it is.
    "volume_managed": True,
    "volume_mechanism": "software_api",
    "volume_handed": True,
    "controls": ["play", "pause", "next", "previous", "seek", "shuffle", "repeat", "activate"],
}

REPEAT = {"off": "off", "context": "all", "track": "one"}
TO_SOLOIST_REPEAT = {"off": "off", "all": "context", "one": "track"}
#: Soloist's cover sizes, best first for each use.
LARGE = ("xlarge", "large", "default", "medium", "small")
SMALL = ("small", "medium", "default", "large", "xlarge")
#: How long the app's leftover level is held back after an acquisition, if
#: the core's handed level does not come first (ADR-0054 §5).
HOLD_VOLUME_S = 3.0
#: **How long a level the core handed is held against Spotify's own.**
#: Found on sofapi (2026-12-01): handed 29 at an acquisition, Soloist took
#: it, then Spotify's servers set the device back to the level they had
#: stored for it (100) - and the core, told 100, put the DAC at full. Inside
#: this window a different level from Soloist is that leftover: the handed
#: one is set again and nothing is reported. **1 s, not 5** (2026-12-02):
#: Spotify's level came 0.08-0.2 s after the hand-over on sofapi, the
#: phone's slider from 1.4 s on, and 5 s set back a raise made at once.
HANDED_HOLD_S = 1.0
#: **The app's level heard just before a takeover** is logged with its time
#: (numbers only) when it came at most this long before the device became
#: the account's active one: Spotify's level once came a second before it
#: (2 December); an older one may be another device's (B14).
APP_FRESH_S = 3.0
#: How long after a takeover each level from the app is logged (numbers only).
APP_LOG_S = 10.0
#: **The sink's failed start counts this long** for a device that becomes
#: the account's active one after it: the sink opened 0.65 s before Soloist
#: said so on sofapi (2026-12-06); the hook says it again every 2 s at most.
NO_START_FRESH_S = 3.0
POSITION_ONLY = frozenset({"position"})
ANCHOR_S = 10.0
#: How long nothing must play before Soloist is restarted for a new build or
#: an account's prefs.
IDLE_S = 30.0
UPDATE_EVERY_S = 24 * 3600
FIRST_UPDATE_S = 3600
RETRY_DOWNLOAD_S = 600
#: When an account's prefs are looked at after its login (seconds apart).
PREFS_CHECKS_S = (5, 55)
#: A new build that ends within this long is taken back (the step back).
TRIAL_S = 60.0

KEY_MISSING = "Add your Spotify key: without one, Spotify Soloist cannot start."
KEY_REFUSED = "Spotify refused this key. Check it, or generate a new one."
KEY_ACCEPTED = "Accepted by Spotify"
KEY_SAVED = "Saved. Spotify checks it when a phone first connects."


def hello() -> dict:
    return {"id": ID, "kind": "renderer", "name": NAME, "release_action": "disconnect",
            "capabilities": CAPABILITIES}


def _pick(covers, order) -> str | None:
    if not isinstance(covers, list):
        return None
    by_size = {c.get("size"): c.get("url") for c in covers if isinstance(c, dict) and c.get("url")}
    for size in order:
        if by_size.get(size):
            return by_size[size]
    return next(iter(by_size.values()), None)


def _name(node) -> str | None:
    try:
        name = node["decorations"]["identity"]["name"]
    except (KeyError, TypeError):
        return None
    return name if isinstance(name, str) and name else None


def metadata_of(state: dict) -> dict:
    """The contract's `metadata` from a `playback_state` event."""
    item = state.get("item") if isinstance(state.get("item"), dict) else {}
    deco = item.get("decorations") if isinstance(item.get("decorations"), dict) else {}
    parent = (deco.get("parent") or {}).get("entity") if isinstance(deco.get("parent"), dict) else None
    creators = [_name(c.get("entity")) for c in deco.get("creators") or [] if isinstance(c, dict)]
    covers = (deco.get("visual_identity") or {}).get("cover") if isinstance(deco.get("visual_identity"), dict) else None
    playback = deco.get("playback") if isinstance(deco.get("playback"), dict) else {}
    position = state.get("position") if isinstance(state.get("position"), dict) else {}
    options = state.get("options") if isinstance(state.get("options"), dict) else {}
    status = state.get("status")
    out = {
        "track_id": item.get("uri"),
        "title": _name(item),
        "artist": ", ".join(c for c in creators if c) or None,
        "album": _name(parent),
        "artwork": _pick(covers, LARGE),
        "artwork_small": _pick(covers, SMALL),
        "duration": _seconds(playback.get("duration_ms")),
        "position": _seconds(position.get("position_ms")),
        "transport": {"playing": "playing", "buffering": "playing", "paused": "paused"}.get(status, "stopped"),
        "source_type": "stream",
        "shuffle": options.get("shuffle") if isinstance(options.get("shuffle"), bool) else None,
        "repeat": REPEAT.get(options.get("repeat")),
    }
    return {k: v for k, v in out.items() if v is not None}


def _seconds(ms):
    return round(ms / 1000) if isinstance(ms, (int, float)) else None


class Bridge:
    """What the plugin knows, kept across connections to the core: a
    reconnect says all of it again."""

    def __init__(self) -> None:
        self.core: Core | None = None
        self.soloist: Soloist | None = None
        self.available: bool | None = None
        self.key_row: dict | None = None
        self.services: list[dict] = []
        self.software: dict | None = None
        self.active = False
        #: Whether this device is the account's active one (Soloist's `is_active`).
        self.is_active = False
        #: The account's status as Soloist last reported it, active or not.
        self.reported: str | None = None
        self.last_state: dict | None = None
        self.status: str | None = None
        self.playing_since: float | None = None
        self.stopped_since = time.monotonic()
        self.volume: int | None = None
        self.hold_volume_until = 0.0
        self.handed: int | None = None
        self.handed_until = 0.0
        #: The last level Soloist reported, active or not, and when.
        self.app_heard: tuple[int, float] | None = None
        #: When this device last became the account's active one.
        self.active_since: float | None = None
        #: When we last took the device.
        self.took_at: float | None = None
        #: When the sink last could not start (ADR-0190 B19).
        self.no_start_at: float | None = None
        self.last_meta: dict = {}
        self.sent_at = 0.0
        #: Set by the key, the build and the accounts' prefs; read by `run`.
        self.loop: asyncio.AbstractEventLoop | None = None

    # --- to the core ---------------------------------------------------------------

    async def send(self, t: str, **fields) -> None:
        if self.core is None:
            return
        try:
            await self.core.event(t, **fields)
        except (ConnectionError, OSError):
            pass

    async def say_all(self) -> None:
        if self.available is not None:
            await self.send("available", available=self.available)
        if self.key_row is not None:
            await self.send("row", key="key", **self.key_row)
        if self.software is not None:
            await self.send("software", **self.software)
        await self.send("announce", services=self.services)
        if self.last_meta:
            await self.send("metadata", metadata=self.last_meta)
        if self.volume is not None:
            await self.send("volume", value=self.volume, steps=100)

    async def set_available(self, available: bool) -> None:
        if available != self.available:
            self.available = available
            await self.send("available", available=available)

    async def set_key_row(self, state: str | None, text: str | None = None, error: str | None = None) -> None:
        row = {"state": state, "text": text, "error": error}
        row = {k: v for k, v in row.items() if v is not None} if state else {"state": None}
        if row != self.key_row:
            self.key_row = row
            await self.send("row", key="key", **row)

    def report_software(self, status: dict) -> None:
        """From any thread (a download runs in one)."""
        (self.loop or asyncio.get_running_loop()).call_soon_threadsafe(self._software, status)

    def _software(self, status: dict) -> None:
        self.software = status
        asyncio.ensure_future(self.send("software", **status))

    async def announce(self, port: int | None, path: str = "/zc") -> None:
        self.services = ([{"type": "_spotify-connect._tcp", "port": port,
                           "txt": {"VERSION": "1.0", "CPath": path}}] if port else [])
        await self.send("announce", services=self.services)

    # --- from Soloist ---------------------------------------------------------------

    async def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "auth_state":
            await self.set_available(bool(event.get("logged_in")))
            await self._active_is(event.get("is_active"))
        elif kind == "playback_changed":
            self.reported = event.get("status")
            await self._active_is(event.get("is_active"))
            if self.reported == "playing" and not self.is_active and self.soloist is not None:
                # Said before Soloist says the device is its own: asked once.
                now = await self.soloist.now()
                if now is not None:
                    await self._active_is(now.get("is_active"))
            if self.is_active:
                await self._status_is(self.reported)
        elif kind == "playback_state":
            self.reported = event.get("status")
            self.last_state = event
            await self._active_is(event.get("is_active"))
            if self.is_active:
                await self._status_is(self.reported)
                await self._metadata(metadata_of(event))
                if isinstance(event.get("volume"), int) and self.volume is None:
                    self.volume = event["volume"]
        elif kind == "device_changed":
            await self._active_is(event.get("is_active"))
        elif kind == "volume_changed":
            value = event.get("volume")
            if not (isinstance(value, int) and 0 <= value <= 100):
                return
            now = time.monotonic()
            self.app_heard = (value, now)
            if not self.is_active:
                return
            if self.core_holds():
                # The core decides (ADR-0194): every level goes to it, held by nobody here.
                self.volume = value
                if self.took_at is not None and now - self.took_at < APP_LOG_S:
                    logger.info("the app's level %d, %.2f s after the takeover", value, now - self.took_at)
                await self.send("volume", value=value, steps=100)
                return
            if self.handed is not None and now < self.handed_until and value != self.handed:
                # Spotify's stored level arriving after the core's: the core's
                # stands, and the leftover is not passed on.
                logger.info("Spotify set the level back to its own; the player's handed level stands")
                if self.soloist is not None:
                    await self.soloist.ctl("volume", str(self.handed))
                return
            self.volume = value
            if now >= self.hold_volume_until:
                await self.send("volume", value=value, steps=100)

    def core_holds(self) -> bool:
        """The core holds the level it hands us (ADR-0194), so we hold nothing."""
        return self.core is not None and getattr(self.core, "start_held", False) is True

    async def _active_is(self, is_active) -> None:
        """Soloist's word on whether this device is the account's active one."""
        if not isinstance(is_active, bool) or is_active == self.is_active:
            return
        self.is_active = is_active
        if is_active:
            self.active_since = time.monotonic()
            if self.last_state is not None:
                await self._metadata(metadata_of({**self.last_state, "status": self.reported}))
            await self._status_is(self.reported)
            if (not self.active and self.no_start_at is not None
                    and time.monotonic() - self.no_start_at <= NO_START_FRESH_S):
                logger.info("Soloist's sound is waiting for the output; asking for it")
                await self._take()
            return
        # Playing elsewhere, or nowhere: given up here, nobody taking over.
        await self._status_is("stopped")
        await self._metadata(metadata_of({}))
        if self.active:
            self.active = False
            await self.send("release")

    async def _status_is(self, status) -> None:
        if not isinstance(status, str) or status == self.status:
            return
        self.status = status
        if status == "playing":
            self.playing_since = time.monotonic()
            if not self.active:
                await self._take()
        else:
            self.stopped_since = time.monotonic()

    async def _take(self) -> None:
        """Ask the core for the device: Soloist plays, or its sound waits."""
        self.active = True
        self.took_at = time.monotonic()
        if self.core_holds():
            self._log_app_heard()
            await self.send("acquire")
            return
        self.hold_volume_until = time.monotonic() + HOLD_VOLUME_S
        await self.send("acquire")

    def sink_could_not_start(self) -> None:
        """The plugin's WirePlumber hook: the sink could not start (B19)."""
        asyncio.ensure_future(self.output_wanted())

    async def output_wanted(self) -> None:
        """Soloist's sound is waiting for an output another source holds:
        asked for while this device is the account's active one. Not yet
        said: asked once, and `_active_is` takes it within `NO_START_FRESH_S`."""
        self.no_start_at = time.monotonic()
        if self.active:
            return
        if not self.is_active and self.soloist is not None:
            now = await self.soloist.now()
            if now is not None:
                await self._active_is(now.get("is_active"))
        if self.is_active and not self.active:
            logger.info("Soloist's sound is waiting for the output; asking for it")
            await self._take()

    def _log_app_heard(self) -> None:
        """The app's level at the takeover, if Soloist has said it - at most
        `APP_FRESH_S` before the device became active, or since - logged with
        its time, numbers only; the core hands the level playing."""
        heard, since = self.app_heard, self.active_since
        if heard is None or since is None or heard[1] < since - APP_FRESH_S:
            logger.info("the app's level not yet known at the takeover")
            return
        logger.info("the app's level %d at the takeover, heard %.2f s before it",
                    heard[0], (self.took_at or heard[1]) - heard[1])

    async def _metadata(self, metadata: dict) -> None:
        moved = {k: v for k, v in metadata.items() if k not in POSITION_ONLY}
        anchored = {k: v for k, v in self.last_meta.items() if k not in POSITION_ONLY}
        if moved != anchored or time.monotonic() - self.sent_at > ANCHOR_S:
            self.last_meta = metadata
            self.sent_at = time.monotonic()
            await self.send("metadata", metadata=metadata)

    def idle_for(self) -> float:
        """Seconds since anything played; 0 while something does."""
        if self.status == "playing":
            return 0.0
        return time.monotonic() - self.stopped_since

    # --- from the core ----------------------------------------------------------------

    async def _ctl(self, *args: str) -> bool:
        if self.soloist is None:
            raise RuntimeError("Spotify Soloist is not running")
        if not await self.soloist.ctl(*args):
            raise RuntimeError(f"Spotify Soloist did not take {args[0]}")
        return True

    async def command(self, t: str, message: dict):
        if t == "release":
            # **Let go of the app, as the player's own Spotify does** (George,
            # 2026-12-06, ADR-0190 D8): Soloist pauses and is no longer the
            # account's device - `deactivate`, the account left paused - and
            # its PipeWire lets the device go about 1.2 s later (Finding 161),
            # inside the core's 3 s. Until 0.1.7 only a pause: the app went on
            # showing this player after another source took it.
            self.active = False
            if self.soloist is not None and self.is_active:
                # Never while the account plays elsewhere: that would pause it there.
                await self.soloist.ctl("deactivate")
            return True
        if t in ("signal_stop", "restart_after_release", "setting", "output"):
            # Nothing to add: the core acts on the unit itself; the rows with
            # an `env` restart it; Fixed is the core's own (volume_managed).
            return True
        if t == "device_freed":
            return True
        if t == "activate":
            await self._ctl("activate")
            return await self._ctl("play")
        if t == "transport":
            return await self._transport(message.get("command"), message.get("argument"))
        if t == "set_volume":
            steps = message.get("steps") or 100
            value = round(100 * float(message.get("value", 0)) / float(steps))
            value = max(0, min(100, value))
            self.hold_volume_until = 0.0
            if self.core_holds():
                # The core holds its own level against Spotify's (ADR-0194).
                self.handed, self.handed_until = None, 0.0
            else:
                self.handed, self.handed_until = value, time.monotonic() + HANDED_HOLD_S
            self.volume = value
            return await self._ctl("volume", str(value))
        raise ValueError(f"{t} is not something this plugin does")

    async def _transport(self, command, argument):
        simple = {"play": "play", "pause": "pause", "next": "next", "previous": "prev"}
        if command in simple:
            return await self._ctl(simple[command])
        if command == "seek":
            return await self._ctl("seek", str(max(0, int(float(argument) * 1000))))
        if command == "shuffle":
            return await self._ctl("shuffle", "on" if argument else "off")
        if command == "repeat":
            return await self._ctl("repeat", TO_SOLOIST_REPEAT.get(str(argument), "off"))
        raise ValueError(f"{command!r} is not a transport command this renderer has")


# --- the core's side ----------------------------------------------------------------------

async def serve_core(socket_path: str, bridge: Bridge) -> None:
    while True:
        core = Core(socket_path)
        try:
            await core.connect(hello())
        except Refused as exc:
            logger.error("the core refused us: %s", exc)
            return
        except (ConnectionError, OSError) as exc:
            logger.info("cannot reach the core (%s); retrying", exc)
            await asyncio.sleep(RECONNECT_S)
            continue
        bridge.core = core
        await bridge.say_all()
        try:
            await core.serve(bridge.command)
        finally:
            bridge.core = None
            await core.close()
        logger.info("disconnected; reconnecting in %.0fs", RECONNECT_S)
        await asyncio.sleep(RECONNECT_S)


# --- Soloist's side -----------------------------------------------------------------------

async def ensure_build(bridge: Bridge, opener=urllib.request.urlopen) -> software.Build:
    """A build that has not expired, downloading one when there is none,
    trying again every ten minutes while Spotify cannot be reached."""
    while True:
        current = software.installed().get("current")
        if current is not None and current.days_left() > 0:
            bridge.report_software(software._status("installed", current.label))
            return current
        bridge.report_software(software._status("preparing"))
        build = await asyncio.to_thread(software.fetch, bridge.report_software, None, opener)
        if build is not None:
            software.make_current(build)
            bridge.report_software(software._status("installed", build.label))
            return build
        await asyncio.sleep(RETRY_DOWNLOAD_S)


async def watch_updates(bridge: Bridge, restart: asyncio.Event, reasons: set,
                        opener=urllib.request.urlopen) -> None:
    """Once a day: a newer build from Spotify, downloaded and made current;
    Soloist moved onto it while nothing plays (D3)."""
    await asyncio.sleep(FIRST_UPDATE_S)
    while True:
        try:
            current = software.installed().get("current")
            etag = await asyncio.to_thread(software.remote_etag, opener)
            if current is None or (etag and etag != current.etag) or current.days_left() <= 7:
                build = await asyncio.to_thread(software.fetch, bridge.report_software, None, opener)
                if build is not None and (current is None or build.sha256 != current.sha256):
                    software.make_current(build)
                    logger.info("a newer build, %s: Soloist moves to it while nothing plays", build.label)
                    reasons.add("a newer build")
                    restart.set()
                bridge.report_software(software._status("installed", (build or current).label)
                                       if (build or current) else software._status("failed"))
        except (OSError, ValueError) as exc:
            logger.warning("could not ask Spotify for a newer build: %s", exc)
        await asyncio.sleep(UPDATE_EVERY_S)


async def run(bridge: Bridge, paths: Paths) -> int:
    key = (os.environ.get("SOLOIST_API_KEY") or "").strip()
    # Test only, set in the unit by hand, never a setting: run on a key
    # Soloist already holds (a data folder copied in), for tests on a player
    # without anyone typing a key.
    held = (os.environ.get("SOLOIST_TEST_HELD_KEY") == "1"
            and (paths.data / "credentials" / "api_key").is_file())
    if not key and not held:
        await bridge.set_available(False)
        await bridge.set_key_row("failed", error=KEY_MISSING)
        logger.info("no key yet; waiting for one (the player restarts the plugin when it is typed)")
        await asyncio.Event().wait()
    build = await ensure_build(bridge)
    binary = build.binary()
    state = read_state(paths)
    if key and state.get("key") != fingerprint(key):
        if await store_key(binary, paths, key):
            state = {**state, "key": fingerprint(key), "key_state": None}
            write_state(paths, state)
    row = {"accepted": ("done", KEY_ACCEPTED, None), "refused": ("failed", None, KEY_REFUSED)}.get(
        state.get("key_state"), ("done", KEY_SAVED, None))
    await bridge.set_key_row(*row)

    def key_is(verdict: str) -> None:
        nonlocal state
        if state.get("key_state") != verdict:
            state = {**read_state(paths), "key_state": verdict}
            write_state(paths, state)
        r = {"accepted": ("done", KEY_ACCEPTED, None), "refused": ("failed", None, KEY_REFUSED)}[verdict]
        asyncio.ensure_future(bridge.set_key_row(*r))

    crash_reports(paths, (os.environ.get("SOLOIST_CRASH_REPORTS") or "").lower() == "true")
    prepare_prefs(paths)
    sound = Sound()
    sound.on_no_start = bridge.sink_could_not_start
    await sound.start()
    restart = asyncio.Event()
    reasons: set[str] = set()
    updates = asyncio.ensure_future(watch_updates(bridge, restart, reasons))
    name = (os.environ.get("GEXIS_DEVICE_NAME") or "").strip() or NAME_FALLBACK
    try:
        while True:
            build = software.installed().get("current") or build
            soloist = Soloist(build.binary(), paths, name, sound.env)

            def logged_in(on: bool) -> None:
                asyncio.ensure_future(bridge.set_available(on))
                if on:
                    key_is("accepted")
                    asyncio.ensure_future(_prefs_after_login(paths, restart, reasons))

            events = Events(
                zeroconf=lambda port, path: asyncio.ensure_future(bridge.announce(port, path)),
                logged_in=logged_in,
                key_refused=lambda: key_is("refused"),
            )
            started = time.monotonic()
            await soloist.start(events)
            bridge.soloist = soloist
            pump = asyncio.ensure_future(_pump(bridge, soloist))
            ended = asyncio.ensure_future(soloist.wait())
            code, restarted = None, False
            while code is None and not restarted:
                waiter = asyncio.ensure_future(restart.wait())
                done, _ = await asyncio.wait({ended, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if ended in done:
                    waiter.cancel()
                    code = ended.result()
                    break
                # A restart is wanted: only once nothing has played for a while.
                if bridge.idle_for() < IDLE_S:
                    await asyncio.sleep(5)
                    continue
                restart.clear()
                logger.info("restarting Soloist: %s", ", ".join(sorted(reasons)) or "asked")
                reasons.clear()
                await soloist.stop()
                restarted = True
            pump.cancel()
            bridge.soloist = None
            await bridge.announce(None)
            await bridge.set_available(False)
            if restarted:
                prepare_prefs(paths)
                continue
            logger.info("Soloist ended (%s)", code)
            if code == 10:
                # Expired while running: a newer build, then on.
                await ensure_build(bridge)
                continue
            if code != 0 and time.monotonic() - started < TRIAL_S and software.step_back() is not None:
                continue
            return code if code >= 0 else 128 - code
    finally:
        updates.cancel()
        await sound.stop()


async def _prefs_after_login(paths: Paths, restart: asyncio.Event, reasons: set) -> None:
    """**An account's own prefs**, which Soloist writes at its first login,
    without normalisation off (Finding 161). Looked for a little after the
    login, when Soloist has written them; Soloist then restarts once nothing
    has played for a while, the setting written while it is stopped."""
    for wait in PREFS_CHECKS_S:
        await asyncio.sleep(wait)
        if accounts_needing_prefs(paths):
            logger.info("an account without normalisation off: Soloist restarts while nothing plays")
            reasons.add("an account's prefs")
            restart.set()
            return


async def _pump(bridge: Bridge, soloist: Soloist) -> None:
    """Soloist's WebSocket events into the bridge, the trace started again
    whenever it ends while Soloist runs."""
    if not await soloist.ready():
        return
    while soloist.proc is not None and soloist.proc.returncode is None:
        try:
            async for event in soloist.trace():
                await bridge.on_event(event)
        except (OSError, ValueError) as exc:
            logger.warning("Soloist's events: %s", exc)
        await asyncio.sleep(1)


async def plugin_and_soloist(socket_path: str) -> int:
    bridge = Bridge()
    bridge.loop = asyncio.get_running_loop()
    adapter = asyncio.ensure_future(serve_core(socket_path, bridge))
    try:
        return await run(bridge, Paths())
    finally:
        adapter.cancel()


def main() -> None:
    parser = argparse.ArgumentParser(description="Spotify Soloist as a Gexis plugin")
    parser.add_argument("--socket", default=os.environ.get(
        "GEXIS_PLUGIN_SOCKET", os.environ.get("GEXIS_SOCKET", "/run/gexis/plugins.sock")))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        sys.exit(asyncio.run(plugin_and_soloist(args.socket)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
