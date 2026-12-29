"""The server: stores the snapshots and inputs a client uploads, and lets an admin approve clients.

Two kinds of callers:
  * the admin, in a browser, authenticated with the server password (HTTP Basic);
  * game clients, which register themselves, wait until the admin accepts them
    and from then on authenticate with the token they got at registration.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import struct
import subprocess
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, url_for

from ..firered import MON_ICON_SIZE, Rom, read_mon_icon

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_PENDING_CLIENTS = 20  # registration needs no password, so bound what strangers can queue up
SNAPSHOTS_SHOWN = 50
CALLERS_SHOWN = 20  # the most recent ones
# Phones on the event's DECT network call as sip:<number>@<one of these>; the admin page shows just the number.
DECT_HOSTS = ("94.45.243.200", "voip.eventphone.de", "[2001:67c:20a1:2243:c70:6fff:fe63:1012]")
# The admin page's call statistics cover one of these: name -> (label, how far back).
STATS_WINDOWS = {"all": ("All time", None), "day": ("Last 24 hours", timedelta(days=1)), "hour": ("Last hour", timedelta(hours=1))}

_DECT_URI = re.compile(rf"sip:([^@;:]+)@(?:{'|'.join(map(re.escape, DECT_HOSTS))})(?::\d+)?(?:;.*)?", re.IGNORECASE)
_ID = re.compile(r"[0-9a-f]{32}")  # snapshot, call and event ids, chosen by the client
_KEYS = set("0123456789*#ABCD")
_OUTCOMES = {"queued", "unbound", "refused"}

# Each step brings the database from the version before it (PRAGMA user_version) to the next.
_MIGRATIONS = [
    """
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    code TEXT NOT NULL,                 -- shown on the client's screen and in the admin page
    token_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending, accepted, rejected, replaced
    start_snapshot TEXT,                -- what the admin told this client to continue from
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,  -- arrival order
    id TEXT NOT NULL UNIQUE,                -- chosen by the client
    parent_id TEXT,                         -- the snapshot this one was played on from, if known
    client_id INTEGER NOT NULL REFERENCES clients (id),
    created_at TEXT NOT NULL,
    frame INTEGER NOT NULL,
    metadata TEXT NOT NULL,                 -- JSON
    state BLOB NOT NULL                     -- zlib-compressed emulator state
);
-- The key mask changes between a snapshot's parent and the snapshot itself.
CREATE TABLE IF NOT EXISTS inputs (
    snapshot_seq INTEGER NOT NULL REFERENCES snapshots (seq),
    frame INTEGER NOT NULL,
    keys INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS inputs_by_snapshot ON inputs (snapshot_seq);
""",
    """
CREATE TABLE callers (
    id INTEGER PRIMARY KEY,
    uri TEXT NOT NULL UNIQUE,           -- SIP URI as baresip reports it
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE calls (
    id TEXT PRIMARY KEY,                -- chosen by the client when the call connected
    client_id INTEGER NOT NULL REFERENCES clients (id),
    caller_id INTEGER NOT NULL REFERENCES callers (id),
    started_at TEXT NOT NULL,
    ended_at TEXT,                      -- NULL while connected
    end_reason TEXT                     -- baresip's reason, or 'lost' if the client went away during the call
);
-- What happened on the hotline: connected, hung_up and press. Times are the client's.
CREATE TABLE call_events (
    id TEXT PRIMARY KEY,                -- chosen by the client
    call_id TEXT REFERENCES calls (id), -- NULL for keys pressed on the client's keyboard
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    key TEXT,                           -- press: '0'-'9', '*', '#', 'A'-'D'
    outcome TEXT                        -- press: queued, unbound (no button) or refused (input queue full)
);
CREATE INDEX call_events_by_call ON call_events (call_id);
ALTER TABLE inputs ADD COLUMN event_id TEXT REFERENCES call_events (id);  -- the press this change plays
CREATE INDEX inputs_by_event ON inputs (event_id);
""",
    """
-- Where a client was when it registered.
ALTER TABLE clients ADD COLUMN address TEXT;    -- what it reported: its own address on the way to the server
ALTER TABLE clients ADD COLUMN seen_from TEXT;  -- where its registration came from, as the server saw it
""",
    """
ALTER TABLE clients ADD COLUMN accepted_by TEXT;  -- admin, or key: it registered with the client key
""",
]


def _now() -> str:
    return _time(datetime.now(timezone.utc))


def _time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")  # UTC


def _valid_event(event) -> bool:
    if not (isinstance(event, dict) and isinstance(event.get("id"), str) and _ID.fullmatch(event["id"])):
        return False
    call, at, kind = event.get("call"), event.get("at"), event.get("kind")
    if not (call is None or (isinstance(call, str) and _ID.fullmatch(call))):
        return False
    if not (type(at) in (int, float) and 0 <= at < 1e11):
        return False
    if kind == "connected":
        return call is not None and isinstance(event.get("uri"), str) and 1 <= len(event["uri"]) <= 256
    if kind == "hung_up":
        return call is not None and isinstance(event.get("reason"), str) and len(event["reason"]) <= 256
    return kind == "press" and event.get("key") in _KEYS and event.get("outcome") in _OUTCOMES


def _store_event(db: sqlite3.Connection, client_id: int, event: dict) -> None:
    at = _time(datetime.fromtimestamp(event["at"], timezone.utc))
    if event["kind"] == "connected":
        caller_id = db.execute(
            "INSERT INTO callers (uri, first_seen_at, last_seen_at) VALUES (?, ?, ?) "
            "ON CONFLICT (uri) DO UPDATE SET last_seen_at = MAX(last_seen_at, excluded.last_seen_at) RETURNING id",
            (event["uri"], at, at),
        ).fetchone()[0]
        db.execute(
            "INSERT OR IGNORE INTO calls (id, client_id, caller_id, started_at) VALUES (?, ?, ?, ?)",
            (event["call"], client_id, caller_id, at),
        )
    elif event["kind"] == "hung_up":
        db.execute(
            "UPDATE calls SET ended_at = ?, end_reason = ? WHERE id = ? AND ended_at IS NULL",
            (at, event["reason"], event["call"]),
        )
    db.execute(
        "INSERT INTO call_events (id, call_id, kind, at, key, outcome) VALUES (?, ?, ?, ?, ?, ?)",
        (event["id"], event["call"], event["kind"], at, event.get("key"), event.get("outcome")),
    )


def _close_lost_calls(db: sqlite3.Connection, open_calls: list[str]) -> None:
    """End the calls the database has as connected but the uploading client does not.

    Only one client plays at a time, so these are calls whose end never reached us, e.g. because
    their client crashed. They end with the last thing we know of them.
    """
    db.execute(
        """UPDATE calls SET end_reason = 'lost',
               ended_at = COALESCE((SELECT MAX(at) FROM call_events e WHERE e.call_id = calls.id), started_at)
           WHERE ended_at IS NULL AND id NOT IN (SELECT value FROM json_each(?))""",
        (json.dumps(open_calls),),
    )


def _call_stats(db: sqlite3.Connection, since: str) -> tuple[sqlite3.Row, list[sqlite3.Row]]:
    """Totals and the most recent callers, for calls started and keys pressed at or after since ("" for all time)."""
    duration = "(julianday(ended_at) - julianday(started_at)) * 86400"  # NULL while connected
    totals = db.execute(
        f"""SELECT COUNT(*) AS calls, COUNT(DISTINCT caller_id) AS callers,
                   AVG({duration}) AS average_seconds, MAX({duration}) AS longest_seconds,
                   COUNT(*) FILTER (WHERE end_reason = 'lost') AS lost,
                   (SELECT COUNT(*) FROM call_events WHERE kind = 'press' AND call_id IS NOT NULL AND at >= :since) AS presses,
                   (SELECT COUNT(*) FROM call_events WHERE outcome = 'refused' AND at >= :since) AS refused,
                   (SELECT COUNT(*) FROM calls WHERE ended_at IS NULL) AS ongoing
            FROM calls WHERE started_at >= :since""",
        {"since": since},
    ).fetchone()
    callers = db.execute(
        f"""WITH window_calls AS (
                SELECT caller_id, COUNT(*) AS calls, SUM({duration}) AS seconds
                FROM calls WHERE started_at >= :since GROUP BY caller_id
            ), ongoing AS (  -- started, and not ended as of the client's last upload
                SELECT DISTINCT caller_id FROM calls WHERE ended_at IS NULL
            ), window_presses AS (
                SELECT k.caller_id, COUNT(*) AS presses
                FROM call_events e JOIN calls k ON k.id = e.call_id
                WHERE e.kind = 'press' AND e.at >= :since GROUP BY k.caller_id
            )
            SELECT c.uri, COALESCE(w.calls, 0) AS calls, COALESCE(p.presses, 0) AS presses,
                   w.seconds, c.last_seen_at, o.caller_id IS NOT NULL AS on_the_line
            FROM callers c LEFT JOIN window_calls w ON w.caller_id = c.id LEFT JOIN window_presses p ON p.caller_id = c.id
                 LEFT JOIN ongoing o ON o.caller_id = c.id
            WHERE w.calls OR p.presses OR o.caller_id IS NOT NULL
            ORDER BY c.last_seen_at DESC, c.id DESC LIMIT :limit""",
        {"since": since, "limit": CALLERS_SHOWN},
    ).fetchall()
    return totals, callers


def _duration(seconds: float | None) -> str:
    """Seconds as "1h 3m 10s", "4m 0s" or "38s", from the largest unit there is; a dash for none."""
    if seconds is None:
        return "–"
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {seconds}s"
    return f"{minutes}m {seconds}s" if minutes else f"{seconds}s"


@dataclass(frozen=True)
class Version:
    commit: str  # short hash
    time: datetime  # commit time, UTC


def read_version(code: Path) -> Version | None:
    """The version of the code in this directory: the VERSION file setup_server.sh writes there, or else git."""
    try:
        line = (code / "VERSION").read_text()
    except OSError:
        try:
            line = subprocess.run(
                ["git", "-C", str(code), "log", "-1", "--format=%h %ct"], capture_output=True, text=True, timeout=5, check=True
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    try:
        commit, timestamp = line.split()
        return Version(commit, datetime.fromtimestamp(int(timestamp), timezone.utc))
    except ValueError:
        return None


def _ago(moment: datetime, now: datetime) -> str:
    """How long ago, roughly: "just now", "5 minutes ago", "3 days ago"; older than a month, the date."""
    seconds = (now - moment).total_seconds()
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            count = int(seconds // size)
            if unit == "day" and count > 30:
                return f"on {moment.day} {moment:%b %Y}"
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _caller_filter(uri: str) -> str:
    """A caller's SIP URI as the admin page shows it: just the number for the DECT network's phones."""
    match = _DECT_URI.fullmatch(uri)
    return match.group(1) if match else uri


def _ago_filter(stored: str) -> str:
    """A time as the database stores it (UTC, see _time), as how long ago it was."""
    moment = datetime.strptime(stored, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return _ago(moment, datetime.now(timezone.utc))


def _update_status(log: Path) -> tuple[str, datetime] | None:
    """How the last update went (running, done or failed) and when its log last changed; None if there was none."""
    try:
        text = log.read_text(errors="replace")
        changed = datetime.fromtimestamp(log.stat().st_mtime, timezone.utc)
    except OSError:
        return None
    last = text.rstrip().rpartition("\n")[2]
    return ("done" if last == "== Done" else "failed" if last.startswith("== Failed") else "running"), changed


def _ip(text) -> str | None:
    """text as an IP address in its usual form, or None if it is not one."""
    try:
        return str(ipaddress.ip_address(text.strip())) if isinstance(text, str) else None
    except ValueError:
        return None


def _seen_from() -> str | None:
    """Where the current request comes from. Behind a reverse proxy on this machine (Caddy, see
    scripts/setup_server.sh) that is localhost, and the proxy names the real sender last in X-Forwarded-For."""
    seen = _ip(request.remote_addr)
    forwarded = request.headers.get("X-Forwarded-For")
    if seen and ipaddress.ip_address(seen).is_loopback and forwarded:
        seen = _ip(forwarded.split(",")[-1]) or seen
    return seen


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _png(rgba: bytes, size: int) -> bytes:
    """Encode size x size RGBA pixels as a PNG file."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + rgba[y * size * 4 : (y + 1) * size * 4] for y in range(size))  # 0: row not filtered
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8 bits per channel, RGBA
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def create_app(
    database: str | Path,
    password: str,
    rom: str | Path | None = None,
    version: Version | None = None,
    update_dir: Path | None = None,
    client_key: str | None = None,
) -> Flask:
    """rom is the game ROM the admin page takes Pokémon icons from; without it the page shows names.

    A client that registers with client_key is accepted at once, continuing from the most recent snapshot
    (or with a new game, if there is none); any other client waits for the admin as usual.

    version is shown on the admin page. With update_dir, the admin page can ask for an update by creating
    update-requested there, and shows update.log from there; setup_server.sh sets up what does the update.
    """
    if not password:
        raise ValueError("the server needs a password")
    game = Rom(rom) if rom else None
    if game:
        read_mon_icon(game, 1)  # fails now, not on the first page view, if this is not a supported ROM
    icons: dict[int, bytes] = {}  # PNG by species
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    app.add_template_filter(_duration, "duration")
    app.add_template_filter(_ago_filter, "ago")
    app.add_template_filter(_caller_filter, "caller")

    def connect() -> sqlite3.Connection:
        connection = sqlite3.connect(database)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    connection = connect()
    try:
        schema_version = connection.execute("PRAGMA user_version").fetchone()[0]
        for number, step in enumerate(_MIGRATIONS[schema_version:], schema_version + 1):
            connection.executescript(f"BEGIN; {step} PRAGMA user_version = {number}; COMMIT;")
    finally:
        connection.close()

    @app.before_request
    def open_database() -> None:
        g.db = connect()

    @app.teardown_request
    def close_database(error) -> None:
        g.db.close()

    def admin(view):
        """Require the server password; for POSTs also that the request comes from our own pages."""

        @wraps(view)
        def wrapper(*args, **kwargs):
            auth = request.authorization
            given = auth.password if auth and auth.type == "basic" and auth.password else ""
            if not hmac.compare_digest(given.encode(), password.encode()):
                return Response("Password required.", 401, {"WWW-Authenticate": 'Basic realm="DECT plays Pokemon"'})
            # Browsers attach the password to cross-site form posts too, so refuse those.
            if request.method == "POST" and request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                abort(403)
            return view(*args, **kwargs)

        return wrapper

    def client(*, accepted: bool):
        """Require a registered client's token; with accepted=True the admin must have accepted it."""

        def decorator(view):
            @wraps(view)
            def wrapper(*args, **kwargs):
                scheme, _, token = request.headers.get("Authorization", "").partition(" ")
                row = g.db.execute("SELECT * FROM clients WHERE token_hash = ?", (_hash(token),)).fetchone()
                if scheme != "Bearer" or row is None:
                    abort(401)
                if accepted and row["status"] != "accepted":
                    abort(403)
                with g.db:
                    g.db.execute("UPDATE clients SET last_seen_at = ? WHERE id = ?", (_now(), row["id"]))
                g.client = row
                return view(*args, **kwargs)

            return wrapper

        return decorator

    def state_response(snapshot_id: str) -> Response:
        row = g.db.execute("SELECT state FROM snapshots WHERE id = ?", (snapshot_id,)).fetchone()
        if row is None:
            abort(404)
        return Response(row["state"], mimetype="application/octet-stream")

    # ---- admin pages -------------------------------------------------------

    def clients() -> dict:
        """What the waiting and playing clients part of the admin page (_clients.html) shows."""
        return {
            "pending": g.db.execute("SELECT * FROM clients WHERE status = 'pending' ORDER BY id").fetchall(),
            "active": g.db.execute("SELECT * FROM clients WHERE status = 'accepted'").fetchone(),
        }

    @app.get("/")
    @admin
    def index():
        snapshots = []
        query = """
            SELECT s.*, c.name AS client_name,
                   (SELECT COUNT(*) FROM inputs i WHERE i.snapshot_seq = s.seq AND i.keys != 0) AS presses
            FROM snapshots s JOIN clients c ON c.id = s.client_id ORDER BY s.seq DESC LIMIT ?"""
        for row in g.db.execute(query, (SNAPSHOTS_SHOWN,)):
            snapshots.append(dict(row) | {"metadata": json.loads(row["metadata"])})
        totals = g.db.execute(
            "SELECT (SELECT COUNT(*) FROM snapshots) AS snapshots, (SELECT COUNT(*) FROM inputs WHERE keys != 0) AS presses"
        ).fetchone()
        window = request.args.get("window", "all")
        if window not in STATS_WINDOWS:
            window = "all"
        back = STATS_WINDOWS[window][1]
        call_totals, callers = _call_stats(g.db, _time(datetime.now(timezone.utc) - back) if back else "")
        return render_template(
            "admin.html",
            **clients(),
            snapshots=snapshots,
            totals=totals,
            windows=STATS_WINDOWS,
            window=window,
            call_totals=call_totals,
            callers=callers,
            icons=game is not None,
            version=version,
            version_ago=_ago(version.time, datetime.now(timezone.utc)) if version else None,
            updates=update_dir is not None,
            update_requested=update_dir is not None and (update_dir / "update-requested").exists(),
            last_update=_update_status(update_dir / "update.log") if update_dir else None,
        )

    @app.post("/update")
    @admin
    def request_update():
        if update_dir is None:
            abort(404)
        (update_dir / "update-requested").touch()
        return redirect(url_for("index"))

    @app.get("/update/log")
    @admin
    def update_log():
        if update_dir is None:
            abort(404)
        try:
            text = (update_dir / "update.log").read_text(errors="replace")
        except OSError:
            abort(404)
        return Response(text, mimetype="text/plain")

    @app.get("/clients")
    @admin
    def clients_fragment():
        """The waiting and playing clients alone, which the admin page fetches to stay current."""
        snapshots = g.db.execute("SELECT id, created_at, frame FROM snapshots ORDER BY seq DESC LIMIT 20").fetchall()
        return render_template("_clients.html", **clients(), snapshots=snapshots)

    @app.get("/icons/<int:species>.png")
    @admin
    def icon(species: int):
        if species not in icons:
            rgba = read_mon_icon(game, species) if game else None
            if rgba is None:
                abort(404)
            icons[species] = _png(rgba, MON_ICON_SIZE)
        return Response(icons[species], mimetype="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.post("/clients/<int:client_id>/accept")
    @admin
    def accept(client_id: int):
        start = request.form.get("snapshot") or None
        if start is not None and g.db.execute("SELECT 1 FROM snapshots WHERE id = ?", (start,)).fetchone() is None:
            abort(400, "no such snapshot")
        with g.db:
            # Only one client plays at a time; a previously accepted one may no longer upload.
            g.db.execute("UPDATE clients SET status = 'replaced' WHERE status = 'accepted'")
            changed = g.db.execute(
                "UPDATE clients SET status = 'accepted', start_snapshot = ?, accepted_by = 'admin'"
                " WHERE id = ? AND status = 'pending'",
                (start, client_id),
            ).rowcount
            if not changed:
                abort(404)  # leaving the block with an exception rolls the first update back
        return redirect(url_for("index"))

    @app.post("/clients/<int:client_id>/reject")
    @admin
    def reject(client_id: int):
        with g.db:
            g.db.execute("UPDATE clients SET status = 'rejected' WHERE id = ? AND status = 'pending'", (client_id,))
        return redirect(url_for("index"))

    @app.get("/snapshots/<snapshot_id>/state")
    @admin
    def download_state(snapshot_id: str):
        response = state_response(snapshot_id)
        response.headers["Content-Disposition"] = f'attachment; filename="{snapshot_id}.state.z"'
        return response

    # ---- client API --------------------------------------------------------

    @app.post("/api/clients")
    def register():
        body = request.get_json(silent=True)
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not 1 <= len(name) <= 64:
            abort(400, "name must be 1 to 64 characters")
        key = body.get("key")
        by_key = bool(client_key) and isinstance(key, str) and hmac.compare_digest(key.encode(), client_key.encode())
        pending = g.db.execute("SELECT COUNT(*) FROM clients WHERE status = 'pending'").fetchone()[0]
        if pending >= MAX_PENDING_CLIENTS and not by_key:
            abort(429, "too many clients are waiting for approval")
        token = secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(10000):04d}"
        address = _ip(body.get("address"))  # optional; a client that cannot tell sends none
        with g.db:
            if by_key:  # what the admin would do by default: accept it, continuing from the most recent snapshot
                g.db.execute("UPDATE clients SET status = 'replaced' WHERE status = 'accepted'")
                latest = g.db.execute("SELECT id FROM snapshots ORDER BY seq DESC LIMIT 1").fetchone()
                status, start, accepted_by = "accepted", latest["id"] if latest else None, "key"
            else:  # a wrong key counts as none: the admin decides
                status, start, accepted_by = "pending", None, None
            g.db.execute(
                "INSERT INTO clients (name, code, token_hash, created_at, last_seen_at, address, seen_from,"
                " status, start_snapshot, accepted_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, code, _hash(token), _now(), _now(), address, _seen_from(), status, start, accepted_by),
            )
        return jsonify(token=token, code=code), 201

    @app.get("/api/client")
    @client(accepted=False)
    def client_status():
        return jsonify(status=g.client["status"], start_snapshot=g.client["start_snapshot"])

    @app.get("/api/snapshots/<snapshot_id>/state")
    @client(accepted=True)
    def client_state(snapshot_id: str):
        return state_response(snapshot_id)

    @app.put("/api/snapshots/<snapshot_id>")
    @client(accepted=True)
    def upload(snapshot_id: str):
        body = request.get_json(silent=True)
        try:
            parent, frame, metadata, inputs = body["parent"], body["frame"], body["metadata"], body["inputs"]
            events, open_calls = body.get("events", []), body.get("open_calls", [])
            state = base64.b64decode(body["state"], validate=True)
            if not isinstance(inputs, list):
                raise TypeError("inputs must be a list")
            # Inputs are [frame, keys] or [frame, keys, press event id or null].
            inputs = [(*change, None) if isinstance(change, list) and len(change) == 2 else change for change in inputs]
            valid = (
                _ID.fullmatch(snapshot_id)
                and (parent is None or (isinstance(parent, str) and _ID.fullmatch(parent)))
                and type(frame) is int
                and frame >= 0
                and isinstance(metadata, dict)
                and state
                and all(
                    type(f) is int and type(k) is int and f >= 0 and 0 <= k < 1024
                    and (e is None or (isinstance(e, str) and _ID.fullmatch(e)))
                    for f, k, e in inputs
                )
                and isinstance(events, list)
                and all(_valid_event(event) for event in events)
                and isinstance(open_calls, list)
                and all(isinstance(call, str) and _ID.fullmatch(call) for call in open_calls)
            )
        except (KeyError, TypeError, ValueError, binascii.Error):
            valid = False
        if not valid:
            abort(400, "malformed snapshot")
        if g.db.execute("SELECT 1 FROM snapshots WHERE id = ?", (snapshot_id,)).fetchone():
            return jsonify(stored=True)  # a retried upload
        try:
            with g.db:
                seq = g.db.execute(
                    "INSERT INTO snapshots (id, parent_id, client_id, created_at, frame, metadata, state) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (snapshot_id, parent, g.client["id"], _now(), frame, json.dumps(metadata), state),
                ).lastrowid
                for event in events:  # before the inputs, which name them
                    _store_event(g.db, g.client["id"], event)
                g.db.executemany(
                    "INSERT INTO inputs (snapshot_seq, frame, keys, event_id) VALUES (?, ?, ?, ?)",
                    ((seq, f, k, e) for f, k, e in inputs),
                )
                _close_lost_calls(g.db, open_calls)
        except sqlite3.IntegrityError:
            abort(400, "the upload names a call or event the server does not know")
        return jsonify(stored=True), 201

    return app
