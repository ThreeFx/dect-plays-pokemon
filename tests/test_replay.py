import json
import random
import sqlite3
import zlib
from pathlib import Path

import pytest

pytest.importorskip("flask")

from dpp.emulator import Emulator  # noqa: E402
from dpp.input import Button  # noqa: E402
from dpp.replay import AFTER_PRESS, BEFORE_PRESS, Pick, Segment, history, plan, replay  # noqa: E402
from dpp.server import create_app  # noqa: E402


def _ids(n):
    return f"{n:032x}"


class _Game:
    """Plays with random buttons and stores snapshots in a server database, as the client's uploads would."""

    def __init__(self, path, rom):
        create_app(path, "secret")  # the server's tables
        self.db = sqlite3.connect(path)
        self.db.execute("INSERT INTO clients (id, name, code, token_hash, created_at, last_seen_at) VALUES (1, 'pi', '1', 'x', '', '')")
        self.rom, self.rng, self.n = rom, random.Random(3), 0

    def play(self, emu, frames, parent, corrupt=False, made=None):
        """Play on and store the snapshot that ends it; returns its id. corrupt stores wrong inputs;
        made is when the client made it (Unix time)."""
        inputs, last = [], None
        for _ in range(frames):
            keys = int(self.rng.choice([Button.A, Button.START, Button.DOWN, 0]))
            if keys != last:
                inputs.append((emu.frame, keys))
                last = keys
            emu.run_frame(keys)
        if corrupt:
            inputs = [(frame, int(Button.LEFT)) for frame, _ in inputs]
        self.n += 1
        snapshot = _ids(self.n)
        seq = self.db.execute(
            "INSERT INTO snapshots (id, parent_id, client_id, created_at, frame, metadata, state) VALUES (?, ?, 1, '', ?, ?, ?)",
            (snapshot, parent, emu.frame, json.dumps({"client_time": made} if made else {}),
             zlib.compress(emu.save_state()))).lastrowid
        self.db.executemany("INSERT INTO inputs (snapshot_seq, frame, keys) VALUES (?, ?, ?)",
                            [(seq, frame, keys) for frame, keys in inputs])
        self.db.commit()
        return snapshot


def test_the_game_is_replayed_along_its_history(rom, tmp_path):
    path = tmp_path / "server.sqlite3"
    game = _Game(path, rom)
    emu = Emulator(rom)  # a new game: power-on with an empty save
    root = game.play(emu, 600, None)
    root_state = emu.save_state()
    game.play(emu, 400, root)                                 # rolled back later: not part of the history
    emu.load_state(root_state)
    kept = game.play(emu, 500, root)
    broken = game.play(emu, 300, kept, corrupt=True)          # its inputs do not lead to its snapshot
    last = game.play(emu, 300, broken)

    segments = history(path)
    assert [s.snapshot for s in segments] == [root, kept, broken, last]
    assert [(s.start, s.end) for s in segments] == [(0, 600), (600, 1100), (1100, 1400), (1400, 1700)]

    frames = replay(path, rom, plan(segments, 0, idle_after=None, every=250), workers=2)
    pictures = []
    try:
        while True:
            pictures.append(next(frames)[1])
    except StopIteration as stop:
        results, _ = stop.value
    assert results == {root: "same", kept: "same", broken: "different", last: "same"}
    assert len(pictures) == 1700 // 250  # frames 250, 500, ... 1500 of the history
    assert all(len(p) == Emulator.WIDTH * Emulator.HEIGHT * 4 for p in pictures)

    # The first picture is the screen after 250 frames of the game.
    again, game.rng = Emulator(rom), random.Random(3)
    for _ in range(250):
        again.run_frame(int(game.rng.choice([Button.A, Button.START, Button.DOWN, 0])))
    assert pictures[0] == bytes(again.framebuffer)


def test_a_game_that_started_from_a_state_file_needs_it(rom, tmp_path):
    path = tmp_path / "server.sqlite3"
    game = _Game(path, rom)
    emu = Emulator(rom)
    for _ in range(300):
        emu.run_frame()
    start = emu.save_state()  # like data/start.state.z
    first = game.play(emu, 200, None)
    second = game.play(emu, 200, first)

    def outcomes(**options):
        frames = replay(path, rom, plan(history(path), 0, idle_after=None, every=100), workers=1, **options)
        try:
            while True:
                next(frames)
        except StopIteration as stop:
            return stop.value[0]

    assert outcomes() == {first: "skipped", second: "same"}  # it goes on from the first snapshot
    assert outcomes(start_state=start) == {first: "same", second: "same"}


