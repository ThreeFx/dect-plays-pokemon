#!/usr/bin/env bash
# Sets up the server on a Debian trixie machine, from a clone of this repository
# on it: a systemd service running as an unprivileged user, with Caddy in front
# for HTTPS (a Let's Encrypt certificate, fetched and renewed by Caddy).
#
#   git clone https://github.com/threefx/dect-plays-pokemon.git /srv/dect-plays-pokemon
#   /srv/dect-plays-pokemon/scripts/setup_server.sh --domain dpp.example.org
#
# The domain must already point at this machine, and ports 80 and 443 must be
# reachable from the internet for the certificate. To update the server, run it
# again with --pull (or use the button on the admin page, which does the same): it
# remembers its options, and keeps the database and password.
set -euo pipefail

UV_VERSION=0.11.28   # the same as the Pi image (pi/provision.sh)
USER_NAME=dpp
CODE=/opt/dpp-server
CONFIG=/etc/dpp-server
STATE=/var/lib/dpp-server   # created by systemd (StateDirectory=)
UNIT=/etc/systemd/system/dpp-server.service
UPDATE_UNIT=/etc/systemd/system/dpp-server-update.service
UPDATE_PATH_UNIT=/etc/systemd/system/dpp-server-update.path
CADDYFILE=/etc/caddy/Caddyfile
SETTINGS=$CONFIG/setup.conf   # the options of the last run
MARKER="# Written by dect-plays-pokemon's scripts/setup_server.sh"

root=$(cd "$(dirname "$0")/.." && pwd)
domain=
email=
rom=$root/pokemon-firered.gba
port=8000
new_password=false
new_client_key=false
pull=false
if [ -f "$SETTINGS" ]; then
    . "$SETTINGS"
fi

usage() {
    cat <<USAGE
Usage: sudo $0 --domain DOMAIN [options]
  --domain DOMAIN   public name of this machine, for the HTTPS certificate
                    (needed the first time; later runs reuse the options of the last one)
  --email EMAIL     address Let's Encrypt may send certificate notices to (default: none; '' clears it)
  --rom FILE        the game ROM, for Pokémon icons on the admin page
                    (default: pokemon-firered.gba in the repository, if it exists)
  --port PORT       local port the server listens on behind Caddy (default: $port)
  --new-password    ask for a new admin password (the first run makes up one if not given)
  --new-client-key  make a new client key (and print it): clients that register with it are
                    accepted without the admin. Delete $CONFIG/client-key and run this again to stop that.
  --pull            update the repository with git pull first, then set up from it

Code goes to $CODE, the password to $CONFIG/password and the database to $STATE.
An existing $CADDYFILE not written by this script is kept as $CADDYFILE.orig.
USAGE
}

while [ $# -gt 0 ]; do
    case $1 in
        --domain) domain=$2; shift 2 ;;
        --email) email=$2; shift 2 ;;
        --rom) rom=$2; shift 2 ;;
        --port) port=$2; shift 2 ;;
        --new-password) new_password=true; shift ;;
        --new-client-key) new_client_key=true; shift ;;
        --pull) pull=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[ -n "$domain" ] || { usage >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "Run this as root (sudo)." >&2; exit 1; }
[[ $port =~ ^[0-9]+$ ]] || { echo "--port needs a number." >&2; exit 2; }
# The last line says how it went; the admin page reads it from the update log.
trap 'status=$?; if [ $status = 0 ]; then echo "== Done"; else echo "== Failed (exit $status)"; fi' EXIT
if $pull; then
    echo "== Updating $root"
    git -C "$root" pull --ff-only
    # Run the script as just pulled, not this old copy of it.
    args=(--domain "$domain" --email "$email" --rom "$rom" --port "$port")
    $new_password && args+=(--new-password)
    $new_client_key && args+=(--new-client-key)
    trap - EXIT   # the new copy reports instead
    exec "$root/scripts/setup_server.sh" "${args[@]}"
fi
if $new_password && [ ! -t 0 ]; then
    echo "--new-password asks for the password, so it needs a terminal (with SSH: ssh -t)." >&2
    exit 2
fi
. /etc/os-release
[ "${VERSION_CODENAME:-}" = trixie ] || echo "Warning: written for Debian trixie, this is ${PRETTY_NAME:-unknown}." >&2

install -d -m 700 "$CONFIG"
printf 'domain=%q\nemail=%q\nport=%q\n' "$domain" "$email" "$port" > "$SETTINGS"

echo "== Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends python3 python3-venv caddy curl ca-certificates >/dev/null

echo "== Installing the server to $CODE"
id "$USER_NAME" >/dev/null 2>&1 ||
    useradd --system --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin "$USER_NAME"
if [ ! -x /opt/uv/bin/uv ] || [ "$(/opt/uv/bin/uv --version | cut -d' ' -f2)" != "$UV_VERSION" ]; then
    python3 -m venv /opt/uv
    /opt/uv/bin/pip install --quiet "uv==$UV_VERSION"
fi
install -d -m 755 "$CODE"
rm -rf "$CODE/dpp"
cp -r "$root/dpp" "$root/pyproject.toml" "$root/uv.lock" "$CODE/"
find "$CODE/dpp" -name __pycache__ -prune -exec rm -rf {} +
if [ -f "$rom" ]; then
    install -m 644 "$rom" "$CODE/pokemon-firered.gba"
elif [ ! -f "$CODE/pokemon-firered.gba" ]; then
    echo "No ROM at $rom: the admin page will show party names instead of icons."
