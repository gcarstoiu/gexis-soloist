# The private PipeWire's configuration.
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
