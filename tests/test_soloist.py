# Soloist's side: prefs, crash reports, its output and its events. Made-up
# names only.
import os

from gexis_soloist import soloist
from gexis_soloist.soloist import Events, Paths, parse_event, read_line


def test_prefs_set_without_losing_soloists_own(tmp_path):
    p = tmp_path / "prefs"
    p.write_text("core.clock_delta=12\naudio.normalize_v2=true\n")
    assert soloist.set_prefs(p, soloist.PREFS) is True
    lines = p.read_text().splitlines()
    assert "core.clock_delta=12" in lines and "audio.normalize_v2=false" in lines
    assert "audio.play_bitrate_enumeration=5" in lines
    assert soloist.set_prefs(p, soloist.PREFS) is False, "unchanged the second time"


def test_an_account_soloist_made_without_the_setting_is_found_and_fixed(tmp_path):
    paths = Paths(tmp_path)
    user = paths.data / "settings" / "Users" / "someone"
    user.mkdir(parents=True)
    (user / "prefs").write_text("audio.gapless_migrated_to_ps=true\n")
    assert soloist.accounts_needing_prefs(paths) == 1
    assert soloist.prepare_prefs(paths) == 1
    assert soloist.accounts_needing_prefs(paths) == 0
    assert "audio.normalize_v2=false" in paths.global_prefs.read_text()


def test_crash_reports_off_is_a_file_where_the_folder_was(tmp_path):
    paths = Paths(tmp_path)
    dumps = paths.crashpad / "completed"
    dumps.mkdir(parents=True)
    (dumps / "x.dmp").write_bytes(b"memory")
    soloist.crash_reports(paths, False)
    assert paths.crashpad.is_file() and not dumps.exists()
    assert not os.access(paths.crashpad, os.W_OK) or os.geteuid() == 0
    soloist.crash_reports(paths, False)  # again: no harm
    soloist.crash_reports(paths, True)
    assert not paths.crashpad.exists()


def test_the_lines_acted_on_and_what_is_logged_of_them():
    seen = {}
    events = Events(zeroconf=lambda port, path: seen.update(port=port, path=path),
                    logged_in=lambda on: seen.update(on=on),
                    key_refused=lambda: seen.update(refused=True),
                    expires=lambda days: seen.update(days=days))
    assert read_line("17:51:26.806 I [f:52 ] Started ZeroConf service on port 52749 path /zc", events) == "zeroconf on port 52749"
    assert seen["port"] == 52749 and seen["path"] == "/zc"
    assert read_line("I [f:128 ] client expires in 89 days", events) and seen["days"] == 89
    assert read_line("I SpeakerAuth: Login state changed: LOGGING_IN -> LOGGED_IN", events) == "logged in"
    assert seen["on"] is True
    assert read_line("W login failed: make sure the API key is valid", events) == "Spotify refused the key"
    assert seen["refused"] is True
    assert read_line("I SpeakerAuth: Login state changed: LOGGING_IN -> LOGGED_OUT", events) == "logged out"
    assert seen["on"] is False
    # Anything else - which can carry an account or a track - is not logged.
    assert read_line("I logged in as someone", events) is None
    assert read_line("E Failed to initialize mdns", events) is None


def test_a_trace_line_is_a_timestamp_and_an_object():
    assert parse_event('1796154404448 {"type":"device_changed","is_active":true}') == {
        "type": "device_changed", "is_active": True}
    assert parse_event("connected to ws://127.0.0.1:1") is None
    assert parse_event('1 {"no":"type"}') is None


def test_the_key_is_never_kept_only_its_fingerprint():
    assert soloist.fingerprint("abc") == soloist.fingerprint("abc") != soloist.fingerprint("abd")
    assert "abc" not in soloist.fingerprint("abc")
