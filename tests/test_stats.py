import json
import sqlite3

import pytest

pytest.importorskip("flask")

from dpp.server import create_app  # noqa: E402
from dpp.stats import caller_id, compute, render  # noqa: E402

SNAPSHOT = "1" * 32


def _database(tmp_path, calls, presses=(), snapshots=(), client_times=None):
    """A server database (the server's own schema) holding these calls, presses and snapshots.

    calls: (id, uri, started, ended or None, end_reason); presses: (call id or None, at, key, outcome);
    snapshots: (created, badges earned); client_times: when the client made each snapshot (Unix time), if given.
    """
    path = tmp_path / "server.sqlite3"
    create_app(path, "secret")  # creates the tables
    db = sqlite3.connect(path)
    db.execute("INSERT INTO clients (id, name, code, token_hash, created_at, last_seen_at) VALUES (1, 'pi', '1', 'x', '', '')")
    callers = {}
    for call_id, uri, started, ended, reason in calls:
        if uri not in callers:
            callers[uri] = db.execute("INSERT INTO callers (uri, first_seen_at, last_seen_at) VALUES (?, ?, ?)",
                                      (uri, started, started)).lastrowid
        db.execute("INSERT INTO calls VALUES (?, 1, ?, ?, ?, ?)", (call_id, callers[uri], started, ended, reason))
    for n, (call_id, at, key, outcome) in enumerate(presses):
        db.execute("INSERT INTO call_events (id, call_id, kind, at, key, outcome) VALUES (?, ?, 'press', ?, ?, ?)",
                   (f"{n:032x}", call_id, at, key, outcome))
    for n, (created, badges) in enumerate(snapshots):
        metadata = {"badges": [True] * badges + [False] * (8 - badges)}
        if client_times:
            metadata["client_time"] = client_times[n]
        db.execute("INSERT INTO snapshots (id, client_id, created_at, frame, metadata, state) VALUES (?, 1, ?, 0, ?, x'00')",
                   (f"{n:032x}", created, json.dumps(metadata)))
    db.commit()
    db.close()
    return path


def test_a_caller_is_the_part_before_the_at():
    assert caller_id("sip:2342@94.45.243.200") == "2342"
    assert caller_id("sip:2342@voip.eventphone.de:5060") == "2342"
    assert caller_id("<sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1012]>") == "2342"
    assert caller_id("sips:Alice@example.org;transport=tls") == "alice"
    assert caller_id("anonymous") == "anonymous"


