"""Statistics of a DECT plays Pokémon event, from a copy of the server's database, as one HTML report:

    python -m dpp.stats server.sqlite3 -o report.html [--timezone Europe/Berlin] [--positions positions.json]

The database is opened read-only. The report is self-contained (no network): a summary up front, then
interactive charts, each with a table view. It names no callers, only counts them.

Definitions:
  * a caller is the part of the SIP URI before the @, so sip:2342@94.45.243.200 and sip:2342@voip.eventphone.de
    are one caller;
  * call durations count the calls that ended; a lost call (its client went away) ends with the last thing
    heard from it;
  * a button press is a key a caller pressed that reached the game: keys without a button (3, *, #) and
    presses refused because the input queue was full are counted apart, keys pressed on the client's
    keyboard not at all;
  * a crash is a gap of more than a minute over the upload interval between two snapshots, by the time
    the client made them (a late upload is no crash). A deliberate stop leaves the same gap.

With --positions (written by python -m dpp.replay --positions), the report also tells where the player was:
the time spent in each place the game names, the journey through them, the steps walked, and the tiles
stood on in the most visited outdoor maps.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .input import PHONE_KEYS

_STORED = "%Y-%m-%d %H:%M:%S"  # how the server stores times, in UTC
_USER = re.compile(r"^<?(?:sips?:)?([^@;>]+)@", re.IGNORECASE)

# Histogram bins: (label, upper bound, exclusive); None is open-ended.
DURATION_BINS = [("<1", 60), ("1–2", 120), ("2–5", 300), ("5–10", 600), ("10–30", 1800), ("30–60", 3600),
                 (">60", None)]  # minutes
PRESS_BINS = [("0", 1), ("1–9", 10), ("10–49", 50), ("50–99", 100), ("100–499", 500), ("500+", None)]
CALLS_PER_CALLER_BINS = [("1", 2), ("2", 3), ("3–5", 6), ("6–10", 11), ("> 10", None)]
PLACES_SHOWN = 15  # the rest of the places are summed up as one
MAPS_SHOWN = 4  # outdoor maps with a heatmap of the tiles stood on
MOST_STEPS_PER_SECOND = 10  # more is no walking: a warp within the map, say


def caller_id(uri: str) -> str:
    """Who a SIP URI belongs to, whichever server it came through: the part before the @."""
    match = _USER.match(uri.strip())
    return (match.group(1) if match else uri.strip()).lower()


def _parse(stored: str) -> datetime:
    return datetime.strptime(stored, _STORED).replace(tzinfo=timezone.utc)


def _bin(value: float, bins: list[tuple[str, int | None]]) -> int:
    return next(i for i, (_, upper) in enumerate(bins) if upper is None or value < upper)


@dataclass
class _Call:
    id: str
    caller: str
    start: datetime
    end: datetime | None  # None while open
    lost: bool
    presses: int = 0


def _places(positions: dict, zone: ZoneInfo) -> tuple[dict, Counter]:
    """Where the player was, from python -m dpp.replay --positions; and the steps walked by hour."""
    every = positions["every_seconds"]
    maps = {key: (name, indoors) for key, (name, indoors) in positions["maps"].items()}
    samples = sorted(positions["samples"])
    indoors_s, outdoors_s, first_seen, tiles = Counter(), Counter(), {}, {}
    steps_by_hour, steps = Counter(), 0
    previous = None
    for at, group, number, x, y in samples:
        key = f"{group}.{number}"
        name, indoors = maps.get(key, (f"MAP {key}", False))
        (indoors_s if indoors else outdoors_s)[name] += every
        if name not in first_seen:
            first_seen[name] = at
        if not indoors:
            tiles.setdefault(key, Counter())[x, y] += every
        if previous and previous[1:3] == (group, number) and at - previous[0] <= 2 * every:
            moved = abs(x - previous[3]) + abs(y - previous[4])
            if moved <= MOST_STEPS_PER_SECOND * (at - previous[0]):
                steps += moved
                hour = datetime.fromtimestamp(at, timezone.utc).astimezone(zone).replace(minute=0, second=0, microsecond=0)
                steps_by_hour[hour] += moved
        previous = (at, group, number, x, y)

    totals = Counter(indoors_s) + Counter(outdoors_s)
    ranked = [name for name, _ in totals.most_common()]
    time = [{"place": n, "indoors": indoors_s[n], "outdoors": outdoors_s[n]} for n in ranked[:PLACES_SHOWN]]
    if len(ranked) > PLACES_SHOWN:
        rest = ranked[PLACES_SHOWN:]
        time.append({"place": f"{len(rest)} other places", "indoors": sum(indoors_s[n] for n in rest),
                     "outdoors": sum(outdoors_s[n] for n in rest)})
    journey = [{"t": datetime.fromtimestamp(at, timezone.utc).astimezone(zone).isoformat(), "place": name, "count": i}
               for i, (name, at) in enumerate(sorted(first_seen.items(), key=lambda item: item[1]), 1)]
    busiest = sorted(tiles, key=lambda key: -sum(tiles[key].values()))[:MAPS_SHOWN]
    names = Counter(maps[key][0] for key in busiest)
    heatmaps = []
    for key in busiest:
        cells = tiles[key]
        xs, ys = [x for x, _ in cells], [y for _, y in cells]
        heatmaps.append({"name": maps[key][0] + (f" (map {key})" if names[maps[key][0]] > 1 else ""),
                         "x0": min(xs), "y0": min(ys), "width": max(xs) - min(xs) + 1, "height": max(ys) - min(ys) + 1,
                         "seconds": sum(cells.values()), "cells": [[x, y, t] for (x, y), t in sorted(cells.items())]})
    return {"visited": len(first_seen), "steps": steps, "time": time, "journey": journey, "maps": heatmaps}, steps_by_hour


def compute(database: str | Path, tz: str = "UTC", upload_minutes: float = 10, positions: dict | None = None) -> dict:
    """All the report's numbers, as plain data (also what the report embeds).

    upload_minutes is the clients' upload interval (--upload-interval, DPP_UPLOAD_INTERVAL on the Pi);
    positions is what python -m dpp.replay --positions wrote, if there is one.
    """
    zone = ZoneInfo(tz)
    db = sqlite3.connect(f"file:{Path(database).resolve()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    calls = {
        row["id"]: _Call(row["id"], caller_id(row["uri"]), _parse(row["started_at"]),
                         _parse(row["ended_at"]) if row["ended_at"] else None, row["end_reason"] == "lost")
        for row in db.execute("SELECT k.*, c.uri FROM calls k JOIN callers c ON c.id = k.caller_id")
    }
    presses = db.execute("SELECT call_id, at, key, outcome FROM call_events WHERE kind = 'press'").fetchall()
    snapshots = db.execute("SELECT created_at, metadata FROM snapshots ORDER BY seq").fetchall()
    db.close()

    button_presses = [p for p in presses if p["call_id"] in calls and p["outcome"] == "queued"]
    for press in button_presses:
        calls[press["call_id"]].presses += 1

    times = [c.start for c in calls.values()] + [c.end for c in calls.values() if c.end]
    times += [_parse(p["at"]) for p in presses] + [_parse(s["created_at"]) for s in snapshots]
    if not times:
        return {"empty": True, "timezone": tz}
    first, last = min(times), max(times)

    ended = [c for c in calls.values() if c.end]
    durations = [(c.end - c.start).total_seconds() for c in ended]
    per_call = [c.presses for c in calls.values()]
    per_caller = Counter(c.caller for c in calls.values())

    # Callers on the line: +1 when a call starts, -1 when it ends (an open one lasts to the end of the data).
    changes = sorted([(c.start, 1) for c in calls.values()] + [(c.end or last, -1) for c in calls.values()],
                     key=lambda change: (change[0], change[1]))  # ends before starts at the same second
    hour = first.astimezone(zone).replace(minute=0, second=0, microsecond=0)
    end_hour = last.astimezone(zone).replace(minute=0, second=0, microsecond=0)
    hours = []
    on_line = peak_overall = index = 0
    calls_by_hour = Counter(c.start.astimezone(zone).replace(minute=0, second=0) for c in calls.values())
    presses_by_hour = Counter(_parse(p["at"]).astimezone(zone).replace(minute=0, second=0) for p in button_presses)
    while hour <= end_hour:
        following = hour + timedelta(hours=1)
        while index < len(changes) and changes[index][0] <= hour:  # what holds when the hour starts
            on_line += changes[index][1]
            index += 1
        peak = on_line
        while index < len(changes) and changes[index][0] < following:
            on_line += changes[index][1]
            peak = max(peak, on_line)
            index += 1
        peak_overall = max(peak_overall, peak)
        hours.append({"t": hour.isoformat(), "calls": calls_by_hour[hour], "presses": presses_by_hour[hour],
                      "peak": peak})
        hour = following

    # Calls and button presses as grids: a row per day, from the first day of the data to the last,
    # 24 hours each; None for the hours outside the data.
    first_hour = first.astimezone(zone).replace(minute=0, second=0, microsecond=0)
    days, date = [], first_hour.date()
    while date <= end_hour.date():
        hours_of_day = [datetime(date.year, date.month, date.day, h, tzinfo=zone) for h in range(24)]
        inside = [first_hour <= at <= end_hour for at in hours_of_day]
        days.append({"date": date.isoformat(),
                     "calls": [calls_by_hour[at] if i else None for at, i in zip(hours_of_day, inside)],
                     "presses": [presses_by_hour[at] if i else None for at, i in zip(hours_of_day, inside)]})
        date += timedelta(days=1)

    # Crashes: the snapshots stop for longer than the upload interval (plus a minute) and start again.
    made = sorted(json.loads(s["metadata"]).get("client_time") or _parse(s["created_at"]).timestamp()
                  for s in snapshots)
    limit = (upload_minutes + 1) * 60
    crashes = [{"t": datetime.fromtimestamp(before, timezone.utc).astimezone(zone).isoformat(),
                "minutes": (after - before) / 60}
               for before, after in zip(made, made[1:]) if after - before > limit]

    places, steps_by_hour = _places(positions, zone) if positions else (None, Counter())
    if places:
        for row in days:
            date = datetime.fromisoformat(row["date"])
            row["steps"] = [None if v is None else steps_by_hour[datetime(date.year, date.month, date.day, h, tzinfo=zone)]
                            for h, v in enumerate(row["calls"])]

    keys = Counter(p["key"] for p in button_presses)
    badges = []
    for snapshot in snapshots:
        metadata = json.loads(snapshot["metadata"])
        count = sum(1 for earned in metadata.get("badges", []) if earned)
        if not badges or badges[-1]["badges"] != count:
            badges.append({"t": _parse(snapshot["created_at"]).astimezone(zone).isoformat(), "badges": count})

    def histogram(values, bins):
        counts = Counter(_bin(value, bins) for value in values)
        return [{"label": label, "count": counts[i]} for i, (label, _) in enumerate(bins)]

    return {
        "empty": False,
        "timezone": tz,
        "first": first.astimezone(zone).isoformat(),
        "last": last.astimezone(zone).isoformat(),
        "summary": {
            "calls": len(calls),
            "callers": len(per_caller),
            "total_seconds": sum(durations),
            "longest_seconds": max(durations, default=0),
            "average_seconds": sum(durations) / len(durations) if durations else 0,
            "presses": len(button_presses),
            "most_presses": max(per_call, default=0),
            "average_presses": len(button_presses) / len(calls) if calls else 0,
            "peak_on_line": peak_overall,
            "other_keys": sum(1 for p in presses if p["call_id"] in calls and p["outcome"] == "unbound"),
            "refused": sum(1 for p in presses if p["call_id"] in calls and p["outcome"] == "refused"),
            "ended_calls": len(ended),
            "lost_calls": sum(1 for c in ended if c.lost),
            "open_calls": len(calls) - len(ended),
            "crashes": len(crashes),
        },
        "upload_minutes": upload_minutes,
        "crashes": crashes,
        "days": days,
        "hours": hours,
        "durations": histogram(durations, DURATION_BINS),
        "presses_per_call": histogram(per_call, PRESS_BINS),
        "calls_per_caller": histogram(per_caller.values(), CALLS_PER_CALLER_BINS),
        "keys": [{"key": key, "button": PHONE_KEYS[key].name if key in PHONE_KEYS else key, "count": count}
                 for key, count in keys.most_common()],
        "badges": badges,
        "places": places,
    }


def render(stats: dict) -> str:
    """The report page: the template with the numbers embedded."""
    template = (Path(__file__).parent / "stats_report.html").read_text()
    data = json.dumps(stats).replace("</", "<\\/")  # nothing in the data may end the script element
    return template.replace("/*DATA*/null", data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("database", type=Path, help="a copy of the server's server.sqlite3")
    parser.add_argument("-o", "--output", type=Path, default=Path("report.html"))
    parser.add_argument("--timezone", default="UTC", help="for the times in the report, e.g. Europe/Berlin")
    parser.add_argument("--upload-interval", type=float, default=10, metavar="MINUTES",
                        help="the clients' upload interval, for telling crashes (default: 10)")
    parser.add_argument("--positions", type=Path, metavar="FILE",
                        help="where the player was, from python -m dpp.replay --positions")
    args = parser.parse_args()
    positions = json.loads(args.positions.read_text()) if args.positions else None
    args.output.write_text(render(compute(args.database, args.timezone, args.upload_interval, positions)))
    print(f"wrote {args.output}")


if __name__ == "__main__":
    main()