# ---- the plan: what goes into the time-lapse ---------------------------------------


def _segments(presses, length, pieces=2):
    """A history of `length` frames in `pieces` segments, with button presses at these frames of the history."""
    size, segments = length // pieces, []
    for n in range(pieces):
        start = n * size
        inputs = tuple(x for p in presses if start <= p < start + size for x in ((p, 1), (p + 8, 0)))
        segments.append(Segment(f"{n:032x}", f"{n - 1:032x}" if n else None, start, start + size, inputs, ""))
    return segments


def test_without_idle_stretches_the_play_is_sampled_evenly():
    segments = _segments(range(0, 100_000, 300), 100_000)  # a press every 5 seconds
    picks = plan(segments, 500)
    assert 495 <= len(picks) <= 500 and all(p.skipped is None for p in picks)
    frames = [p.frame for p in picks]
    assert frames == sorted(frames) and len({b - a for a, b in zip(frames, frames[1:])}) == 1
    assert {p.snapshot for p in picks} == {s.snapshot for s in segments}  # picks name the segment they are in


def test_idle_stretches_are_fast_forwarded_in_a_second():
    hour = round(3600 * 59.7275)
    # Play for 10 minutes, then nobody presses anything for 3 hours, then play for 10 minutes again.
    presses = [*range(0, 36_000, 300), *range(36_000 + 3 * hour, 72_000 + 3 * hour, 300)]
    segments = _segments(presses, 72_000 + 3 * hour, pieces=6)
    picks = plan(segments, 300, fps=30)
    fast = [p for p in picks if p.skipped is not None]
    assert len(fast) == 30, "one second at 30 fps"
    assert fast[-1].skipped == pytest.approx((3 * hour - AFTER_PRESS - BEFORE_PRESS + 300) / 59.7275, rel=0.01)
    assert [p.skipped for p in fast] == sorted(p.skipped for p in fast), "spread over the stretch, in order"
    assert 260 <= len(picks) - len(fast) <= 270, "the play gets the rest"
    # Short pauses are play.
    assert all(p.skipped is None for p in plan(_segments(range(0, 100_000, 1500), 100_000), 300))


def test_the_video_starts_and_ends_with_play_when_idle_is_short():
    segments = _segments(range(600, 99_000, 300), 100_000)  # presses from 10 s to the end
    picks = plan(segments, 200)
    assert all(p.skipped is None for p in picks)
    assert picks[0].frame < 1000 and picks[-1].frame > 99_000


def test_fast_forwarded_frames_are_marked():
    import os

    from dpp.replay import WIDTH, HEIGHT, _FastForward

    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    frame = bytes([200, 200, 200, 0]) * (WIDTH * HEIGHT)
    marked = _FastForward()(frame)
    assert len(marked) == len(frame) and marked != frame
    assert marked[: 4 * 10] != frame[: 4 * 10], "dimmed everywhere, not only under the label"


def test_the_replay_records_where_the_player_was(rom, tmp_path):
    from dpp.replay import positions_file

    start = Path(__file__).parent.parent / "data" / "start.state.z"
    if not start.exists():
        pytest.skip("no data/start.state.z (see dpp.start_state)")
    start_state = zlib.decompress(start.read_bytes())  # in Oak's lab, the game running
    path = tmp_path / "server.sqlite3"
    game = _Game(path, rom)
    emu = Emulator(rom)
    emu.load_state(start_state)
    first = game.play(emu, 600, None, made=1_000_010.0)
    game.play(emu, 600, first, made=1_000_020.0)

    segments = history(path)
    frames = replay(path, rom, [], segments, start_state=start_state, workers=1, sample=60)
    try:
        while True:
            next(frames)
    except StopIteration as stop:
        results, positions = stop.value
    assert set(results.values()) == {"same"}
    recorded = positions_file(segments, positions, rom, 60)
    samples = recorded["samples"]
    assert len(samples) == 20  # 1200 frames, one sample a second
    assert recorded["maps"] == {"4.3": ["PALLET TOWN", True]}  # Oak's lab
    times = [s[0] for s in samples]
    assert times == sorted(times) and 1_000_000 <= times[0] and times[-1] <= 1_000_020
    assert recorded["every_seconds"] == pytest.approx(60 / 59.7275)
