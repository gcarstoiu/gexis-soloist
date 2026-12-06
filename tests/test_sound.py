# The private PipeWire's configuration.
import asyncio
from pathlib import Path

import pytest

from gexis_soloist import sound

PKG = Path(__file__).resolve().parents[1]


def test_the_configuration_names_the_output(tmp_path):
    bundle = tmp_path / "pw"
    (bundle / "share/pipewire").mkdir(parents=True)
    (bundle / "share/wireplumber").mkdir(parents=True)
    (bundle / "share/pipewire/client.conf").write_text("# client")
    (bundle / "share/wireplumber/wireplumber.conf").write_text("# wp")
    sound.render(tmp_path / "run", "output", bundle, PKG / "conf")
    conf = (tmp_path / "run/conf/pipewire/pipewire.conf").read_text()
    assert 'api.alsa.path    = "output"' in conf and "@OUTPUT@" not in conf
    assert 'audio.format     = "S32LE"' in conf
    assert "node.pause-on-idle = false" in conf, "a skip must not stop the player's loopback"
    assert "session.suspend-timeout-seconds = 1" in conf, "and the device is still let go"
    for limit in ("quantum ", "min-quantum ", "max-quantum "):
        assert f"default.clock.{limit}" in conf
    assert conf.count("= 2048") == 3, "one period size: a change restarts the loopback (B18)"
    assert (tmp_path / "run/conf/pipewire/client.conf.d/50-fixed-volume.conf").is_file()
    relink = (tmp_path / "run/conf/wireplumber/wireplumber.conf.d/60-relink.conf").read_text()
    script = (PKG / "conf/relink-sink.lua").resolve()
    assert f'name = "{script}", type = script/lua' in relink and "@SCRIPT@" not in relink
    assert "custom.gexis-relink-sink = required" in relink, "a sink stuck in error is linked again"
    assert 'local SINK = "soloist_out"' in script.read_text(), "the sink pipewire.conf makes"
    assert "node.name        = soloist_out" in conf
    with pytest.raises(ValueError):
        sound.render(tmp_path / "run", 'x" injected', bundle, PKG / "conf")


def test_children_run_on_the_bundle():
    env = sound.environment(Path("/run/x"), Path("/pkg/pw"), base={"PATH": "/usr/bin"})
    assert env["LD_LIBRARY_PATH"] == "/pkg/pw/lib"
    assert env["PIPEWIRE_CONFIG_DIR"] == "/run/x/conf/pipewire"
    assert env["PATH"] == "/usr/bin"


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s

    def flush(self):
        pass


async def test_wireplumbers_lines_pass_on_and_the_hooks_word_is_heard():
    """ADR-0190 B19: the relink hook's line asks for the output."""
    s = sound.Sound()
    heard = []
    s.on_no_start = lambda: heard.append(1)
    stream = asyncio.StreamReader(limit=128)
    lines = [b"I 18:01:00.1 wp-core: something else\n",
             b"N 18:01:37.3 s-gexis ../relink-sink.lua:69:chunk: the sink could not start; its stream to be linked again\n",
             b"x" * 200 + b"\n",
             b"N 18:01:37.8 s-gexis ../relink-sink.lua:46:chunk: the sink could not start; its stream linked again (1)\n"]
    for line in lines:
        stream.feed_data(line)
    stream.feed_eof()
    out = Out()
    await s.read_log(stream, out)
    assert len(heard) == 2
    assert out.text.startswith(lines[0].decode()) and "linked again (1)" in out.text


async def test_a_failing_listener_does_not_stop_the_reading():
    s = sound.Sound()

    def broken():
        raise RuntimeError("no")
    s.on_no_start = broken
    stream = asyncio.StreamReader()
    stream.feed_data(b"the sink could not start\nlast\n")
    stream.feed_eof()
    out = Out()
    await s.read_log(stream, out)
    assert out.text.endswith("last\n")


def test_the_hook_says_the_sinks_failed_start_in_the_words_read_here():
    hook = (sound.CONF / "relink-sink.lua").read_text()
    assert hook.count(sound.NO_START) >= 2
