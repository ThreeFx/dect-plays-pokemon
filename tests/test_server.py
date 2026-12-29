import base64
import json
import random
import sqlite3
import threading
import zlib

import pytest

flask = pytest.importorskip("flask")
from werkzeug.serving import make_server  # noqa: E402

from dpp.server import MAX_PENDING_CLIENTS, create_app  # noqa: E402

ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:secret").decode()}
ID_1 = "1" * 32
ID_2 = "2" * 32
CALL = "c" * 32


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "server.sqlite3", "secret")


@pytest.fixture
def web(app):
    return app.test_client()


def _register(web, name="pi"):
    reply = web.post("/api/clients", json={"name": name}).get_json()
    return {"Authorization": f"Bearer {reply['token']}"}, reply["code"]


def _accept(web, client_id, snapshot=""):
    return web.post(f"/clients/{client_id}/accept", data={"snapshot": snapshot}, headers=ADMIN)


def _snapshot(parent=None, frame=600, state=b"state"):
    return {
        "parent": parent,
        "frame": frame,
        "inputs": [[10, 1], [18, 0], [30, 64], [38, 0]],
        "metadata": {"player": "RED", "badges": [True] + [False] * 7, "party": [{"nickname": "BULBASAUR", "level": 5}]},
        "state": base64.b64encode(zlib.compress(state)).decode(),
    }


def test_admin_pages_need_the_password(web):
    assert web.get("/").status_code == 401
    wrong = {"Authorization": "Basic " + base64.b64encode(b"admin:nope").decode()}
    assert web.get("/", headers=wrong).status_code == 401
    assert web.post("/clients/1/accept", headers=wrong).status_code == 401
    assert web.get(f"/snapshots/{ID_1}/state").status_code == 401
    assert web.get("/", headers=ADMIN).status_code == 200


def test_cross_site_posts_are_refused(web):
    _register(web)
    response = web.post("/clients/1/accept", headers=ADMIN | {"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403


def test_client_can_do_nothing_until_accepted(web):
    token, code = _register(web)
    assert web.get("/api/client", headers=token).get_json() == {"status": "pending", "start_snapshot": None}
    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot(), headers=token).status_code == 403
    assert web.get(f"/api/snapshots/{ID_1}/state", headers=token).status_code == 403
    assert web.get("/api/client", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert code in web.get("/", headers=ADMIN).text


def test_accepted_client_uploads_and_the_next_client_continues_from_it(web):
    first, _ = _register(web, "first")
    assert _accept(web, 1).status_code == 302
    assert web.get("/api/client", headers=first).get_json() == {"status": "accepted", "start_snapshot": None}

    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot(), headers=first).status_code == 201
    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot(), headers=first).status_code == 200  # retry
    assert web.put(f"/api/snapshots/{ID_2}", json=_snapshot(ID_1, 1200, b"later"), headers=first).status_code == 201

    page = web.get("/", headers=ADMIN).text
    assert "2 snapshots, 4 button presses" in page
    assert "BULBASAUR L5" in page

    second, _ = _register(web, "second")
    page = web.get("/", headers=ADMIN).text
    assert page.index(ID_2) < page.index(ID_1), "the most recent snapshot is offered first"
    _accept(web, 2, ID_2)
    assert web.get("/api/client", headers=second).get_json() == {"status": "accepted", "start_snapshot": ID_2}
    assert zlib.decompress(web.get(f"/api/snapshots/{ID_2}/state", headers=second).data) == b"later"
    assert zlib.decompress(web.get(f"/snapshots/{ID_2}/state", headers=ADMIN).data) == b"later"

    # Only one client plays: the first one is out.
    assert web.get("/api/client", headers=first).get_json()["status"] == "replaced"
    assert web.put(f"/api/snapshots/{'3' * 32}", json=_snapshot(ID_2), headers=first).status_code == 403


def _upload_party(web, party):
    token, _ = _register(web)
    _accept(web, 1)
    snapshot = _snapshot()
    snapshot["metadata"]["party"] = party
    assert web.put(f"/api/snapshots/{ID_1}", json=snapshot, headers=token).status_code == 201


def test_without_a_rom_the_party_is_listed_by_name(web):
    _upload_party(web, [{"species": 25, "nickname": "PIKACHU", "level": 22}, {"species": 1, "nickname": "BULBA", "level": 5}])
    page = web.get("/", headers=ADMIN).text
    assert "<span>PIKACHU L22</span><span>BULBA L5</span>" in page and "<img" not in page
    assert web.get("/icons/25.png", headers=ADMIN).status_code == 404