def test_the_summary(tmp_path):
    path = _database(tmp_path, [
        # One person through three different servers, one of the calls lost.
        ("a" * 32, "sip:2342@94.45.243.200", "2026-12-27 10:00:00", "2026-12-27 10:10:00", "Connection reset by peer"),
        ("b" * 32, "sip:2342@voip.eventphone.de", "2026-12-27 10:05:00", "2026-12-27 10:06:00", ""),
        ("c" * 32, "sip:2342@[2001:67c:20a1:2243:c70:6fff:fe63:1012]", "2026-12-27 12:00:00", "2026-12-27 13:00:00", "lost"),
        # Someone else, still on the line.
        ("d" * 32, "sip:4711@94.45.243.200", "2026-12-27 12:30:00", None, None),
    ], presses=[
        ("a" * 32, "2026-12-27 10:01:00", "5", "queued"),
        ("a" * 32, "2026-12-27 10:02:00", "2", "queued"),
        ("a" * 32, "2026-12-27 10:03:00", "3", "unbound"),   # no button
        ("b" * 32, "2026-12-27 10:05:30", "5", "refused"),   # the queue was full
        ("c" * 32, "2026-12-27 12:10:00", "5", "queued"),
        ("d" * 32, "2026-12-27 12:31:00", "8", "queued"),
        (None, "2026-12-27 12:32:00", "9", "queued"),        # the client's keyboard
    ], snapshots=[("2026-12-27 10:00:00", 0), ("2026-12-27 11:00:00", 0), ("2026-12-27 13:30:00", 1)])

    stats = compute(path)
    assert stats["summary"] == {
        "calls": 4,
        "callers": 2,                      # 2342 three times, 4711
        "total_seconds": 600 + 60 + 3600,  # the open call does not count
        "longest_seconds": 3600,
        "average_seconds": 4260 / 3,
        "presses": 4,                      # not the unbound key, the refused press or the keyboard
        "most_presses": 2,
        "average_presses": 1.0,            # 4 presses over 4 calls
        "peak_on_line": 2,                 # 10:05-10:06, and 12:30-13:00
        "other_keys": 1,
        "refused": 1,
        "ended_calls": 3,
        "lost_calls": 1,
        "open_calls": 1,
        "crashes": 2,                      # 10:00 to 11:00, 11:00 to 13:30
    }
    assert [(h["t"][11:16], h["calls"], h["presses"], h["peak"]) for h in stats["hours"]] == [
        ("10:00", 2, 2, 2), ("11:00", 0, 0, 0), ("12:00", 2, 2, 2), ("13:00", 0, 0, 1),  # the open call goes on
    ]
    assert [b["count"] for b in stats["durations"]] == [0, 1, 0, 0, 1, 0, 1]   # 1 min, 10 min, 1 h
    assert [b["count"] for b in stats["presses_per_call"]] == [1, 3, 0, 0, 0, 0]
    assert [b["count"] for b in stats["calls_per_caller"]] == [1, 0, 1, 0, 0]  # 4711 once, 2342 three times
    assert stats["keys"] == [{"key": "5", "button": "A", "count": 2}, {"key": "2", "button": "UP", "count": 1},
                             {"key": "8", "button": "DOWN", "count": 1}]
    assert [(b["t"][11:16], b["badges"]) for b in stats["badges"]] == [("10:00", 0), ("13:30", 1)]


def test_times_in_another_time_zone(tmp_path):
    path = _database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-27 23:30:00", "2026-12-28 00:10:00", "")])
    stats = compute(path, "Europe/Berlin")
    assert stats["first"].startswith("2026-12-28T00:30:00+01:00")
    assert [h["t"][:16] for h in stats["hours"]] == ["2026-12-28T00:00", "2026-12-28T01:00"]


def test_an_empty_database(tmp_path):
    stats = compute(_database(tmp_path, []))
    assert stats == {"empty": True, "timezone": "UTC"}
    data = render(stats).split('<script type="application/json" id="data">')[1].split("</script>")[0]
    assert json.loads(data) == stats  # the page shows "No calls in this database." for it


def test_the_report_embeds_the_numbers_safely(tmp_path):
    path = _database(tmp_path, [("a" * 32, "sip:</script><b>@x", "2026-12-27 10:00:00", "2026-12-27 10:01:00", "")])
    html = render(compute(path))
    assert "/*DATA*/" not in html
    assert html.count("</script>") == 2, "nothing in the data may end a script element"
    data = html.split('<script type="application/json" id="data">')[1].split("</script>")[0]
    assert json.loads(data)["summary"]["calls"] == 1


def test_the_database_is_only_read(tmp_path):
    path = _database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-27 10:00:00", "2026-12-27 10:01:00", "")])
    before = path.read_bytes()
    compute(path)
    assert path.read_bytes() == before


def test_button_presses_per_hour_as_a_row_per_day(tmp_path):
    path = _database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-26 22:10:00", "2026-12-28 01:00:00", "")], presses=[
        ("a" * 32, "2026-12-26 22:15:00", "5", "queued"),
        ("a" * 32, "2026-12-26 22:20:00", "5", "queued"),
        ("a" * 32, "2026-12-27 13:00:00", "2", "queued"),
        ("a" * 32, "2026-12-27 13:05:00", "3", "unbound"),  # no button press
    ])
    days = compute(path)["days"]
    assert [d["date"] for d in days] == ["2026-12-26", "2026-12-27", "2026-12-28"]
    assert days[0]["presses"] == [None] * 22 + [2, 0]          # the data starts at 22:00
    assert days[1]["presses"] == [0] * 13 + [1] + [0] * 10
    assert days[2]["presses"] == [0, 0] + [None] * 22          # and ends in the 01:00 hour
    assert days[0]["calls"] == [None] * 22 + [1, 0]            # the call started at 22:10
    assert days[1]["calls"] == [0] * 24 and days[2]["calls"] == [0, 0] + [None] * 22


