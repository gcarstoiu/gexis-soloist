#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Build dist/soloist-<version>.tar.gz with plugin.json at its top level: the
# adapter's code, its run script, the PipeWire it carries (pw/, from
# bundle-pipewire.sh), its configuration and its mark. Spotify Soloist itself
# is downloaded on the player from Spotify. The same files give the same
# bytes, so a listed archive's sha256 can be checked against its tag.
set -eu
cd "$(dirname "$0")"
[ -x pw/bin/pipewire ] || ./bundle-pipewire.sh
mkdir -p dist
version=$(python3 -c 'import json; print(json.load(open("plugin.json"))["version"])')
grep -q "^version = \"$version\"" pyproject.toml || { echo "ERROR: pyproject.toml is not $version" >&2; exit 1; }
find pw -type l | grep -q . && { echo "ERROR: pw/ holds links" >&2; exit 1; }
out="dist/soloist-$version.tar.gz"
files=$( (git ls-files plugin.json run mark.png LICENSE THIRD-PARTY.md 'conf/*' 'src/gexis_soloist/*.py'; find pw -type f) | sort)
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --mode=u+w,go-w \
	-cf - $files | gzip -n -9 > "$out"
echo "$out $(stat -c %s "$out") bytes, sha256 $(sha256sum "$out" | cut -d' ' -f1)"
