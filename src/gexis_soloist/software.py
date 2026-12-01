# SPDX-License-Identifier: GPL-3.0-or-later
"""**Spotify Soloist's own builds** (Gexis ADR-0190 D3, C1).

Spotify publishes them several times a week at one address per
architecture, with no version in it and no checksum beside it, and each
build stops working 90 days after it was built. So the plugin cannot pin one
as Plexamp's does: it fetches the newest when it starts with none, looks for
a newer one once a day, and swaps only while nothing plays - keeping the
build before as a step back. Nothing of Spotify's is in the package.

Builds live in the plugin's `~/.cache`, which the player's backups leave out:
`soloist-builds/<sha256 prefix>/soloist`, with `builds.json` saying which is
current and which came before. Each step is reported to the core as a
`software` event (the contract), so the plugin's switch shows the download as
the player's own downloads are shown.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger("gexis_soloist.software")

URL = "https://soloist-builds.spotifycdn.com/soloist_release_arm64.tar.gz"
FROM = "Spotify"
NAME = "Spotify Soloist"
#: Spotify's documented lifetime of a build, from its build date.
LIFETIME_DAYS = 90
ATTEMPTS = 3
#: `soloist --version`: "soloist 1.4.0.30 build 1796126521 (20261201) (gcedbef4d51) (linux/aarch64)"
VERSION_LINE = re.compile(r"soloist (\S+) build (\d+) \((\d{8})\)")

Report = Callable[[dict], None]


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def builds_dir(base: Path | None = None) -> Path:
    return (base or home()) / ".cache" / "soloist-builds"


@dataclass(frozen=True)
class Build:
    folder: str
    version: str
    built: str  # YYYY-MM-DD
    sha256: str
    etag: str | None = None

    @property
    def label(self) -> str:
        return f"{NAME} {self.version}"

    def binary(self, base: Path | None = None) -> Path:
        return builds_dir(base) / self.folder / "soloist"

    def expires(self) -> dt.date:
        return dt.date.fromisoformat(self.built) + dt.timedelta(days=LIFETIME_DAYS)

    def days_left(self, today: dt.date | None = None) -> int:
        return (self.expires() - (today or dt.date.today())).days


def read_version(text: str) -> tuple[str, str] | None:
    """(version, YYYY-MM-DD) from `--version`'s line, or None."""
    m = VERSION_LINE.search(text)
    if not m:
        return None
    day = m.group(3)
    return m.group(1), f"{day[:4]}-{day[4:6]}-{day[6:]}"


# --- what is installed ---------------------------------------------------------

def _state_path(base: Path | None = None) -> Path:
    return builds_dir(base) / "builds.json"


def installed(base: Path | None = None) -> dict[str, Build]:
    """{"current": Build, "previous": Build}, either missing when there is none
    (or its folder has gone)."""
    try:
        raw = json.loads(_state_path(base).read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for which in ("current", "previous"):
        entry = raw.get(which) if isinstance(raw, dict) else None
        try:
            build = Build(**entry)
        except TypeError:
            continue
        if build.binary(base).is_file():
            out[which] = build
    return out


def _save(builds: dict[str, Build], base: Path | None = None) -> None:
    path = _state_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".new")
    temp.write_text(json.dumps({k: asdict(v) for k, v in builds.items()}, indent=1))
    temp.replace(path)


def make_current(build: Build, base: Path | None = None) -> None:
    """The new build in, the one it replaces kept as the step back, any older
    one removed."""
    builds = installed(base)
    old = builds.get("current")
    if old is not None and old.folder == build.folder:
        return
    stale = builds.get("previous")
    builds = {"current": build}
    if old is not None:
        builds["previous"] = old
    _save(builds, base)
    if stale is not None and stale.folder not in (build.folder, getattr(old, "folder", None)):
        shutil.rmtree(builds_dir(base) / stale.folder, ignore_errors=True)


