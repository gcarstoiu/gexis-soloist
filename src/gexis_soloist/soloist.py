# SPDX-License-Identifier: GPL-3.0-or-later
"""**Spotify Soloist, run by the plugin** (Gexis ADR-0190).

Everything Soloist needs before it starts, and what it says while it runs:

- **The key** (D4, Gexis Finding 161 P3): handed to `soloist setup-api-key`
  on its standard input, never on a command line, and again only when it
  changes (its fingerprint is kept, never the key). Soloist takes any one
  line; Spotify judges the key at the first login, and the row says which.
- **Crash reports** (D5, P2): off, Soloist's `crashpad` folder is a plain
  file, so its crash handler never starts and nothing is written or sent;
  on, the folder is Soloist's again.
- **Normalisation off, lossless on** (C6): in Soloist's own prefs, and in
  each account's, which Soloist makes at that account's first login without
  the setting.
- **What it says**: its output is read for the few lines the plugin acts
  on - its zeroconf port, its login, a refused key, its expiry - and only
  those are logged, without names: everything else Soloist prints can carry
  an account, a device or a track.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from pathlib import Path

logger = logging.getLogger("gexis_soloist.soloist")

#: Soloist's own prefs keys (Finding 161): normalisation off, the lossless
#: tier where the account and its country have it.
PREFS = {
    "audio.normalize_v2": "false",
    "audio.play_bitrate_enumeration": "5",
    "audio.play_bitrate_non_metered_enumeration": "5",
    "audio.play_bitrate_non_metered_migrated": "true",
}
USER_PREFS = {"audio.normalize_v2": "false"}
CACHE_MB = 200

ZEROCONF = re.compile(r"Started ZeroConf service on port (\d+) path (\S+)")
EXPIRES = re.compile(r"client expires in (\d+) day")
LOGGED_IN = "-> LOGGED_IN"
LOGGED_OUT = re.compile(r"LOGG(?:ED|ING)_IN -> LOGGED_OUT")
KEY_REFUSED = "make sure the API key is valid"
NO_KEY = "API key setup is incomplete"
EXPIRED = "client expired"
#: The few lines worth a journal line, by what they are, never by what they say.
NOISE = re.compile(r"Failed to initialize mdns")


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


class Paths:
    """Where Soloist keeps things, in the plugin's own folder: its data
    (key, sign-in, prefs) backed up with the plugin; its audio cache not."""

    def __init__(self, base: Path | None = None) -> None:
        self.home = Path(base or os.environ.get("HOME") or Path.home())
        self.data = self.home / "soloist"
        self.cache = self.home / ".cache" / "soloist-audio"
        self.state = self.home / "gexis-soloist.json"

    @property
    def crashpad(self) -> Path:
        return self.data / "crashpad"

    @property
    def global_prefs(self) -> Path:
        return self.data / "settings" / "prefs"

    def user_prefs(self) -> list[Path]:
        return sorted((self.data / "settings" / "Users").glob("*/prefs"))


# --- plugin state ------------------------------------------------------------------

def read_state(paths: Paths) -> dict:
    try:
        state = json.loads(paths.state.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(paths: Paths, state: dict) -> None:
    temp = paths.state.with_suffix(".new")
    temp.write_text(json.dumps(state))
    temp.replace(paths.state)


# --- prefs ---------------------------------------------------------------------------

def set_prefs(path: Path, wanted: dict[str, str]) -> bool:
    """`key=value` lines, the wanted ones set, the rest left as Soloist wrote
    them. True when the file changed."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        lines = []
    seen, out, changed = set(), [], False
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in wanted:
            seen.add(key)
            new = f"{key}={wanted[key]}"
            changed |= new != line
            out.append(new)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            out.append(f"{key}={value}")
            changed = True
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".gexis-new")
        temp.write_text("\n".join(out) + "\n")
        temp.replace(path)
    return changed


def accounts_needing_prefs(paths: Paths) -> int:
    """How many accounts' prefs lack normalisation off - made by Soloist at a
    first login, after it dropped the setting from its own prefs."""
    count = 0
    for path in paths.user_prefs():
        try:
            text = path.read_text()
        except OSError:
            continue
        if "audio.normalize_v2=false" not in text.splitlines():
            count += 1
    return count


def prepare_prefs(paths: Paths) -> int:
    """Soloist stopped: its prefs and every account's. Returns how many
    account files were changed."""
    set_prefs(paths.global_prefs, PREFS)
    return sum(set_prefs(p, USER_PREFS) for p in paths.user_prefs())


# --- crash reports -------------------------------------------------------------------

def crash_reports(paths: Paths, allowed: bool) -> None:
    """Off: `crashpad` a plain, read-only file - the handler does not start,
    and dumps already written go. On: the file gone, Soloist's again."""
    target = paths.crashpad
    if allowed:
        if target.is_file() or target.is_symlink():
            target.chmod(0o600)
            target.unlink()
        return
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    elif target.is_symlink():
        target.unlink()
    if not target.exists():
        paths.data.mkdir(parents=True, exist_ok=True)
        target.write_text("")
    target.chmod(0o400)


# --- the key ---------------------------------------------------------------------------

async def store_key(binary: Path, paths: Paths, key: str) -> bool:
    """`soloist setup-api-key`, the key on its standard input. True when
    Soloist saved it."""
    paths.data.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        str(binary), "setup-api-key", "--data-dir", str(paths.data),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        cwd=str(binary.parent))
    out, _ = await proc.communicate((key.strip() + "\n").encode())
    saved = proc.returncode == 0 and b"API key saved" in out
    logger.info("the key %s", "was handed to Soloist" if saved else f"was not taken ({proc.returncode})")
    return saved


