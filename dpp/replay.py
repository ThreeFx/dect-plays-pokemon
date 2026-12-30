"""Replay a DECT plays Pokémon game from the button presses the server stored, as a time-lapse:

    python -m dpp.replay server.sqlite3 --mp4 timelapse.mp4         # needs ffmpeg
    python -m dpp.replay server.sqlite3 --gif timelapse.gif --length 15
    python -m dpp.replay server.sqlite3 --png frames/                # one PNG per frame of the time-lapse
    python -m dpp.replay server.sqlite3 --raw frames.raw             # raw 240x160 RGBX video, for ffmpeg

The game's history is the chain of snapshots from the most recent one back to where it started; every
snapshot holds the key mask changes since its parent. Each such segment is replayed from its parent's
stored state (the first from power-on, as a new game starts, or from --start-state) and checked against
the snapshot it leads to; a segment that does not come out the same is reported and the replay goes on from
the stored snapshot. Segments are replayed in parallel.

The time-lapse spends its time on play: a stretch without button presses for --idle-after seconds or more
(nights, a game left alone) is fast-forwarded through in at most --idle-seconds, dimmed, with ▶▶. The rest is sampled evenly, as many frames as make --length seconds at --fps
(or every --every-th frame).

With --positions, the replay also records where the player was, once a second of play, with the places the
game names (from the ROM), for the statistics report (python -m dpp.stats --positions).
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import zlib
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .emulator import Emulator
from .firered import Rom, read_places, read_position

WIDTH, HEIGHT = Emulator.WIDTH, Emulator.HEIGHT
# Around each button press, the game counts as being played: a moment before, and longer after (a press
# sets things going: walking, a menu, a battle turn).
BEFORE_PRESS, AFTER_PRESS = round(2 * Emulator.FPS), round(8 * Emulator.FPS)


@dataclass(frozen=True)
class Segment:
    """Frames start..end, played from the parent's state (None: power-on or --start-state) with these inputs."""

    snapshot: str  # the snapshot it ends in
    parent: str | None
    start: int  # frame
    end: int
    inputs: tuple[tuple[int, int], ...]  # (frame, key mask) changes
    created_at: str
    made: float = 0.0  # when the client made the snapshot, Unix time (the server's receipt for older ones)


def _received(created_at: str) -> float:
    """When the server received a snapshot, Unix time; 0 if it does not say."""
    try:
        return datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def history(database: str | Path, last: str | None = None) -> list[Segment]:
    """The segments from the start of the game to the most recent snapshot (or to `last`), oldest first."""
    db = sqlite3.connect(f"file:{Path(database).resolve()}?mode=ro", uri=True)
    rows = {row[1]: row for row in db.execute("SELECT seq, id, parent_id, frame, created_at, metadata FROM snapshots")}
    if not rows:
        return []
    snapshot = last or max(rows.values())[1]
    chain = []
    while snapshot in rows:
        chain.append(rows[snapshot])
        snapshot = rows[snapshot][2]
    chain.reverse()
    segments = []
    for seq, snapshot_id, parent, frame, created_at, metadata in chain:
        inputs = tuple(db.execute("SELECT frame, keys FROM inputs WHERE snapshot_seq = ? ORDER BY frame", (seq,)))
        start = rows[parent][3] if parent in rows else (inputs[0][0] if inputs else frame)
        made = json.loads(metadata).get("client_time") or _received(created_at)
        segments.append(Segment(snapshot_id, parent if parent in rows else None, start, frame, inputs, created_at, made))
    db.close()
    return segments


@dataclass(frozen=True)
class Pick:
    """A frame of the history to put in the time-lapse. While fast-forwarding through an idle stretch,
    skipped is how much of it (in seconds of play) lies behind this frame, else None."""

    snapshot: str  # the segment's
    frame: int
    skipped: float | None = None