def step_back(base: Path | None = None) -> Build | None:
    """The build before, made current again: the current one did not run."""
    builds = installed(base)
    previous = builds.get("previous")
    if previous is None:
        return None
    bad = builds.get("current")
    _save({"current": previous}, base)
    if bad is not None and bad.folder != previous.folder:
        shutil.rmtree(builds_dir(base) / bad.folder, ignore_errors=True)
    logger.warning("went back to %s", previous.label)
    return previous


# --- fetching -------------------------------------------------------------------

def _status(state: str, label: str = NAME, **more) -> dict:
    return {"label": label, "from": FROM, "state": state, "received": None, "total": None,
            "attempt": None, "attempts": None, "error": None, **more}


def remote_etag(opener: Callable = urllib.request.urlopen, url: str = URL) -> str | None:
    """The CDN's ETag for the newest build (its MD5), without downloading it."""
    request = urllib.request.Request(url, method="HEAD")
    with opener(request, timeout=30) as response:
        return (response.headers.get("ETag") or "").strip('"') or None


def run_version(binary: Path) -> tuple[str, str] | None:
    """Ask the build itself. An expired build exits 10 and may still print
    its line; a build that cannot run at all prints nothing."""
    try:
        done = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                              timeout=20, cwd=str(binary.parent))
    except (OSError, subprocess.SubprocessError):
        return None
    return read_version(done.stdout + done.stderr)


def fetch(report: Report, base: Path | None = None, opener: Callable = urllib.request.urlopen,
          url: str = URL, check: Callable[[Path], tuple[str, str] | None] = run_version) -> Build | None:
    """Download the newest build, unpack it and ask it its version, saying
    each step. Returns it (not yet current), or None."""
    root = builds_dir(base)
    root.mkdir(parents=True, exist_ok=True)
    partial = root / "download.part"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            digest = hashlib.sha256()
            with opener(url, timeout=60) as response, partial.open("wb") as out:
                total = int(response.headers.get("Content-Length") or 0) or None
                etag = (response.headers.get("ETag") or "").strip('"') or None
                received, said = 0, 0.0
                while block := response.read(1 << 16):
                    out.write(block)
                    digest.update(block)
                    received += len(block)
                    if time.monotonic() - said > 0.5:
                        said = time.monotonic()
                        report(_status("downloading", received=received, total=total,
                                       attempt=attempt, attempts=ATTEMPTS))
            report(_status("verifying", received=received, total=total))
            sha = digest.hexdigest()
            folder = sha[:16]
            report(_status("installing"))
            _unpack(partial, root / folder)
            partial.unlink(missing_ok=True)
            found = check(root / folder / "soloist")
            if found is None:
                shutil.rmtree(root / folder, ignore_errors=True)
                raise ValueError("the download does not run here")
            build = Build(folder=folder, version=found[0], built=found[1], sha256=sha, etag=etag)
            logger.info("%s downloaded (built %s, sha256 %s)", build.label, build.built, sha)
            return build
        except (OSError, ValueError, tarfile.TarError) as exc:
            partial.unlink(missing_ok=True)
            logger.warning("Spotify Soloist: attempt %d of %d failed: %s", attempt, ATTEMPTS, exc)
            if attempt < ATTEMPTS:
                report(_status("retrying", attempt=attempt + 1, attempts=ATTEMPTS))
                time.sleep(5 * attempt)
    report(_status("failed", error="Spotify Soloist could not be downloaded from Spotify"))
    return None


def _unpack(archive: Path, into: Path) -> None:
    """Swapped in whole; the archive's `soloist` must be a file."""
    work = into.with_name(into.name + ".unpacking")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(work, filter="data")
    found = [p for p in work.rglob("soloist") if p.is_file()]
    if len(found) != 1:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("the download does not hold one soloist program")
    found[0].chmod(0o755)
    top = found[0].parent
    shutil.rmtree(into, ignore_errors=True)
    top.rename(into)
    shutil.rmtree(work, ignore_errors=True)