# --- running it -------------------------------------------------------------------------

class Events:
    """What the plugin hears from Soloist's own output. Each a callable
    taking the value; any may be left as None."""

    def __init__(self, *, zeroconf=None, logged_in=None, key_refused=None, expires=None) -> None:
        self.zeroconf: Callable[[int, str], None] | None = zeroconf
        self.logged_in: Callable[[bool], None] | None = logged_in
        self.key_refused: Callable[[], None] | None = key_refused
        self.expires: Callable[[int], None] | None = expires


def read_line(line: str, events: Events) -> str | None:
    """Act on one line of Soloist's output; return what may be logged, or None."""
    if m := ZEROCONF.search(line):
        if events.zeroconf:
            events.zeroconf(int(m.group(1)), m.group(2))
        return f"zeroconf on port {m.group(1)}"
    if m := EXPIRES.search(line):
        if events.expires:
            events.expires(int(m.group(1)))
        return f"this build expires in {m.group(1)} days"
    if LOGGED_IN in line and "LOGGING_IN" in line:
        if events.logged_in:
            events.logged_in(True)
        return "logged in"
    if LOGGED_OUT.search(line):
        if events.logged_in:
            events.logged_in(False)
        return "logged out"
    if KEY_REFUSED in line:
        if events.key_refused:
            events.key_refused()
        return "Spotify refused the key"
    if EXPIRED in line:
        return "this build has expired"
    if NO_KEY in line:
        return "no key"
    return None


class Soloist:
    """One Soloist process and its control channel."""

    def __init__(self, binary: Path, paths: Paths, name: str, env: dict[str, str]) -> None:
        self.binary = binary
        self.paths = paths
        self.name = name
        self.env = env
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None

    async def start(self, events: Events) -> None:
        self.paths.cache.mkdir(parents=True, exist_ok=True)
        (self.paths.data / "ws.port").unlink(missing_ok=True)
        self.proc = await asyncio.create_subprocess_exec(
            str(self.binary), "--device-name", self.name, "--data-dir", str(self.paths.data),
            "--cache-dir", str(self.paths.cache), "--cache-size", str(CACHE_MB),
            "--ws", "127.0.0.1:0", "--verbose",
            env=self.env, cwd=str(self.binary.parent), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self._reader = asyncio.ensure_future(self._read(events))

    async def _read(self, events: Events) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        ansi = re.compile(r"\x1b\[[0-9;]*m")
        while line := await self.proc.stdout.readline():
            text = ansi.sub("", line.decode(errors="replace")).rstrip()
            said = read_line(text, events)
            if said:
                logger.info("soloist: %s", said)

    async def wait(self) -> int:
        assert self.proc is not None
        code = await self.proc.wait()
        if self._reader is not None:
            try:
                await asyncio.wait_for(self._reader, 2)
            except asyncio.TimeoutError:
                self._reader.cancel()
        return code

    async def stop(self) -> None:
        if self.proc is None or self.proc.returncode is not None:
            return
        self.proc.terminate()
        try:
            await asyncio.wait_for(self.proc.wait(), 5)
        except asyncio.TimeoutError:
            self.proc.kill()
            await self.proc.wait()

    async def ready(self, timeout: float = 15.0) -> bool:
        """Its WebSocket is listening (`ws.port` written)."""
        for _ in range(int(timeout / 0.1)):
            if (self.paths.data / "ws.port").is_file():
                return True
            if self.proc is None or self.proc.returncode is not None:
                return False
            await asyncio.sleep(0.1)
        return False

    async def ctl(self, *args: str, timeout: float = 6.0) -> bool:
        """`soloist ctl <args>` - each returns in about 0.12 s (Finding 161)."""
        proc = await asyncio.create_subprocess_exec(
            str(self.binary), "ctl", "--data-dir", str(self.paths.data), *args,
            env=self.env, cwd=str(self.binary.parent), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        try:
            return await asyncio.wait_for(proc.wait(), timeout) == 0
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False

    async def now(self, timeout: float = 6.0) -> dict | None:
        """`soloist ctl now --json`: the account's playback as this Soloist
        sees it, `is_active` saying whether it is this device's."""
        proc = await asyncio.create_subprocess_exec(
            str(self.binary), "ctl", "--data-dir", str(self.paths.data), "now", "--json",
            env=self.env, cwd=str(self.binary.parent), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1 << 20)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return None
        return parse_event(out.decode(errors="replace")) if proc.returncode == 0 else None

    async def trace(self) -> AsyncIterator[dict]:
        """Soloist's WebSocket events, one dict each, for as long as the
        trace runs. A line is a millisecond timestamp and a JSON object."""
        proc = await asyncio.create_subprocess_exec(
            str(self.binary), "ctl", "--data-dir", str(self.paths.data), "trace",
            env=self.env, cwd=str(self.binary.parent), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1 << 20)
        try:
            assert proc.stdout is not None
            while line := await proc.stdout.readline():
                event = parse_event(line.decode(errors="replace"))
                if event is not None:
                    yield event
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


def parse_event(line: str) -> dict | None:
    start = line.find("{")
    if start < 0:
        return None
    try:
        event = json.loads(line[start:])
    except ValueError:
        return None
    return event if isinstance(event, dict) and isinstance(event.get("type"), str) else None