def test_crashes_are_gaps_between_snapshots(tmp_path):
    from datetime import datetime, timezone

    start = datetime(2026, 12, 27, tzinfo=timezone.utc).timestamp()
    made = [start, start + 600, start + 1260, start + 1920 + 1, start + 3600, start + 4200]
    # Received late, all at once after an outage: by when the server got them, that would look like a crash.
    received = ["2026-12-27 00:00:00", "2026-12-27 00:10:00", "2026-12-27 00:40:00", "2026-12-27 00:40:01",
                "2026-12-27 01:00:00", "2026-12-27 01:10:00"]
    path = _database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-27 00:00:00", "2026-12-27 01:10:00", "")],
                     snapshots=[(t, 0) for t in received], client_times=made)
    stats = compute(path)
    # 10 min, 11 min (not more), 11 min 1 s (a crash), 28 min (a crash), 10 min
    assert stats["summary"]["crashes"] == 2
    assert [(c["t"][11:19], round(c["minutes"], 2)) for c in stats["crashes"]] == [("00:21:00", 11.02), ("00:32:01", 27.98)]
    assert compute(path, upload_minutes=30)["summary"]["crashes"] == 0


def test_where_the_player_was(tmp_path):
    from datetime import datetime, timezone

    path = _database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-27 10:00:00", "2026-12-27 11:30:00", "")])
    t0 = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc).timestamp()
    samples = [
        [t0 + 0, 3, 0, 5, 5],     # PALLET TOWN, outside
        [t0 + 1, 3, 0, 5, 6],     # 1 step
        [t0 + 2, 3, 0, 7, 6],     # 2 steps
        [t0 + 3, 4, 3, 6, 4],     # into Oak's lab: a new map, no steps
        [t0 + 4, 4, 3, 6, 5],     # 1 step, indoors
        [t0 + 5, 3, 19, 10, 30],  # ROUTE 1
        [t0 + 6, 3, 19, 10, 50],  # 20 tiles in a second: no walking
        [t0 + 3600, 3, 19, 10, 51],  # an hour later: a gap in the samples, no steps
        [t0 + 3601, 3, 19, 11, 51],  # 1 step, in the 11:00 hour
    ]
    positions = {"every_seconds": 1.0, "samples": samples,
                 "maps": {"3.0": ["PALLET TOWN", False], "4.3": ["PALLET TOWN", True], "3.19": ["ROUTE 1", False]}}
    stats = compute(path, positions=positions)
    places = stats["places"]
    assert places["visited"] == 2 and places["steps"] == 5
    assert places["time"] == [{"place": "PALLET TOWN", "indoors": 2.0, "outdoors": 3.0},
                              {"place": "ROUTE 1", "indoors": 0, "outdoors": 4.0}]
    assert [(j["place"], j["count"]) for j in places["journey"]] == [("PALLET TOWN", 1), ("ROUTE 1", 2)]
    assert stats["days"][0]["steps"][10:12] == [4, 1]
    # Tiles: outdoor maps only, the one with the most time first.
    assert [m["name"] for m in places["maps"]] == ["ROUTE 1", "PALLET TOWN"]
    route = places["maps"][0]
    assert (route["x0"], route["y0"], route["width"], route["height"]) == (10, 30, 2, 22)
    assert route["cells"] == [[10, 30, 1.0], [10, 50, 1.0], [10, 51, 1.0], [11, 51, 1.0]]


def test_without_positions_there_are_no_places(tmp_path):
    stats = compute(_database(tmp_path, [("a" * 32, "sip:1@x", "2026-12-27 10:00:00", "2026-12-27 10:01:00", "")]))
    assert stats["places"] is None and "steps" not in stats["days"][0]