def test_with_a_rom_the_party_is_shown_as_icons(tmp_path, rom):
    import io

    import pygame

    from dpp.firered import Rom, read_mon_icon

    web = create_app(tmp_path / "server.sqlite3", "secret", rom).test_client()
    _upload_party(web, [{"species": 25, "nickname": "PIKACHU", "level": 22}, {"nickname": "OLD", "level": 3}])
    page = web.get("/", headers=ADMIN).text
    assert '<img src="/icons/25.png"' in page and 'title="PIKACHU L22"' in page
    assert "<span>OLD L3</span>" in page, "snapshots from before species were recorded keep their text"

    assert web.get("/icons/25.png").status_code == 401
    response = web.get("/icons/25.png", headers=ADMIN)
    assert response.status_code == 200 and response.mimetype == "image/png"
    image = pygame.image.load(io.BytesIO(response.data), "icon.png")
    assert pygame.image.tobytes(image, "RGBA") == read_mon_icon(Rom(rom), 25)
    assert web.get("/icons/0.png", headers=ADMIN).status_code == 404
    assert web.get("/icons/9999.png", headers=ADMIN).status_code == 404


def test_server_refuses_a_file_that_is_not_the_game(tmp_path):
    (tmp_path / "other.gba").write_bytes(bytes(1024 * 1024))
    with pytest.raises(ValueError, match="unsupported ROM"):
        create_app(tmp_path / "server.sqlite3", "secret", tmp_path / "other.gba")


def test_rejected_client(web):
    token, _ = _register(web)
    web.post("/clients/1/reject", headers=ADMIN)
    assert web.get("/api/client", headers=token).get_json()["status"] == "rejected"


@pytest.mark.parametrize(
    "change",
    [
        {"frame": -1},
        {"frame": "600"},
        {"parent": "not-an-id"},
        {"inputs": [[1, 2, 3]]},
        {"inputs": [[1, 5000]]},
        {"inputs": "nope"},
        {"metadata": []},
        {"state": "***"},
        {"state": ""},
        {"inputs": [[1, 2, "not-an-id"]]},
        {"events": "nope"},
        {"events": [{"id": "e" * 32, "kind": "press", "call": None, "at": 1.0, "key": "5", "outcome": "maybe"}]},
        {"events": [{"id": "e" * 32, "kind": "press", "call": None, "at": 1.0, "key": "55", "outcome": "queued"}]},
        {"events": [{"id": "e" * 32, "kind": "connected", "call": None, "at": 1.0, "uri": "sip:1@x"}]},
        {"events": [{"id": "e" * 32, "kind": "connected", "call": CALL, "at": "now", "uri": "sip:1@x"}]},
        {"events": [{"id": "e" * 32, "kind": "dialled", "call": CALL, "at": 1.0}]},
        {"open_calls": ["nope"]},
    ],
)
def test_malformed_uploads_are_refused(web, change):
    token, _ = _register(web)
    _accept(web, 1)
    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot() | change, headers=token).status_code == 400
    assert web.put("/api/snapshots/short", json=_snapshot(), headers=token).status_code == 400


def _event(id_, kind, call=CALL, at=1_700_000_000, **fields):
    return {"id": id_ * 32, "kind": kind, "call": call, "at": at} | fields


def test_calls_events_and_presses_are_stored_and_inputs_name_their_press(web, tmp_path):
    token, _ = _register(web)
    _accept(web, 1)
    first = _snapshot() | {
        "events": [
            _event("a", "connected", uri="sip:2342@example.org"),
            _event("b", "press", at=1_700_000_001, key="5", outcome="queued"),
            _event("d", "press", call=None, at=1_700_000_002, key="3", outcome="unbound"),
        ],
        "inputs": [[10, 1, "b" * 32], [18, 0, "b" * 32], [30, 0, None]],
        "open_calls": [CALL],
    }
    assert web.put(f"/api/snapshots/{ID_1}", json=first, headers=token).status_code == 201
    # The call ends in the next segment, and an input there may still name a press from the first.
    second = _snapshot(ID_1) | {
        "events": [_event("f", "hung_up", at=1_700_000_060, reason="Connection reset by peer")],
        "inputs": [[40, 1, "b" * 32]],
        "open_calls": [],
    }
    assert web.put(f"/api/snapshots/{ID_2}", json=second, headers=token).status_code == 201

    db = sqlite3.connect(tmp_path / "server.sqlite3")
    assert db.execute("SELECT id, uri, first_seen_at FROM callers").fetchall() == [
        (1, "sip:2342@example.org", "2023-11-14 22:13:20")
    ]
    assert db.execute("SELECT id, client_id, caller_id, started_at, ended_at, end_reason FROM calls").fetchall() == [
        (CALL, 1, 1, "2023-11-14 22:13:20", "2023-11-14 22:14:20", "Connection reset by peer")
    ]
    assert db.execute("SELECT kind, call_id, key, outcome FROM call_events ORDER BY at").fetchall() == [
        ("connected", CALL, None, None),
        ("press", CALL, "5", "queued"),
        ("press", None, "3", "unbound"),
        ("hung_up", CALL, None, None),
    ]
    assert db.execute("SELECT frame, keys, event_id FROM inputs ORDER BY frame").fetchall() == [
        (10, 1, "b" * 32), (18, 0, "b" * 32), (30, 0, None), (40, 1, "b" * 32)
    ]