def plan(segments: list[Segment], frames: int, idle_after: float | None = 30, idle_seconds: float = 1,
         fps: float = 30, every: int | None = None) -> list[Pick]:
    """Which frames of the history make a time-lapse of about `frames` frames (or every `every`-th of the play).

    With idle_after, stretches of at least that many seconds without a button press get no more than
    idle_seconds of the time-lapse each, at fps; the play gets the rest, evenly.
    """
    offsets, total = [], 0  # where each segment starts in the history, counted in frames
    for segment in segments:
        offsets.append(total)
        total += segment.end - segment.start
    if not total:
        return []
    # Play: around every button press (a key mask change to something held), merged when the gaps are short.
    play = []
    if idle_after is None:
        play = [(0, total)]
    else:
        gap = idle_after * Emulator.FPS
        for offset, segment in zip(offsets, segments):
            for frame, keys in segment.inputs:
                if not keys:
                    continue
                at = offset + frame - segment.start
                start, end = max(0, at - BEFORE_PRESS), min(total, at + AFTER_PRESS)
                if play and start - play[-1][1] < gap:
                    play[-1] = (play[-1][0], max(play[-1][1], end))
                else:
                    play.append((start, end))
        if play and play[0][0] < gap:
            play[0] = (0, play[0][1])
        if play and total - play[-1][1] < gap:
            play[-1] = (play[-1][0], total)
    idle, previous = [], 0
    for start, end in play:
        if start > previous:
            idle.append((previous, start))
        previous = end
    if previous < total:
        idle.append((previous, total))

    played = sum(end - start for start, end in play)
    per_idle = max(1, round(idle_seconds * fps))
    if every is None:
        room = frames - per_idle * len(idle)
        if room < frames / 2 and idle:  # the idle stretches would take more than half: make them shorter
            per_idle = max(1, int(frames / 2 / len(idle)))
            room = frames - per_idle * len(idle)
        every = max(1, math.ceil(played / max(room, 1)))

    positions = []  # (position in the history, frames of the idle stretch behind it or None)
    for start, end in play:  # every `every`-th frame of the history, as far as it is play
        positions += [(p, None) for p in range((start // every + 1) * every, end + 1, every)]
    for start, end in idle:
        count = min(per_idle, max(1, (end - start) // every))
        positions += [(start + round((i + 1) * (end - start) / count), round((i + 1) * (end - start) / count))
                      for i in range(count)]
    picks = []
    for position, behind in sorted(set(positions)):
        if not 1 <= position <= total:
            continue
        index = bisect.bisect_left(offsets, position) - 1
        segment = segments[index]
        picks.append(Pick(segment.snapshot, segment.start + position - offsets[index],
                          None if behind is None else behind / Emulator.FPS))
    return picks


def _ram(emu: Emulator) -> str:
    """What decides whether two runs came out the same: the game's whole working memory."""
    return hashlib.sha1(emu.read(0x02000000, 0x40000) + emu.read(0x03000000, 0x8000)).hexdigest()


# Each worker process keeps its emulators (one to play, one to load the snapshot to compare with).
_worker: dict = {}


def _init_worker(rom: str, database: str, start_state: bytes | None) -> None:
    _worker.update(rom=rom, play=Emulator(rom), check=Emulator(rom), database=database, start_state=start_state)


def _state(snapshot: str) -> bytes:
    db = sqlite3.connect(f"file:{_worker['database']}?mode=ro", uri=True)
    (state,) = db.execute("SELECT state FROM snapshots WHERE id = ?", (snapshot,)).fetchone()
    db.close()
    return zlib.decompress(state)


def _replay(job: tuple[Segment, list[int], int]) -> tuple[str, str, list[bytes], list]:
    """Play one segment, keeping the frames whose numbers are in `keep`; returns how it went, those frames
    and, every `sample` frames (0: never), where the player was: (frame, map group, map number, x, y).

    The result is "same", "different" (not what the snapshot holds), or "skipped": the start is unknown,
    so its frames and positions come from nothing (empty lists) and the replay goes on from the snapshot.
    """
    segment, keep, sample = job
    emu = _worker["play"]
    if segment.parent:
        emu.load_state(_state(segment.parent))
    elif _worker["start_state"] is not None:
        emu.load_state(_worker["start_state"])
    else:
        emu = _worker["play"] = Emulator(_worker["rom"])  # power-on with an empty save, as a new game starts
    if emu.frame != segment.start:
        return segment.snapshot, "skipped", [], []
    changes, keys, wanted, frames, positions = dict(segment.inputs), 0, set(keep), [], []
    while emu.frame < segment.end:
        keys = changes.get(emu.frame, keys)
        emu.run_frame(keys)
        if emu.frame in wanted:
            frames.append(bytes(emu.framebuffer))
        if sample and emu.frame % sample == 0 and (position := read_position(emu)) is not None:
            positions.append((emu.frame, *position))
    check = _worker["check"]
    check.load_state(_state(segment.snapshot))
    return segment.snapshot, "same" if _ram(emu) == _ram(check) else "different", frames, positions


def replay(database: str | Path, rom: str | Path, picks: list[Pick], segments: list[Segment] | None = None,
           start_state: bytes | None = None, workers: int | None = None, progress=None, sample: int = 0):
    """Yield (pick, frame) for the picks, frames as RGBX bytes of WIDTH x HEIGHT, in order; then return how
    each segment went ("same", "different" or "skipped": a skipped segment yields none of its picks) and,
    every `sample` frames, where the player was: {snapshot: [(frame, map group, map number, x, y)]}."""
    segments = segments if segments is not None else history(database)
    by_segment: dict[str, list[Pick]] = {}
    for pick in picks:
        by_segment.setdefault(pick.snapshot, []).append(pick)
    jobs = [(segment, [p.frame for p in by_segment.get(segment.snapshot, [])], sample) for segment in segments]
    results, positions = {}, {}
    with ProcessPoolExecutor(workers or os.cpu_count(), initializer=_init_worker,
                             initargs=(str(rom), str(Path(database).resolve()), start_state)) as pool:
        for done, (snapshot, outcome, frames, where) in enumerate(pool.map(_replay, jobs), 1):
            results[snapshot], positions[snapshot] = outcome, where
            if progress:
                progress(done, len(jobs), outcome)
            yield from zip(by_segment.get(snapshot, []) if frames else [], frames)
    return results, positions


def positions_file(segments: list[Segment], positions: dict, rom: str | Path, every: int) -> dict:
    """What --positions writes: the samples with the time they happened, and the places of the maps in them.

    A sample's time is interpolated between its segment's start (its parent snapshot) and end."""
    places = read_places(Rom(rom))
    made = {s.snapshot: s.made for s in segments}
    samples, maps = [], set()
    for segment in segments:
        length = segment.end - segment.start
        begin = made.get(segment.parent) or segment.made - length / Emulator.FPS
        for frame, group, number, x, y in positions.get(segment.snapshot, []):
            at = begin + (segment.made - begin) * (frame - segment.start) / max(length, 1)
            samples.append([round(at, 1), group, number, x, y])
            maps.add((group, number))
    return {
        "every_seconds": every / Emulator.FPS,
        "maps": {f"{g}.{n}": [places[g, n].name, places[g, n].indoors] if (g, n) in places else [f"MAP {g}.{n}", False]
                 for g, n in sorted(maps)},
        "samples": samples,
    }


class _FastForward:
    """Marks a frame of an idle stretch: dimmed, with ▶▶ in the top right corner."""

    def __init__(self):
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")  # no greeting among the progress messages
        import pygame

        self.pygame = pygame

    def __call__(self, frame: bytes) -> bytes:
        pg = self.pygame
        image = pg.Surface((WIDTH, HEIGHT))
        image.blit(pg.image.frombuffer(frame, (WIDTH, HEIGHT), "RGBX"), (0, 0))
        shade = pg.Surface((WIDTH, HEIGHT))
        shade.set_alpha(90)
        image.blit(shade, (0, 0))
        x, y = WIDTH - 26, 6  # the box's top left corner
        pg.draw.rect(image, (16, 16, 24), pg.Rect(x, y, 20, 14), border_radius=3)
        for dx in (4, 11):  # two triangles: ▶▶
            pg.draw.polygon(image, (255, 255, 255), [(x + dx, y + 3), (x + dx, y + 11), (x + dx + 6, y + 7)])
        return pg.image.tobytes(image, "RGBX")


def _ffmpeg(*arguments: str, stdin=None) -> subprocess.Popen:
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is needed for --mp4 and --gif (on Debian: apt install ffmpeg).")
    return subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *arguments], stdin=stdin)


def _raw_input(fps: float) -> list[str]:
    """ffmpeg's arguments for reading this script's frames."""
    return ["-f", "rawvideo", "-pix_fmt", "rgb0", "-s", f"{WIDTH}x{HEIGHT}", "-r", str(fps)]


class _Mp4:
    """H.264, scaled up with sharp pixels; the frames go straight into ffmpeg."""

    def __init__(self, path: Path, fps: float, scale: int):
        self.process = _ffmpeg(*_raw_input(fps), "-i", "-", "-vf", f"scale=iw*{scale}:ih*{scale}:flags=neighbor",
                               "-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p",
                               "-movflags", "+faststart", str(path), stdin=subprocess.PIPE)

    def write(self, frame: bytes) -> None:
        self.process.stdin.write(frame)

    def close(self) -> None:
        self.process.stdin.close()
        if self.process.wait():
            sys.exit("ffmpeg failed to write the video.")


class _Gif:
    """A GIF with a palette made for it: the frames wait in a file beside it, then ffmpeg reads them twice."""

    def __init__(self, path: Path, fps: float, scale: int):
        self.path, self.fps, self.scale = path, fps, scale
        self.frames_path = path.with_name(path.name + ".frames.raw")
        self.frames = open(self.frames_path, "wb")

    def write(self, frame: bytes) -> None:
        self.frames.write(frame)

    def close(self) -> None:
        self.frames.close()
        palette = self.path.with_name(self.path.name + ".palette.png")
        try:
            for arguments in (
                [*_raw_input(self.fps), "-i", str(self.frames_path), "-vf", "palettegen=stats_mode=diff", str(palette)],
                [*_raw_input(self.fps), "-i", str(self.frames_path), "-i", str(palette), "-lavfi",
                 f"paletteuse=dither=none,scale=iw*{self.scale}:ih*{self.scale}:flags=neighbor", str(self.path)],
            ):
                if _ffmpeg(*arguments).wait():
                    sys.exit("ffmpeg failed to write the GIF.")
        finally:
            self.frames_path.unlink(missing_ok=True)
            palette.unlink(missing_ok=True)


class _Png:
    def __init__(self, directory: Path):
        os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")  # no greeting among the progress messages
        import pygame

        self.pygame, self.directory, self.n = pygame, directory, 0
        directory.mkdir(parents=True, exist_ok=True)

    def write(self, frame: bytes) -> None:
        self.n += 1
        image = self.pygame.image.frombuffer(frame, (WIDTH, HEIGHT), "RGBX")
        self.pygame.image.save(image, str(self.directory / f"{self.n:06}.png"))

    def close(self) -> None:
        pass


class _Raw:
    def __init__(self, target: str):
        self.sink = sys.stdout.buffer if target == "-" else open(target, "wb")

    def write(self, frame: bytes) -> None:
        self.sink.write(frame)

    def close(self) -> None:
        if self.sink is not sys.stdout.buffer:
            self.sink.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("database", type=Path, help="a copy of the server's server.sqlite3")
    parser.add_argument("--rom", type=Path, default=Path("pokemon-firered.gba"))
    parser.add_argument("--start-state", type=Path, help="the state the first segment started from, if not power-on")
    parser.add_argument("--last", metavar="SNAPSHOT", help="end at this snapshot (default: the most recent one)")
    parser.add_argument("--every", type=int, help="keep every so many frames of play (default: from --length and --fps)")
    parser.add_argument("--idle-after", type=float, default=30, metavar="SECONDS",
                        help="a stretch without button presses this long is fast-forwarded (default: 30; 0: never)")
    parser.add_argument("--idle-seconds", type=float, default=1, metavar="SECONDS",
                        help="the most time-lapse an idle stretch gets (default: 1)")
    parser.add_argument("--length", type=float, default=180, help="seconds of time-lapse to make (default: 180)")
    parser.add_argument("--fps", type=float, default=30, help="frames per second of the time-lapse (default: 30)")
    parser.add_argument("--scale", type=int, default=4, help="enlarge the 240x160 picture so many times (default: 4)")
    parser.add_argument("--workers", type=int, help="processes (default: one per CPU)")
    parser.add_argument("--positions", type=Path, metavar="FILE",
                        help="also record where the player was, once a second of play, for python -m dpp.stats")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--mp4", type=Path, metavar="FILE", help="write an H.264 video (needs ffmpeg)")
    output.add_argument("--gif", type=Path, metavar="FILE", help="write an animated GIF (needs ffmpeg; best short)")
    output.add_argument("--png", type=Path, metavar="DIR", help="write the frames as DIR/000001.png and so on")
    output.add_argument("--raw", metavar="FILE", help="write the frames as raw 240x160 RGBX video ('-': stdout)")
    args = parser.parse_args()
    if not (args.mp4 or args.gif or args.png or args.raw or args.positions):
        parser.error("give an output: --mp4, --gif, --png, --raw, or --positions")

    segments = history(args.database, args.last)
    if not segments:
        sys.exit("No snapshots in this database.")
    total = sum(s.end - s.start for s in segments)
    picks = plan(segments, round(args.length * args.fps), args.idle_after or None, args.idle_seconds, args.fps, args.every)
    fast = [p for p in picks if p.skipped is not None]
    print(f"{len(segments)} segments, {total:,} frames ({total / Emulator.FPS / 3600:.1f} h of play): "
          f"{len(picks):,} frames of time-lapse, {len(fast):,} of them fast-forwarding", file=sys.stderr)
    start_state = zlib.decompress(args.start_state.read_bytes()) if args.start_state else None

    if args.gif and len(picks) / args.fps > 30:
        print("  (a GIF of more than half a minute gets big: consider --mp4, or a smaller --length)", file=sys.stderr)
    if not (args.mp4 or args.gif or args.png or args.raw):  # positions only
        picks, fast, output = [], [], None
    elif args.mp4:
        output = _Mp4(args.mp4, args.fps, args.scale)
    elif args.gif:
        output = _Gif(args.gif, args.fps, args.scale)
    elif args.png:
        output = _Png(args.png)
    else:
        output = _Raw(args.raw)

    began = time.monotonic()

    def progress(done, count, outcome):
        if outcome != "same" or done == count or done % 10 == 0:
            rate = done / (time.monotonic() - began)
            print(f"  segment {done}/{count}: {outcome}, about {(count - done) / rate / 60:.0f} min to go",
                  file=sys.stderr)

    sample = round(Emulator.FPS) if args.positions else 0
    frames = replay(args.database, args.rom, picks, segments, start_state, args.workers, progress, sample)
    mark = _FastForward() if fast else None
    written = 0
    try:
        while True:
            pick, frame = next(frames)
            output.write(frame if pick.skipped is None else mark(frame))
            written += 1
    except StopIteration as stop:
        results, positions = stop.value
    if output:
        output.close()
    if args.positions:
        recorded = positions_file(segments, positions, args.rom, sample)
        args.positions.write_text(json.dumps(recorded))
        print(f"recorded {len(recorded['samples']):,} positions on {len(recorded['maps'])} maps in {args.positions}",
              file=sys.stderr)
    outcomes = [results[s.snapshot] for s in segments]
    print(f"wrote {written:,} frames; segments the same as their snapshot: {outcomes.count('same')}, "
          f"different: {outcomes.count('different')}, skipped (start unknown): {outcomes.count('skipped')}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
