# Spotify's builds: fetched, checked, made current, stepped back from.
import datetime as dt
import io
import tarfile

from gexis_soloist import software


def _archive(program=b"#!/bin/sh\necho soloist\n") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in (("soloist", program), ("CHANGELOG.md", b"log")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class _Response(io.BytesIO):
    def __init__(self, data, etag="abc"):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data)), "ETag": f'"{etag}"'}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_the_version_line_is_read():
    assert software.read_version(
        "soloist 1.4.0.30 build 1796126521 (20261201) (gcedbef4d51) (linux/aarch64)") == ("1.4.0.30", "2026-12-01")
    assert software.read_version("nothing") is None


def test_a_build_lasts_ninety_days_from_its_build_date():
    build = software.Build("f", "1.4.0.30", "2026-12-01", "s")
    assert build.expires() == dt.date(2027, 3, 1)
    assert build.days_left(dt.date(2026, 12, 2)) == 89


def test_fetched_checked_then_current_and_the_one_before_kept(tmp_path):
    said = []
    opener = lambda url, timeout: _Response(_archive(), etag="e1")
    first = software.fetch(said.append, tmp_path, opener, check=lambda p: ("1.0", "2026-12-01"))
    assert first is not None and first.binary(tmp_path).is_file() and first.etag == "e1"
    software.make_current(first, tmp_path)
    second = software.fetch(said.append, tmp_path, lambda url, timeout: _Response(_archive(b"#!/bin/sh\n#2\n"), "e2"),
                            check=lambda p: ("1.1", "2026-12-05"))
    software.make_current(second, tmp_path)
    builds = software.installed(tmp_path)
    assert builds["current"].version == "1.1" and builds["previous"].version == "1.0"
    assert {s["state"] for s in said} >= {"verifying", "installing"}
    assert software.step_back(tmp_path).version == "1.0"
    assert software.installed(tmp_path) == {"current": first}
    assert not second.binary(tmp_path).exists()


def test_a_download_that_does_not_run_is_refused_and_said(tmp_path, monkeypatch):
    monkeypatch.setattr(software.time, "sleep", lambda s: None)
    said = []
    got = software.fetch(said.append, tmp_path, lambda url, timeout: _Response(_archive()), check=lambda p: None)
    assert got is None and said[-1]["state"] == "failed"
    assert software.installed(tmp_path) == {}