def test_an_upload_naming_an_unknown_call_or_event_is_refused_whole(web, tmp_path):
    token, _ = _register(web)
    _accept(web, 1)
    unknown_call = _snapshot() | {"events": [_event("b", "press", key="5", outcome="queued")]}
    assert web.put(f"/api/snapshots/{ID_1}", json=unknown_call, headers=token).status_code == 400
    unknown_event = _snapshot() | {"inputs": [[10, 1, "b" * 32]]}
    assert web.put(f"/api/snapshots/{ID_1}", json=unknown_event, headers=token).status_code == 400
    db = sqlite3.connect(tmp_path / "server.sqlite3")
    assert db.execute("SELECT COUNT(*) FROM snapshots").fetchone() == (0,)


def test_calls_left_connected_by_a_crashed_client_end_when_a_client_uploads_again(web, tmp_path):
    crashed, _ = _register(web, "crashed")
    _accept(web, 1)
    events = [
        _event("a", "connected", uri="sip:2342@example.org"),
        _event("b", "press", at=1_700_000_030, key="5", outcome="queued"),
        _event("c", "connected", call="d" * 32, uri="sip:4223@example.org"),
    ]
    upload = _snapshot() | {"events": events, "open_calls": [CALL, "d" * 32]}
    assert web.put(f"/api/snapshots/{ID_1}", json=upload, headers=crashed).status_code == 201

    back, _ = _register(web, "back")
    _accept(web, 2, ID_1)
    assert web.put(f"/api/snapshots/{ID_2}", json=_snapshot(ID_1) | {"open_calls": []}, headers=back).status_code == 201
    db = sqlite3.connect(tmp_path / "server.sqlite3")
    assert db.execute("SELECT id, ended_at, end_reason FROM calls ORDER BY id").fetchall() == [
        (CALL, "2023-11-14 22:13:50", "lost"),  # the last we heard of it
        ("d" * 32, "2023-11-14 22:13:20", "lost"),
    ]


