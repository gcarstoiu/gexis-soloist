#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Build pw/ - PipeWire and WirePlumber from the .debs pipewire.pin names,
# checked against its checksums - for package.sh. Only what a private
# PipeWire with one ALSA sink needs is kept; licences go with it.
# Downloads are cached in $GEXIS_DEB_CACHE (or .debs/).
set -eu
cd "$(dirname "$0")"
cache=${GEXIS_DEB_CACHE:-.debs}/soloist
mkdir -p "$cache"
rm -rf pw build/pw-root
mkdir -p build/pw-root pw
grep -vE '^\s*(#|$)' pipewire.pin | while read -r url sum; do
	file=$(basename "$url" | sed 's/%2b/+/g')
	[ -f "$cache/$file" ] || curl -fsSL -o "$cache/$file.part" "$url" && { [ -f "$cache/$file" ] || mv "$cache/$file.part" "$cache/$file"; }
	algo=${sum%%:*}; want=${sum#*:}
	case $algo in SHA256) got=$(sha256sum "$cache/$file" | cut -d' ' -f1);; SHA512) got=$(sha512sum "$cache/$file" | cut -d' ' -f1);; *) echo "unknown $algo" >&2; exit 1;; esac
	[ "$got" = "$want" ] || { echo "ERROR: $file does not match its pin" >&2; exit 1; }
	deb=$(readlink -f "$cache/$file"); work=$(mktemp -d)
	(cd "$work" && ar x "$deb")
	tar -xf "$(ls "$work"/data.tar.*)" -C build/pw-root; rm -rf "$work"
done
r=build/pw-root; lib=$r/usr/lib/aarch64-linux-gnu
mkdir -p pw/bin pw/lib/spa-0.2 pw/lib/pipewire-0.3 pw/lib/wireplumber-0.5 pw/share pw/licenses
cp -a $r/usr/bin/pipewire $r/usr/bin/wireplumber pw/bin/
cp -L $lib/libpipewire-0.3.so.0 $lib/libwireplumber-0.5.so.0 $lib/liblua5.4.so.0 pw/lib/
for m in alsa audioconvert audiomixer control support; do cp -a $lib/spa-0.2/$m pw/lib/spa-0.2/; done
for m in protocol-native client-node client-device adapter metadata spa-node-factory spa-device-factory link-factory access session-manager; do
	cp -a $lib/pipewire-0.3/libpipewire-module-$m.so pw/lib/pipewire-0.3/; done
cp -a $lib/wireplumber-0.5/. pw/lib/wireplumber-0.5/
cp -a $r/usr/share/pipewire pw/share/; cp -a $r/usr/share/wireplumber pw/share/
for d in libpipewire-0.3-0t64 libwireplumber-0.5-0 liblua5.4-0; do
	[ -f $r/usr/share/doc/$d/copyright ] && cp $r/usr/share/doc/$d/copyright pw/licenses/$d.copyright; done
find pw -type f | wc -l | xargs echo "pw/: files"
du -sh pw | cut -f1 | xargs echo "pw/: size"