fi
cache=$(mktemp -d)
# The server needs only Flask and Waitress; the client's packages stay out.
(cd "$CODE" && UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR=$cache UV_LINK_MODE=copy /opt/uv/bin/uv sync \
    --frozen --quiet --python /usr/bin/python3 --no-dev --extra server \
    --no-install-package pygame-ce --no-install-package cffi --no-install-package cached-property)
rm -rf "$cache"
"$CODE/.venv/bin/python" -m compileall -q "$CODE/dpp"   # the service may not write there
# The admin page shows which commit runs: short hash and commit time.
if git -C "$root" rev-parse --git-dir >/dev/null 2>&1; then
    git -C "$root" log -1 --format='%h %ct' > "$CODE/VERSION"
    echo "Version $(git -C "$root" log -1 --format='%h, committed %cr')"
else
    rm -f "$CODE/VERSION"
fi

echo "== Admin password"
if $new_password; then
    read -rsp "New admin password: " password; echo
    read -rsp "Again: " again; echo
    [ "$password" = "$again" ] || { echo "The passwords differ." >&2; exit 1; }
    [ -n "$password" ] || { echo "The password must not be empty." >&2; exit 1; }
    (umask 077 && printf '%s\n' "$password" > "$CONFIG/password")
    echo "Saved."
elif [ ! -s "$CONFIG/password" ]; then
    password=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
    (umask 077 && printf '%s\n' "$password" > "$CONFIG/password")
    echo "Made up a password; it is in $CONFIG/password (readable by root only): $password"
else
    echo "Kept the one in $CONFIG/password (--new-password changes it)."
fi

echo "== Client key"
if $new_client_key; then
    key=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
    (umask 077 && printf '%s\n' "$key" > "$CONFIG/client-key")
    echo "Made a new one; clients that register with it are accepted without the admin: $key"
    echo "Give it to the clients as DPP_CLIENT_KEY (scripts/make_pi_image.sh --client-key)."
elif [ -s "$CONFIG/client-key" ]; then
    echo "Kept the one in $CONFIG/client-key (--new-client-key replaces it)."
else
    echo "None: every client waits for the admin (--new-client-key makes one)."
fi
client_key_lines=
if [ -s "$CONFIG/client-key" ]; then
    client_key_lines="LoadCredential=client-key:$CONFIG/client-key
Environment=DPP_CLIENT_KEY_FILE=%d/client-key"
fi

echo "== Setting up the service"
cat > "$UNIT" <<UNIT
$MARKER
[Unit]
Description=DECT plays Pokémon server
After=network.target

[Service]
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory=$CODE
ExecStart=$CODE/.venv/bin/python -m dpp.server --database $STATE/server.sqlite3 --rom $CODE/pokemon-firered.gba --host 127.0.0.1 --port $port --update-dir $STATE
# The password reaches the service as a credential: a file only it can read, not an environment variable.
LoadCredential=password:$CONFIG/password
Environment=DPP_PASSWORD_FILE=%d/password PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
$client_key_lines
StateDirectory=dpp-server
StateDirectoryMode=0750
UMask=0027
Restart=on-failure
RestartSec=5

# It only serves HTTP on localhost and writes its database.
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service

[Install]
WantedBy=multi-user.target
UNIT
# The admin page asks for an update by creating update-requested in the state directory: the service
# itself may not do anything as root, so this path unit notices the file and runs the update as root.
cat > "$UPDATE_PATH_UNIT" <<UNIT
$MARKER
[Unit]
Description=Watch for update requests from the DECT plays Pokémon admin page

[Path]
PathExists=$STATE/update-requested
Unit=dpp-server-update.service

[Install]
WantedBy=multi-user.target
UNIT
cat > "$UPDATE_UNIT" <<UNIT
$MARKER
[Unit]
Description=Update the DECT plays Pokémon server from git

[Service]
Type=oneshot
ExecStartPre=/bin/rm -f $STATE/update-requested
ExecStart=$root/scripts/setup_server.sh --pull
StandardOutput=truncate:$STATE/update.log
StandardError=inherit
UNIT
systemctl daemon-reload
systemctl enable --quiet dpp-server dpp-server-update.path
systemctl restart dpp-server
systemctl start dpp-server-update.path

echo "== Setting up Caddy for https://$domain"
if [ -f "$CADDYFILE" ] && ! grep -qF "$MARKER" "$CADDYFILE"; then
    [ -f "$CADDYFILE.orig" ] || mv "$CADDYFILE" "$CADDYFILE.orig"
    echo "Kept the previous Caddyfile as $CADDYFILE.orig."
fi
{
    echo "$MARKER"
    if [ -n "$email" ]; then
        printf '{\n\temail %s\n}\n\n' "$email"
    fi
    printf '%s {\n\treverse_proxy 127.0.0.1:%s\n}\n' "$domain" "$port"
} > "$CADDYFILE"
caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1 ||
    { caddy validate --config "$CADDYFILE" --adapter caddyfile; exit 1; }
systemctl enable --quiet caddy
systemctl reload-or-restart caddy

echo "== Checking"
# Without the password the admin page answers 401: the server is up.
for _ in $(seq 30); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/" || true)
    [ "$code" = 401 ] && break
    sleep 1
done
if [ "$code" != 401 ]; then
    echo "The server does not answer on port $port. See: journalctl -u dpp-server" >&2
    exit 1
fi
echo "The server runs."
for _ in $(seq 60); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "https://$domain/" || true)
    [ "$code" = 401 ] && break
    sleep 2
done
if [ "$code" = 401 ]; then
    echo "https://$domain works. Log in with any user name and the admin password."
else
    echo "https://$domain does not answer yet. Check that the name points here and that ports 80 and 443" \
         "are open, then see: journalctl -u caddy" >&2
fi
echo "Clients connect with: --server https://$domain"