def test_the_admin_page_shows_call_totals_and_callers(web):
    import re
    import time

    token, _ = _register(web)
    _accept(web, 1)
    now = time.time()
    old, recent, lost = "d" * 32, "e" * 32, "f" * 32
    events = [
        # Two days ago, alice called for 90 seconds and pressed two keys.
        _event("1", "connected", call=old, at=now - 2 * 86400, uri="sip:alice@example.org"),
        _event("2", "press", call=old, at=now - 2 * 86400 + 10, key="5", outcome="queued"),
        _event("3", "press", call=old, at=now - 2 * 86400 + 20, key="3", outcome="unbound"),
        _event("4", "hung_up", call=old, at=now - 2 * 86400 + 90, reason="Connection reset by peer"),
        # Ten minutes ago, bob called for an hour and two minutes and pressed one key, which was refused.
        _event("5", "connected", call=recent, at=now - 600, uri="sip:bob@example.org"),
        _event("6", "press", call=recent, at=now - 590, key="2", outcome="refused"),
        _event("7", "hung_up", call=recent, at=now + 3125, reason=""),
        # alice called again; the client crashed during the call.
        _event("8", "connected", call=lost, at=now - 300, uri="sip:alice@example.org"),
        _event("9", "press", call=lost, at=now - 240, key="8", outcome="queued"),
        _event("a", "press", call=None, at=now - 200, key="9", outcome="queued"),  # the keyboard: no caller
    ]
    upload = _snapshot() | {"events": events, "open_calls": [lost]}
    assert web.put(f"/api/snapshots/{ID_1}", json=upload, headers=token).status_code == 201
    back, _ = _register(web, "back")
    _accept(web, 2, ID_1)
    assert web.put(f"/api/snapshots/{ID_2}", json=_snapshot(ID_1), headers=back).status_code == 201

    def stats(window=None):
        page = web.get("/" + (f"?window={window}" if window else ""), headers=ADMIN).text
        totals = dict(re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", page))
        callers = re.findall(r"<td>(sip:[^<]*)</td>\s*" + r"<td class=\"number\">([^<]*)</td>\s*" * 3, page)
        return totals, callers

    totals, callers = stats()
    assert totals == {"On the line": "0", "Calls": "3", "Callers": "2", "Keys pressed": "4", "Average call": "21m 32s",
                      "Longest call": "1h 2m 5s", "Lost calls": "1", "Refused presses": "1"}
    assert callers == [("sip:alice@example.org", "2", "3", "2m 30s"), ("sip:bob@example.org", "1", "1", "1h 2m 5s")]

    totals, callers = stats("hour")
    assert (totals["Calls"], totals["Callers"], totals["Keys pressed"]) == ("2", "2", "2")
    # The most recent caller first.
    assert callers == [("sip:alice@example.org", "1", "1", "1m 0s"), ("sip:bob@example.org", "1", "1", "1h 2m 5s")]
    assert stats("nonsense") == stats()

    # The last call reads as how long ago it was, with the time itself on hover.
    page = web.get("/", headers=ADMIN).text
    last_calls = re.findall(r'<time datetime="([^"]*)Z" title="([^"]*) UTC">([^<]*)</time>', page)
    assert [ago for _, _, ago in last_calls] == ["5 minutes ago", "10 minutes ago"]
    assert all(stored == shown for stored, shown, _ in last_calls)
    assert "Last call (UTC)" not in page


def test_a_database_from_before_the_call_tables_is_migrated(tmp_path):
    from dpp.server import _MIGRATIONS

    path = tmp_path / "server.sqlite3"
    old = sqlite3.connect(path)
    old.executescript(_MIGRATIONS[0])
    old.execute("INSERT INTO clients (name, code, token_hash, created_at, last_seen_at) VALUES ('pi', '1', 'x', '', '')")
    old.execute("INSERT INTO snapshots (id, client_id, created_at, frame, metadata, state) VALUES (?, 1, '', 0, '{}', x'00')", (ID_1,))
    old.execute("INSERT INTO inputs VALUES (1, 10, 1)")
    old.commit()
    old.close()

    create_app(path, "secret")
    create_app(path, "secret")  # and nothing happens the second time
    db = sqlite3.connect(path)
    assert db.execute("PRAGMA user_version").fetchone() == (len(_MIGRATIONS),)
    assert db.execute("SELECT * FROM inputs").fetchall() == [(1, 10, 1, None)]
    assert db.execute("SELECT COUNT(*) FROM calls").fetchone() == (0,)


def test_accepting_needs_a_real_snapshot_and_a_pending_client(web):
    _register(web)
    assert _accept(web, 1, ID_1).status_code == 400
    assert _accept(web, 99).status_code == 404
    assert _accept(web, 1).status_code == 302
    assert _accept(web, 1).status_code == 404


def test_registration_is_bounded(web):
    for _ in range(MAX_PENDING_CLIENTS):
        assert web.post("/api/clients", json={"name": "x"}).status_code == 201
    assert web.post("/api/clients", json={"name": "x"}).status_code == 429
    assert web.post("/api/clients", json={"name": ""}).status_code == 400
    assert web.post("/api/clients", json=["x"]).status_code == 400


def test_client_names_are_escaped_on_the_admin_page(web):
    _register(web, "<script>alert(1)</script>")
    page = web.get("/", headers=ADMIN).text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


# ---- the real client against a real HTTP server ----------------------------


@pytest.fixture
def live_server(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", app.test_client()
    server.shutdown()


def test_uploaded_inputs_replay_to_the_uploaded_state(live_server, emu, rom, tmp_path):
    """Play with random phone presses, upload twice, then rebuild the second state from the first plus its inputs."""
    import hashlib

    from dpp.emulator import Emulator
    from dpp.input import PHONE_KEYS, InputQueue
    from dpp.sync import Server, Uplink

    url, web = live_server
    server = Server(url, "test client")
    code = server.register()
    assert server.poll() == ("pending", None)
    assert code in web.get("/", headers=ADMIN).text
    _accept(web, 1)
    assert server.poll() == ("accepted", None)

    def ram(e):
        return hashlib.sha1(e.read(0x02000000, 0x40000) + e.read(0x03000000, 0x8000)).hexdigest()

    rng = random.Random(7)
    inputs = InputQueue()
    uplink = Uplink(server, emu, parent=None)

    def play(frames):
        for _ in range(frames):
            if rng.random() < 0.1:
                inputs.press_phone_key(rng.choice(list(PHONE_KEYS)))
            held = inputs.next_frame()
            uplink.record(held)
            emu.run_frame(held)

    play(1500)
    uplink.upload()
    play(1503)  # not a multiple of the press length, so a press is cut by the upload
    uplink.upload()
    expected = ram(emu)
    assert server.flush(10)

    db = sqlite3.connect(tmp_path / "server.sqlite3")
    (first_seq, first_id, first_frame), (second_seq, second_id, second_frame) = db.execute(
        "SELECT seq, id, frame FROM snapshots ORDER BY seq"
    ).fetchall()
    assert (first_frame, second_frame) == (1500, 3003)
    assert db.execute("SELECT parent_id FROM snapshots WHERE seq = ?", (second_seq,)).fetchone()[0] == first_id
    metadata = json.loads(db.execute("SELECT metadata FROM snapshots WHERE seq = ?", (second_seq,)).fetchone()[0])
    assert metadata["badges"] == [False] * 8 and metadata["party"] == []
    changes = dict(db.execute("SELECT frame, keys FROM inputs WHERE snapshot_seq = ?", (second_seq,)).fetchall())
    assert changes and min(changes) == first_frame

    # A second client is told to continue from the first snapshot and replays the logged inputs.
    replayer = Server(url, "replayer")
    replayer.register()
    _accept(web, 2, first_id)
    assert replayer.poll() == ("accepted", first_id)
    other = Emulator(rom)
    other.load_state(replayer.fetch_state(first_id))
    assert other.frame == first_frame
    keys = 0
    while other.frame < second_frame:
        keys = changes.get(other.frame, keys)
        other.run_frame(keys)
    assert ram(other) == expected

    other.load_state(replayer.fetch_state(second_id))
    assert ram(other) == expected


def test_the_client_reports_calls_and_which_press_made_each_input(live_server, emu, tmp_path):
    """The client's event handling, uplink and the server together: every button change traces back to its caller."""
    import queue

    from dpp.__main__ import _handle_events
    from dpp.input import PHONE_KEYS, InputQueue
    from dpp.phone import PhoneEvent
    from dpp.sync import Server, Uplink

    url, web = live_server
    server = Server(url, "test client")
    server.register()
    _accept(web, 1)
    inputs = InputQueue()
    uplink = Uplink(server, emu, parent=None)
    events = queue.SimpleQueue()

    def play(frames):
        for _ in range(frames):
            _handle_events(events, inputs, uplink)
            held = inputs.next_frame()
            uplink.record(held, inputs.event)
            emu.run_frame(held)

    alice, bob = "a" * 32, "b" * 32
    events.put(PhoneEvent("connected", alice, uri="sip:2342@example.org"))
    events.put(PhoneEvent("connected", bob, uri="sip:4223@example.org"))
    for key in "5236":
        events.put(PhoneEvent("press", alice if key in "53" else bob, key=key))
    events.put(PhoneEvent("press", None, key="9"))  # from the keyboard
    play(30)  # in the middle of the third press
    uplink.upload()
    events.put(PhoneEvent("hung_up", alice, reason="Connection reset by peer"))
    play(60)
    uplink.upload()  # bob is still on the line
    assert server.flush(10)

    db = sqlite3.connect(tmp_path / "server.sqlite3")
    assert db.execute("SELECT id, ended_at IS NULL, end_reason FROM calls ORDER BY id").fetchall() == [
        (alice, 0, "Connection reset by peer"), (bob, 1, None)
    ]
    presses = db.execute("SELECT call_id, key, outcome FROM call_events WHERE kind = 'press' ORDER BY rowid").fetchall()
    assert presses == [(alice, "5", "queued"), (bob, "2", "queued"), (alice, "3", "unbound"), (bob, "6", "queued"),
                       (None, "9", "queued")]
    # Every button pressed belongs to a press of the key bound to it, and every queued press made inputs.
    rows = db.execute(
        "SELECT i.keys, e.key FROM inputs i LEFT JOIN call_events e ON e.id = i.event_id WHERE i.keys != 0"
    ).fetchall()
    assert rows and all(PHONE_KEYS[key] == keys for keys, key in rows)
    assert {key for _, key in rows} == {"5", "2", "6", "9"}
    split = db.execute("SELECT COUNT(DISTINCT snapshot_seq) FROM inputs i JOIN call_events e ON e.id = i.event_id "
                       "WHERE e.key = '6'").fetchone()
    assert split == (2,), "the press cut by the first upload continues in the second"


# ---- version and updates -----------------------------------------------------


def test_durations_read_naturally():
    from dpp.server import _duration

    assert _duration(None) == "–"
    assert _duration(0) == "0s"
    assert _duration(38.4) == "38s"
    assert _duration(60) == "1m 0s"
    assert _duration(252) == "4m 12s"
    assert _duration(3790) == "1h 3m 10s"
    assert _duration(3605) == "1h 0m 5s"
    assert _duration(30 * 3600) == "30h 0m 0s"


def test_relative_times_read_naturally():
    from datetime import datetime, timedelta, timezone

    from dpp.server import _ago

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    assert _ago(now - timedelta(seconds=30), now) == "just now"
    assert _ago(now - timedelta(minutes=1), now) == "1 minute ago"
    assert _ago(now - timedelta(minutes=59), now) == "59 minutes ago"
    assert _ago(now - timedelta(hours=2, minutes=30), now) == "2 hours ago"
    assert _ago(now - timedelta(days=1), now) == "1 day ago"
    assert _ago(now - timedelta(days=30), now) == "30 days ago"
    assert _ago(datetime(2026, 9, 3, tzinfo=timezone.utc), now) == "on 3 Sep 2026"


def test_version_comes_from_the_version_file_or_else_git(tmp_path):
    from datetime import datetime, timezone

    from dpp.server import Version, read_version

    (tmp_path / "VERSION").write_text("3f373e5 1765371600\n")
    assert read_version(tmp_path) == Version("3f373e5", datetime(2025, 12, 10, 13, 0, tzinfo=timezone.utc))
    (tmp_path / "VERSION").write_text("garbage\n")
    assert read_version(tmp_path) is None
    assert read_version(tmp_path / "not-a-repository") is None
    from conftest import ROOT

    here = read_version(ROOT)  # this checkout, through git
    assert here is not None and len(here.commit) >= 7


def test_the_admin_page_shows_the_version_and_can_ask_for_an_update(tmp_path):
    from datetime import datetime, timedelta, timezone

    from dpp.server import Version

    updates = tmp_path / "state"
    updates.mkdir()
    committed = datetime.now(timezone.utc) - timedelta(hours=3, minutes=5)
    web = create_app(tmp_path / "server.sqlite3", "secret", version=Version("3f373e5", committed), update_dir=updates).test_client()

    page = web.get("/", headers=ADMIN).text
    assert "<code>3f373e5</code>, committed 3 hours ago" in page
    assert committed.strftime("%Y-%m-%d %H:%M") in page
    assert "Check for updates" in page and "Last update" not in page

    assert web.post("/update").status_code == 401
    assert web.post("/update", headers=ADMIN | {"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert web.post("/update", headers=ADMIN).status_code == 302
    assert (updates / "update-requested").exists()
    assert "Update requested" in web.get("/", headers=ADMIN).text

    # What the update service writes, as it goes.
    (updates / "update-requested").unlink()
    (updates / "update.log").write_text("== Updating /srv/dect-plays-pokemon\nAlready up to date.\n== Installing packages\n")
    assert "Last update: running" in web.get("/", headers=ADMIN).text
    (updates / "update.log").write_text("== Updating\nfatal: unable to access GitHub\n== Failed (exit 1)\n")
    assert "Last update: failed" in web.get("/", headers=ADMIN).text
    (updates / "update.log").write_text("== Updating\nThe server runs.\n== Done\n")
    assert "Last update: done" in web.get("/", headers=ADMIN).text
    assert web.get("/update/log").status_code == 401
    assert web.get("/update/log", headers=ADMIN).text.endswith("== Done\n")


def test_without_an_update_directory_there_is_no_update_button(web):
    page = web.get("/", headers=ADMIN).text
    assert "Version unknown." in page and "Check for updates" not in page
    assert web.post("/update", headers=ADMIN).status_code == 404
    assert web.get("/update/log", headers=ADMIN).status_code == 404


def test_the_waiting_and_playing_clients_can_be_fetched_alone(web):
    assert web.get("/clients").status_code == 401
    assert "No client is accepted." in web.get("/clients", headers=ADMIN).text

    first, first_code = _register(web, "first")
    _accept(web, 1)
    web.put(f"/api/snapshots/{ID_1}", json=_snapshot(), headers=first)
    _, waiting_code = _register(web, "second")
    fragment = web.get("/clients", headers=ADMIN).text
    assert "<html" not in fragment
    assert waiting_code in fragment and f'value="{ID_1}"' in fragment  # with the snapshots to continue from
    assert '<option value="">New game (power-on, empty save)</option>' in fragment
    assert "own start" not in fragment
    assert f"code {first_code}" in fragment

    page = web.get("/", headers=ADMIN).text
    assert 'http-equiv="refresh"' not in page, "the page updates the clients itself, without reloading"
    assert waiting_code in page and 'id="clients"' in page


def test_a_client_is_shown_with_where_it_registered_from(web):
    behind_caddy = {"X-Forwarded-For": "5.1.2.3"}  # what the reverse proxy adds; the test client is localhost
    web.post("/api/clients", json={"name": "pi", "address": "10.42.3.17"}, headers=behind_caddy)
    web.post("/api/clients", json={"name": "same", "address": "5.1.2.3"}, headers=behind_caddy)
    web.post("/api/clients", json={"name": "liar", "address": "<script>"})
    web.post("/api/clients", json={"name": "old"})  # a client from before addresses were reported
    fragment = web.get("/clients", headers=ADMIN).text
    assert "· 10.42.3.17 (seen from 5.1.2.3)" in fragment
    assert "· 5.1.2.3</span>" in fragment, "the same address only once"
    assert "&lt;script&gt;" not in fragment and "<script>" not in fragment
    assert fragment.count("· 127.0.0.1</span>") == 2, "without a reported address, where it came from"

    _accept(web, 1)
    assert "· 10.42.3.17 (seen from 5.1.2.3) · last heard from" in web.get("/clients", headers=ADMIN).text


def test_the_client_reports_its_address_on_the_way_to_the_server():
    from dpp.sync import local_address

    assert local_address("http://127.0.0.1:8000") == "127.0.0.1"
    assert local_address("https://localhost") in ("127.0.0.1", "::1")
    assert local_address("https://no-such-host.invalid") is None
    assert local_address("not a url") is None


def test_callers_are_listed_most_recent_first_and_dect_phones_by_number(web):
    import re
    import time
    import uuid

    from dpp.server import _caller_filter

    assert _caller_filter("sip:2342@94.45.243.200") == "2342"
    assert _caller_filter("sip:2342@94.45.243.200:5060") == "2342"
    assert _caller_filter("sip:2342@94.45.243.200;transport=udp") == "2342"
    assert _caller_filter("sip:2342@94.45.243.201") == "sip:2342@94.45.243.201"
    assert _caller_filter("sip:2342@voip.eventphone.de") == "2342"
    assert _caller_filter("sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1012]") == "2342"
    assert _caller_filter("sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1012]:5060") == "2342"
    assert _caller_filter("sip:2342@[2001:67C:20A1:2243:C70:6FFF:FE63:1012]") == "2342"  # hex digits ignore case
    assert _caller_filter("sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1013]") == "sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1013]"
    assert _caller_filter("sip:2342@VoIP.Eventphone.de:5060") == "2342"  # host names ignore case
    assert _caller_filter("sip:2342@voip.eventphone.de.example.org") == "sip:2342@voip.eventphone.de.example.org"
    assert _caller_filter("sip:alice@example.org") == "sip:alice@example.org"

    token, _ = _register(web)
    _accept(web, 1)
    now = time.time()
    events = []
    for name, uri, ago, presses in [("1", "sip:alice@example.org", 3600, 9), ("2", "sip:2342@94.45.243.200", 60, 1),
                                    ("3", "sip:4711@94.45.243.200", 600, 5)]:
        call = name * 32
        events.append(_event(name, "connected", call=call, at=now - ago, uri=uri))
        events += [_event("0", "press", call=call, at=now - ago + i + 1, key="5", outcome="queued") | {"id": uuid.uuid4().hex}
                   for i in range(presses)]
    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot() | {"events": events, "open_calls": []},
                   headers=token).status_code == 201

    page = web.get("/", headers=ADMIN).text
    rows = re.findall(r'<td( title="[^"]*")?>([^<]*)</td>\s*<td class="number">([^<]*)</td>\s*<td class="number">([^<]*)</td>', page)
    assert [(title, shown, presses) for title, shown, _, presses in rows] == [
        (' title="sip:2342@94.45.243.200"', "2342", "1"),  # called a minute ago
        (' title="sip:4711@94.45.243.200"', "4711", "5"),  # ten minutes ago
        ("", "sip:alice@example.org", "9"),                # an hour ago, although with the most keys
    ]


def test_the_admin_page_shows_who_is_on_the_line(web):
    import re
    import time

    token, _ = _register(web)
    _accept(web, 1)
    now = time.time()
    talking, gone = "a" * 32, "b" * 32
    events = [
        _event("1", "connected", call=talking, at=now - 7200, uri="sip:2342@voip.eventphone.de"),  # before the hour
        _event("2", "connected", call=gone, at=now - 60, uri="sip:4711@voip.eventphone.de"),
        _event("3", "hung_up", call=gone, at=now - 30, reason=""),
    ]
    upload = _snapshot() | {"events": events, "open_calls": [talking]}
    assert web.put(f"/api/snapshots/{ID_1}", json=upload, headers=token).status_code == 201

    def page(window=""):
        return web.get("/" + (f"?window={window}" if window else ""), headers=ADMIN).text

    on_the_line = re.compile(r'>(\d+) <span class="live" title="On the line')
    assert on_the_line.findall(page()) == ["2342"]
    assert '<dt>On the line</dt><dd class="live">1</dd>' in page()
    assert on_the_line.findall(page("hour")) == ["2342"], "listed although the call started before the last hour"

    ended = _snapshot(ID_1) | {"events": [_event("4", "hung_up", call=talking, at=now, reason="")], "open_calls": []}
    assert web.put(f"/api/snapshots/{ID_2}", json=ended, headers=token).status_code == 201
    assert on_the_line.findall(page()) == []
    assert "<dt>On the line</dt><dd>0</dd>" in page()


# ---- the client key ---------------------------------------------------------------


def test_a_client_with_the_key_is_accepted_without_the_admin(tmp_path):
    web = create_app(tmp_path / "server.sqlite3", "secret", client_key="sesame").test_client()

    def register(**body):
        reply = web.post("/api/clients", json={"name": "pi"} | body).get_json()
        token = {"Authorization": f"Bearer {reply['token']}"}
        return token, web.get("/api/client", headers=token).get_json()

    # With no snapshot yet, a new game.
    first, status = register(key="sesame")
    assert status == {"status": "accepted", "start_snapshot": None}
    assert web.put(f"/api/snapshots/{ID_1}", json=_snapshot(), headers=first).status_code == 201

    # Otherwise the most recent snapshot, and the client playing until now is out.
    second, status = register(key="sesame")
    assert status == {"status": "accepted", "start_snapshot": ID_1}
    assert web.get("/api/client", headers=first).get_json()["status"] == "replaced"
    assert "accepted with the client key" in web.get("/clients", headers=ADMIN).text

    # A wrong key, or none, is the usual way: waiting for the admin.
    assert register(key="open sesame")[1]["status"] == "pending"
    assert register(key=["sesame"])[1]["status"] == "pending"
    assert register()[1]["status"] == "pending"
    assert web.get("/api/client", headers=second).get_json()["status"] == "accepted"


def test_the_key_works_while_the_waiting_list_is_full(tmp_path):
    web = create_app(tmp_path / "server.sqlite3", "secret", client_key="sesame").test_client()
    for _ in range(MAX_PENDING_CLIENTS):
        web.post("/api/clients", json={"name": "stranger"})
    assert web.post("/api/clients", json={"name": "stranger"}).status_code == 429
    assert web.post("/api/clients", json={"name": "pi", "key": "sesame"}).status_code == 201


def test_without_a_key_on_the_server_every_client_waits(web):
    token, _ = _register(web)
    reply = web.post("/api/clients", json={"name": "pi", "key": ""}).get_json()
    assert web.get("/api/client", headers={"Authorization": f"Bearer {reply['token']}"}).get_json()["status"] == "pending"
    assert web.get("/api/client", headers=token).get_json()["status"] == "pending"


def test_the_client_registers_with_its_key(tmp_path):
    from dpp.sync import Server

    app = create_app(tmp_path / "server.sqlite3", "secret", client_key="sesame")
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        with_key, without = Server(url, "pi", key="sesame"), Server(url, "pi")
        with_key.register()
        without.register()
        assert with_key.poll() == ("accepted", None)
        assert without.poll() == ("pending", None)
    finally:
        server.shutdown()
