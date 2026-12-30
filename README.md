# DECT plays Pokémon

Pokémon FireRed on a beamer, played by calling a phone number. See
[requirements.md](requirements.md) for the plan. This repository contains the
client (emulator, window and the phone line) and the server that keeps its
snapshots.

## Setup

Needs `git`, `cmake`, a C compiler, the Python headers (`python3-dev`), the
OpenSSL headers (`libssl-dev`) and [uv](https://docs.astral.sh/uv/).

```sh
uv sync                       # Python dependencies into .venv
./scripts/build_mgba.sh       # mGBA 0.10.5 + its Python bindings into vendor/
./scripts/build_baresip.sh    # the SIP client baresip 4.13.0 into vendor/ (only for the phone)
```

Put the ROM (US FireRed 1.0 or 1.1, game code `BPRE`) at `pokemon-firered.gba`. ROMs
and everything under `data/` are git-ignored.

## Run

```sh
uv run python -m dpp                  # 1280x720 window
uv run python -m dpp --fullscreen     # beamer
uv run python -m dpp --state FILE     # start from a state file
uv run --extra server pytest
```

| Key | Action |
|---|---|
| `1`–`9` | the phone keys (stand-ins for callers' keys) |
| `Esc` | quit |

The client keeps nothing but the game's own cartridge save
(`data/firered.sav`) on disk. Progress is kept by the [server](#server); a
state downloaded from its page can be loaded with `--state`.

## Phone

```sh
export DPP_SIP_ACCOUNT='<sip:7653@sip.example.org>;auth_pass=SECRET'
uv run python -m dpp --state data/start.state.z
```

With a SIP account (`--sip-account` or, to keep the password out of the
process list, `DPP_SIP_ACCOUNT`), the client starts
`vendor/baresip-build/baresip`, which registers the account and answers every
call at once. Each key a caller presses is queued like the keyboard's: `2` `4`
`6` `8` move, `5` is A, `1` is B, `7` SELECT, `9` START. Any number of callers
can play at the same time (up to 16 calls). A call that has received no audio
for a minute is hung up: phones send audio all the time, so that is one whose
phone vanished without hanging up. The account is a line of baresip's
`accounts` file: the SIP address in `<>`, then `;`-separated parameters such as
`auth_user=`, `auth_pass=`, `outbound="sip:proxy;transport=tcp"` or
`regint=0` (do not register); `answermode=auto` is always added.

For SIP over TLS, put `transport=tls` inside the `<>`, with the port if the
server's DNS does not announce it:
`'<sip:7653@sip.example.org:5061;transport=tls>;auth_pass=SECRET'`. Note that
the server's certificate is not verified yet: baresip only checks it when it is
given CA certificates, which dpp does not do so far. The audio, and with it the
keys sent as telephone-events, stays unencrypted (no SRTP).

baresip's configuration is written to `data/baresip/` at every start. Its
output, and a line for every call that connects or ends, go to the client's
console; the keys callers press are not logged (`patches/baresip-*.patch`). `--sip-listen ADDR:PORT` sets where baresip listens for SIP,
`--net-interface NAME|IP` the network interface it uses. If baresip exits, it
is restarted after 5 seconds; if the client dies, baresip goes with it.

`uv run python -m dpp.phone` runs only the phone part and prints what happens
on the line: calls connecting and hanging up, and the keys callers press. `tests/test_phone.py` checks the whole path with a second
baresip that calls the first one over the loopback interface and presses keys.

Keys are expected as RFC 2833 telephone-events or SIP INFO, which is how phone
networks normally send them; tones that are only audible in the audio are not
recognised.

Callers hear the game. The client sends its sound to `baresip-modules/gameaudio`,
a small baresip module of ours built into the binary, which plays it into every
call at once. It buffers each call by itself: if the game and the phone line
drift apart, a call drops a few samples or briefly goes silent instead of
falling behind. The phone line is G.711, so the music sounds like it does on
any telephone.

## Skipping the intro

```sh
uv run python -m dpp.start_state --name RED --rival GREEN   # writes data/start.state.z
uv run python -m dpp --state data/start.state.z
```

`dpp.start_state` plays a new game with scripted inputs up to Oak's lab, where
the three starters wait on the table, and saves that state. Names are 1 to 7
letters A–Z. The same names always give the same state.

Loading any state also replaces the cartridge save (`data/firered.sav`) with
the one stored in the state.

## Server

The server keeps the game safe off the client machine: it stores snapshots
and the button presses between them in an SQLite database, and decides what a
starting client continues from.

```sh
uv sync --extra server
DPP_PASSWORD=... uv run python -m dpp.server                  # http://127.0.0.1:8000
uv run python -m dpp --server http://127.0.0.1:8000
```

1. The client registers and shows `WAITING FOR ADMIN` with a 4-digit code.
2. On the server's web page (any user name, the password from `DPP_PASSWORD`)
   the client appears with the same code. Choose what it continues from, by
   default the most recent snapshot, and accept it.
3. The client loads that state and plays. Every 10 minutes
   (`--upload-interval`, in minutes) and when it quits, it uploads a snapshot
   with metadata and the button presses since the previous upload. If the
   server is unreachable the uploads wait and are retried.

The uploads also carry the calls: the database records every caller by SIP
URI, every call with its start, end and hang-up reason, and every key pressed,
including keys with no button (`3`, `*`, `#`) and presses refused because the
queue was full. Each button change in the inputs names the press it plays, so
it can be traced to a call and its caller; keys pressed on the client's
keyboard are presses without a call. A call whose end never reached the server,
for example because the client crashed, is ended as `lost` with the time of the
last thing heard from it when a client uploads again.

When uploads are in trouble, a small dot appears in the top right corner of
the phone number panel: yellow while the server cannot be reached (the client
keeps retrying and catches up), red when the server refused an upload, for
example because another client was accepted. The reason is printed on the
client's console. The game itself is not interrupted.

The page shows each snapshot's party as the game's own icons, which the
server reads from the ROM (`--rom`, by default `pokemon-firered.gba` in the
directory it is started from). Without a ROM it lists names and levels.

A client has to be accepted every time it starts. Only one client is accepted
at a time; accepting another one stops the previous one from uploading.
Instead of a snapshot, the admin can choose a new game: the client then powers
on with an empty save (the save on its disk is kept as `data/firered.sav.bak`).
With an empty database that is the only choice. `--state` only counts when
playing without a server.

To skip the waiting, give the server a client key (`DPP_CLIENT_KEY`, or a file
named in `DPP_CLIENT_KEY_FILE`) and the client the same one (`DPP_CLIENT_KEY`,
or `--client-key`). A client that registers with it is accepted at once, as if
the admin had accepted it with the default choice: the most recent snapshot, or
a new game if there is none. The admin page marks it "accepted with the client
key". A client with a wrong key, or none, waits for the admin as before. Anyone
who has the key can take over the game, so keep it like a password; every Pi
card holds it in `dpp.env`.

The page is also how you roll back: restart the client and pick an older
snapshot when accepting it.

The server listens on localhost unless told otherwise (`--host 0.0.0.0`). The
password travels as HTTP Basic auth, so across a network put the server behind
a reverse proxy that does TLS and give the client the `https://` URL.

### On its own machine

`scripts/setup_server.sh` sets the server up on a Debian trixie machine: as a
systemd service (`dpp-server`) under an unprivileged user, with Caddy in front
for HTTPS. Caddy gets the certificate from Let's Encrypt and renews it, so the
domain must point at the machine and ports 80 and 443 must be reachable. As
root on the server:

```sh
git clone https://github.com/threefx/dect-plays-pokemon.git /srv/dect-plays-pokemon
/srv/dect-plays-pokemon/scripts/setup_server.sh --domain dpp.example.org --email you@example.org
```

For Pokémon icons on the admin page, copy the ROM into the clone first
(`scp pokemon-firered.gba root@server:/srv/dect-plays-pokemon/`); git ignores it.

The first run makes up an admin password and prints it; `--new-password`
asks for one instead (over SSH, use `ssh -t` so it can ask). The code goes to
`/opt/dpp-server`, the database to `/var/lib/dpp-server` and the password to
`/etc/dpp-server/password`. `--new-client-key` makes a client key and prints it;
it is kept in `/etc/dpp-server/client-key` (delete that file and run the script
again to turn it off).

To update, press "Check for updates" at the bottom of the admin page, or run
the script with `--pull`. Either way it pulls the latest commit, installs it and
restarts the server, remembering its options and keeping the database and
password. The admin page shows the running commit and how the last update went,
with a link to its log.

```sh
ssh root@server /srv/dect-plays-pokemon/scripts/setup_server.sh --pull
```

The server itself runs without privileges, so the button only leaves a file,
`update-requested`, in `/var/lib/dpp-server`; a systemd path unit notices it and
runs the update as root (`dpp-server-update.service`, logging to `update.log`
there).

Logs: `journalctl -u dpp-server`, `journalctl -u caddy`.

## Statistics

`dpp.stats` turns a copy of the server's database into one HTML report: the
headline numbers (calls, unique callers, call times, button presses, crashes),
then interactive charts: calls and button presses per hour as grids of days by
hours, the most callers on the line per hour, call lengths, presses per call,
repeat callers, the keys pressed and the badges won. Every
chart has a table view; the file needs no network and names no callers.

```sh
# on the server: a consistent copy while it runs
python3 -c "import sqlite3; sqlite3.connect('/var/lib/dpp-server/server.sqlite3').backup(sqlite3.connect('/root/stats.sqlite3'))"
# anywhere with this repository
uv run python -m dpp.stats stats.sqlite3 -o report.html --timezone Europe/Berlin
```

A caller is the part of the SIP URI before the `@`, so the same number through
different servers counts once. Call times count the calls that ended (a lost
call ends with the last thing heard from it). Button presses are the keys that
reached the game; keys without a button and refused presses are counted apart,
the client's keyboard not at all. A crash is a gap of more than a minute over
the upload interval between two snapshots, by the time the client made them
(`--upload-interval`, 10 minutes by default); a deliberate stop leaves the same
gap.

Where the player was comes from a replay (see below): `dpp.replay --positions
positions.json` records it once a second of play, and `dpp.stats --positions
positions.json` adds a part to the report: the time spent in each place the
game names (PALLET TOWN, ROUTE 1 ...; indoors and outdoors), the journey through
them, the steps walked per hour, and the tiles stood on in the most visited
outdoor maps. The place names come from the ROM, found by searching it, so
either revision of the game works.

## Replay and time-lapse

`dpp.replay` replays the game from the button presses in a copy of the server's
database (with the ROM) and turns it into a time-lapse:

```sh
uv run python -m dpp.replay stats.sqlite3 --mp4 timelapse.mp4               # 3 minutes at 30 fps
uv run python -m dpp.replay stats.sqlite3 --gif highlights.gif --length 15 --scale 2
```

It follows the snapshots from the most recent one back to where the game began
(left-behind branches of a rollback are not part of it) and replays each
stretch from the state it started in, the first from power-on, as a new game
starts; `--start-state` gives the state file if the game began from one. Every
stretch is checked against the snapshot it leads to; one that comes out
different is reported, and the replay goes on from the stored snapshot. The
stretches are replayed in parallel, about 5,000 frames a second on four cores.
The time-lapse spends its time on play: a stretch of 30 seconds or more
without a button press (`--idle-after`), such as a night, is fast-forwarded
through in at most a second (`--idle-seconds`), dimmed, with ▶▶. `--length` and `--fps` decide how many frames the play
gets (or `--every`), `--scale` how much the picture is enlarged. `--mp4` and `--gif` need `ffmpeg`;
`--png DIR` and `--raw FILE` write the frames for other tools. `--positions
FILE` records where the player was for the statistics, alone or together with a
video, so one replay does both:

```sh
uv run python -m dpp.replay stats.sqlite3 --mp4 timelapse.mp4 --positions positions.json
uv run python -m dpp.stats stats.sqlite3 --positions positions.json -o report.html --timezone Europe/Berlin
```

## Raspberry Pi image

```sh
./scripts/make_pi_image.sh --server https://dpp.example.org --ssh-key ~/.ssh/id_ed25519.pub
```

writes `dpp-client.img`: Raspberry Pi OS Lite (64-bit, for a Pi 4 or 5) with
this repository, mGBA, baresip, the ROM and `data/start.state.z` (if it exists)
installed. Flash it to an SD card; the Pi then boots straight into the client,
full screen, and brings it back whenever it exits. Run the script with
`--help` for all options.

On Debian it needs `qemu-user-static` (ARM emulation, for the image's own
programs), `crossbuild-essential-arm64` (the ARM cross-compiler), `cmake`,
`git` and `parted`, and asks for root with `sudo` to mount the image; the
mounts live in a mount namespace of their own and go away with the build. The
base image is downloaded once into `vendor/pi/`. Packages are installed inside
the image under emulation; mGBA and baresip are cross-compiled with the image
as the sysroot (`pi/cross-build.sh`), so a build takes a few minutes. What
only the build needs (compilers, headers, sources) is removed again, and the
image is shrunk to what it holds; the Pi grows it to the card's size on first
boot. At the end the script runs the client inside the finished image and saves
what it drew as `vendor/pi/smoke-test.png`.

On the Pi:

- The client runs as the unprivileged user `dpp`, with the code in `/opt/dpp`
  and the cartridge save in `/var/lib/dpp`. Its output is in the journal:
  `journalctl -t dpp-client`.
- Server, upload interval, phone number, client name and SIP account
  (`DPP_SIP_ACCOUNT`, set with `--sip-account`; empty means no phone) are in
  `dpp.env` on the card's boot partition (`/boot/firmware/dpp.env` on the Pi). It can be
  edited on any computer the card is plugged into and is read at every start
  of the client.
- With `--ssh-key`, root can log in over SSH with that key and nothing else:
  `ssh root@NAME.local`. Without it nobody can log in, over SSH or at the console: every password is locked.
- The network is whatever Raspberry Pi OS does by default: DHCP on Ethernet.

## Code

| File | What it does |
|---|---|
| `dpp/emulator.py` | One GBA: step a frame with a key mask, read memory, save and load state |
| `dpp/input.py` | Buttons, the phone-key bindings, and the press queue that keyboard and phone feed |
| `dpp/phone.py` | Runs baresip, answers calls, turns callers' keys into presses |
| `dpp/firered.py` | Reads badges and party out of the game's RAM, and badge and Pokémon icons out of the ROM |
| `dpp/gui.py` | The window: game screen, phone number, key bindings, party, badges |
| `dpp/start_state.py` | Generates the state the event starts from |
| `dpp/sync.py` | Client side of the server protocol: approval, input log, uploads |
| `dpp/server/` | The server: client API, admin page, database |
| `patches/` | Changes applied to the mGBA source before building |
| `scripts/build_baresip.sh` | Builds baresip and libre into `vendor/` |
| `scripts/make_pi_image.sh`, `pi/` | Builds the Raspberry Pi SD card image |

Sending input from Python:

```python
from dpp.input import Button, InputQueue

inputs = InputQueue()          # thread-safe
inputs.press_phone_key("5")    # or inputs.press(Button.A)
```

The emulator is deterministic: a snapshot plus the key mask of every frame
after it reproduces the same game state (`tests/test_emulator.py`).

The font is [Press Start 2P](https://fonts.google.com/specimen/Press+Start+2P),
SIL Open Font License (`dpp/assets/PressStart2P-OFL.txt`).
