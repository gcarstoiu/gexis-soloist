# SPDX-License-Identifier: GPL-3.0-or-later
"""**The plugin's own PipeWire** (Gexis ADR-0190 C2).

Spotify Soloist plays only into PipeWire or PulseAudio, and the player has
neither. The package carries PipeWire and WirePlumber (`pw/`, built by
`bundle-pipewire.sh` from pinned Raspberry Pi OS and Debian packages), and
this starts them for the plugin alone: a runtime folder in the plugin's
private `/tmp`, one ALSA sink on the player's `output`, no device monitors,
no D-Bus. Proven bit-exact in the plugin's sandbox (Gexis Finding 161, P1).

`SOLOIST_OUTPUT` names another ALSA device instead of `output`, for silent
tests on a player (a loopback); it is not a setting.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Callable

logger = logging.getLogger("gexis_soloist.sound")

PACKAGE = Path(__file__).resolve().parents[2]
BUNDLE = PACKAGE / "pw"
CONF = PACKAGE / "conf"
OUTPUT = "output"
SINK = "soloist_out"
#: PipeWire's log: warnings, and the ALSA sink's own information.
SINK_LOG = "2,spa.alsa:3"
#: What the relink hook (`relink-sink.lua`) says when the sink could not
#: start: Soloist's sound waiting for an output another source holds.
NO_START = "the sink could not start"


def runtime() -> Path:
    return Path(os.environ.get("SOLOIST_RUNTIME") or "/tmp/gexis-soloist")


def render(run: Path, output: str, bundle: Path = BUNDLE, conf: Path = CONF) -> None:
    """The configuration for this start, written into the runtime folder."""
    pw = run / "conf" / "pipewire"
    wp = run / "conf" / "wireplumber"
    (pw / "client.conf.d").mkdir(parents=True, exist_ok=True)
    (wp / "wireplumber.conf.d").mkdir(parents=True, exist_ok=True)
    (run / "state").mkdir(exist_ok=True)
    if any(c in output for c in '"\n\\'):
        raise ValueError("not an ALSA device name")
    (pw / "pipewire.conf").write_text((conf / "pipewire.conf.in").read_text().replace("@OUTPUT@", output))
    shutil.copyfile(bundle / "share/pipewire/client.conf", pw / "client.conf")
    shutil.copyfile(conf / "client.conf.d-fixed-volume.conf", pw / "client.conf.d/50-fixed-volume.conf")
    shutil.copyfile(bundle / "share/wireplumber/wireplumber.conf", wp / "wireplumber.conf")
    shutil.copyfile(conf / "wireplumber.conf.d-soloist.conf", wp / "wireplumber.conf.d/50-soloist.conf")
    # The stream linked again when the sink could not start: the output still
    # held by the source being let go (Gexis ADR-0190 B17). Named by its path
    # in the package.
    script = (conf / "relink-sink.lua").resolve()
    if any(c in str(script) for c in '"\n\\'):
        raise ValueError("not a usable path for WirePlumber")
    (wp / "wireplumber.conf.d/60-relink.conf").write_text(
        (conf / "wireplumber.conf.d-relink.conf.in").read_text().replace("@SCRIPT@", str(script)))


def environment(run: Path, bundle: Path = BUNDLE, base: dict | None = None) -> dict[str, str]:
    """What PipeWire, WirePlumber and Soloist (a PipeWire client) run with:
    the bundle's libraries and modules, this start's configuration."""
    env = dict(base if base is not None else os.environ)
    lib = bundle / "lib"
    env.update({
        "XDG_RUNTIME_DIR": str(run),
        "PIPEWIRE_RUNTIME_DIR": str(run),
        "PIPEWIRE_CONFIG_DIR": str(run / "conf/pipewire"),
        "LD_LIBRARY_PATH": str(lib),
        "SPA_PLUGIN_DIR": str(lib / "spa-0.2"),
        "PIPEWIRE_MODULE_DIR": str(lib / "pipewire-0.3"),
        "WIREPLUMBER_MODULE_DIR": str(lib / "wireplumber-0.5"),
        "WIREPLUMBER_CONFIG_DIR": str(run / "conf/wireplumber"),
        "WIREPLUMBER_DATA_DIR": str(bundle / "share/wireplumber"),
        "XDG_STATE_HOME": str(run / "state"),
        "XDG_CONFIG_HOME": str(run / "xdg"),
    })
    return env


class Sound:
    """PipeWire and WirePlumber, started and stopped together."""

    def __init__(self, bundle: Path = BUNDLE, conf: Path = CONF) -> None:
        self.bundle = bundle
        self.conf = conf
        self.run = runtime()
        self.env: dict[str, str] = {}
        self._procs: list[asyncio.subprocess.Process] = []
        self._reader: asyncio.Future | None = None
        #: Called when the sink could not start (Gexis ADR-0190 B19).
        self.on_no_start: Callable[[], None] | None = None

    async def start(self) -> None:
        output = os.environ.get("SOLOIST_OUTPUT") or OUTPUT
        self.run.mkdir(mode=0o700, parents=True, exist_ok=True)
        for stale in ("pipewire-0", "pipewire-0.lock", "pipewire-0-manager", "pipewire-0-manager.lock"):
            (self.run / stale).unlink(missing_ok=True)
        render(self.run, output, self.bundle, self.conf)
        self.env = environment(self.run, self.bundle)
        # The sink's opens, closes and period changes in the journal (a few
        # lines a play): a stutter can be matched to what the sink did
        # (Gexis ADR-0190 B18).
        pipewire = await asyncio.create_subprocess_exec(
            str(self.bundle / "bin/pipewire"), env={**self.env, "PIPEWIRE_DEBUG": SINK_LOG},
            stdin=asyncio.subprocess.DEVNULL)
        self._procs.append(pipewire)
        for _ in range(100):
            if (self.run / "pipewire-0").exists():
                break
            if pipewire.returncode is not None:
                raise RuntimeError(f"PipeWire ended at its start ({pipewire.returncode})")
            await asyncio.sleep(0.05)
        else:
            raise RuntimeError("PipeWire did not open its socket")
        # WirePlumber's lines come through here, each passed on to the journal
        # as it is: the relink hook's word that the sink could not start is
        # Soloist's sound waiting for the output, and the plugin asks for it
        # (Gexis ADR-0190 B19) - Soloist says `playing` only once it plays.
        # Without JOURNAL_STREAM it never writes to the journal itself.
        wireplumber = await asyncio.create_subprocess_exec(
            str(self.bundle / "bin/wireplumber"),
            env={k: v for k, v in self.env.items() if k != "JOURNAL_STREAM"},
            stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, limit=1 << 16)
        self._procs.append(wireplumber)
        assert wireplumber.stderr is not None
        self._reader = asyncio.ensure_future(self.read_log(wireplumber.stderr))
        await asyncio.sleep(1.0)
        if wireplumber.returncode is not None:
            raise RuntimeError(f"WirePlumber ended at its start ({wireplumber.returncode})")
        logger.info("PipeWire and WirePlumber up, playing to %s", output)

    async def read_log(self, stream: asyncio.StreamReader, out=None) -> None:
        """Every line on to `out` (the journal) unchanged; `on_no_start` at
        the hook's word. Read to the end whatever happens, so WirePlumber
        never waits on a full pipe."""
        out = out or sys.stderr
        while True:
            try:
                line = await stream.readline()
            except ValueError:
                continue  # longer than the limit: dropped by readline, read on
            if not line:
                return
            text = line.decode(errors="replace")
            try:
                out.write(text)
                out.flush()
            except (OSError, ValueError):
                pass
            if NO_START in text and self.on_no_start is not None:
                try:
                    self.on_no_start()
                except Exception:  # noqa: BLE001 - the reading goes on
                    logger.exception("the sink's word was not taken")

    def ended(self) -> int | None:
        """The exit code of the first of the two that ended, or None."""
        for proc in self._procs:
            if proc.returncode is not None:
                return proc.returncode
        return None

    async def stop(self) -> None:
        for proc in reversed(self._procs):
            if proc.returncode is None:
                proc.terminate()
        for proc in reversed(self._procs):
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        self._procs.clear()
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None
