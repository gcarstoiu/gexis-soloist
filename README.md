# Spotify Soloist for Gexis Player

Spotify's own Spotify Connect receiver, as a [Gexis Player](https://github.com/gcarstoiu/gexis-player)
plugin. With it on, the player appears in the Spotify app under its own name
and plays what you choose there, lossless where your account and country
have it.

**Why it exists.** Spotify has started refusing, account by account, the key
that independent Spotify Connect receivers need to play each track. The
player's own Spotify receiver (go-librespot) is one of them: a refused
account connects, then skips every track. This comes from Spotify, and no
update to the player can change it. Spotify Soloist is Spotify's own
receiver for devices like this one. Whether it plays an account Spotify
refuses on the player's own receiver has not been shown yet.

## What you need

- A Spotify **Premium** account.
- A **key** of your own from Spotify: sign in at
  [developer.spotify.com/dashboard/soloist](https://developer.spotify.com/dashboard/soloist)
  with that account and generate an API key. Spotify asks everyone for their
  own key and not to share it.

## Using it

1. In the player's **Settings → Plugins → Add plugins**, add *Spotify Soloist*.
2. Paste your key into **Spotify key** under Sources.
3. Switch the plugin on. The player downloads Spotify Soloist from Spotify
   (about 13 MB) and starts it.
4. In the Spotify app, choose the player from the device list.

While the plugin is on, the player's own Spotify receiver is off, so the
Spotify app shows the player once. Switching the plugin off brings the
player's own receiver back as it was.

- **Volume**: the Spotify app's slider moves the player's volume; the music
  itself reaches the player untouched.
- **Normalisation** (Spotify's loudness levelling) is off, so tracks play as
  they were mastered.
- **The key row** says whether Spotify accepted the key, once a phone has
  connected. Spotify only judges it then.
- **Send crash reports to Spotify** is off as it comes. Spotify Soloist's
  crash reports hold a copy of its memory, which may include your sign-in
  and what was playing; off, none are written or sent.

## How it works

- **Spotify Soloist itself is not in this package.** Spotify publishes its
  builds at one address several times a week, and each stops working 90
  days after it was built. The plugin downloads the newest when it starts
  with none, checks once a day for a newer one and moves to it while nothing
  plays, keeping the one before to fall back on.
- Spotify Soloist plays only through a sound server, which the player does
  not have. The package carries **PipeWire and WirePlumber** (built by
  `bundle-pipewire.sh` from pinned Raspberry Pi OS and Debian packages) and
  runs them for this plugin alone, with one output: the player's own, so
  room correction, the equaliser and groups apply as to every source.
- It runs in the player's plugin sandbox. The player announces it on the
  network (a plugin cannot answer mDNS itself).

Background: Gexis Player's ADR-0190 and Finding 161.

## Building

```sh
./bundle-pipewire.sh   # PipeWire from pipewire.pin, checked against its checksums
./package.sh           # dist/soloist-<version>.tar.gz
python -m pytest       # the tests
```

Two variables for tests on a player, set by hand in the plugin's unit and
never settings: `SOLOIST_OUTPUT` sends the sound to another ALSA device (a
loopback, so nothing is heard), and `SOLOIST_TEST_HELD_KEY=1` runs on a key
Spotify Soloist already holds in the plugin's folder when the *Spotify key*
row is empty.

Licence: GPL-3.0-or-later. Third-party parts: `THIRD-PARTY.md`.
