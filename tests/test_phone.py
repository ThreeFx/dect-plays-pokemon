import array
import math
import socket
import subprocess
import threading
import time
import wave
from pathlib import Path

import pytest

from dpp.input import Button, InputQueue
from dpp.phone import BARESIP, Control, Phone, account_line, free_port, split_netstrings, write_config


def test_split_netstrings_keeps_incomplete_rest():
    items, rest = split_netstrings(b'2:{},5:hello,3:ab')
    assert items == [b"{}", b"hello"]
    assert rest == b"3:ab"
    items, rest = split_netstrings(rest + b"c,")
    assert items == [b"abc"]
    assert rest == b""


def test_split_netstrings_rejects_garbage():
    with pytest.raises(ValueError):
        split_netstrings(b"x:abc,")
    with pytest.raises(ValueError):
        split_netstrings(b"3:abcd")


def test_account_line_always_answers_automatically():
    assert account_line("<sip:7653@example.org>;auth_pass=pw") == "<sip:7653@example.org>;auth_pass=pw;answermode=auto"
    assert account_line("<sip:7653@example.org>;answermode=manual;regint=60") == (
        "<sip:7653@example.org>;regint=60;answermode=auto"
    )


def _event(kind, call="c1", param=None, peer="sip:2342@example.org"):
    return {"event": True, "class": "call", "type": kind, "id": call, "peeruri": peer, "param": param}


def test_baresip_events_become_phone_events_and_calls_are_counted(tmp_path):
    events = []
    phone = Phone(events.append, "<sip:dpp@example.org>", tmp_path)
    phone.handle(_event("CALL_INCOMING", param="sip:2342@example.org"))
    phone.handle(_event("CALL_ESTABLISHED"))
    phone.handle(_event("CALL_ESTABLISHED", call="c2", peer="sip:4223@example.org"))
    assert phone.callers == 2
    phone.handle(_event("CALL_DTMF_START", param="5"))
    phone.handle(_event("CALL_DTMF_END"))
    phone.handle(_event("CALL_DTMF_START", call="c2", param="2"))
    phone.handle({"response": True, "ok": True, "data": "", "token": "x"})
    phone.handle(_event("CALL_CLOSED", param="Connection reset by peer"))
    assert phone.callers == 1
    phone.handle(_event("CALL_CLOSED", call="never-answered", param="Busy"))
    assert phone.callers == 1

    first, second = events[0].call, events[1].call
    assert first != second and len(first) == 32
    assert [(e.kind, e.call, e.uri, e.key, e.reason) for e in events] == [
        ("connected", first, "sip:2342@example.org", "", ""),
        ("connected", second, "sip:4223@example.org", "", ""),
        ("press", first, "", "5", ""),
        ("press", second, "", "2", ""),
        ("hung_up", first, "", "", "Connection reset by peer"),
    ]
    assert len({e.id for e in events}) == len(events)


def _wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


class _Caller:
    """A second baresip that calls the hotline and presses keys, like a phone would; it records what it hears."""

    def __init__(self, directory, name):
        self.port = free_port()
        ctrl_port = free_port()
        self.heard = directory / "heard.wav"
        # Like a real phone, it sends audio all the time: the gameaudio source sends silence while nothing arrives.
        write_config(directory, f"<sip:{name}@127.0.0.1:{self.port}>;regint=0", f"127.0.0.1:{self.port}", ctrl_port,
                     net_interface="127.0.0.1", audio_port=free_port(socket.SOCK_DGRAM), audio_player=str(self.heard))
        self.process = subprocess.Popen([str(BARESIP), "-f", str(directory)], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.control = Control(ctrl_port)
        self.established = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for message in self.control.messages():
            if message.get("type") == "CALL_ESTABLISHED":
                self.established.set()

    def close(self):
        self.control.close()
        self.process.terminate()
        self.process.wait(timeout=5)


@pytest.mark.skipif(not BARESIP.exists(), reason="no baresip (run scripts/build_baresip.sh)")
def test_calls_are_answered_and_keys_reach_the_input_queue(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a relative directory, like the client's default data/baresip
    inputs = InputQueue()
    pressed = []
    events = []

    def on_event(event):
        events.append(event)
        if event.kind == "press":
            pressed.append(event.key)
            inputs.press_phone_key(event.key)

    port = free_port()
    phone = Phone(on_event, f"<sip:dpp@127.0.0.1:{port}>;regint=0", Path("hotline"), f"127.0.0.1:{port}",
                  net_interface="127.0.0.1")
    phone.start()
    callers = [_Caller(tmp_path / f"caller{n}", f"caller{n}") for n in range(2)]
    try:
        for caller in callers:
            caller.control.command("dial", f"sip:dpp@127.0.0.1:{port}")
        assert all(caller.established.wait(10) for caller in callers), "the hotline did not answer"
        assert _wait_for(lambda: phone.callers == 2)

        callers[0].control.command("sndcode", "5")
        assert _wait_for(lambda: pressed == ["5"])
        callers[1].control.command("sndcode", "2")
        assert _wait_for(lambda: pressed == ["5", "2"])
        callers[0].control.command("sndcode", "3")  # unbound: reported, but no button
        assert _wait_for(lambda: len(pressed) == 3)

        mask = Button(0)
        for _ in range(60):
            mask |= inputs.next_frame()
        assert mask == Button.A | Button.UP

        callers[0].control.command("hangup")
        assert _wait_for(lambda: phone.callers == 1)
    finally:
        for caller in callers:
            caller.close()
        phone.stop()
    assert phone.callers == 0
    # Every call that connected ended, either hung up by the caller or when the phone stopped.
    connected = {e.call for e in events if e.kind == "connected"}
    assert len(connected) == 2
    assert sorted(e.call for e in events if e.kind == "hung_up") == sorted(connected)


def _tone(heard: Path) -> tuple[float, float]:
    """Loudness (RMS) and frequency of a recording, leaving out its first half second."""
    with wave.open(str(heard)) as recording:
        rate = recording.getframerate()
        samples = array.array("h")
        samples.frombytes(recording.readframes(recording.getnframes()))
    samples = samples[rate // 2 :]
    if not samples:
        return 0.0, 0.0
    rms = math.sqrt(sum(x * x for x in samples) / len(samples))
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)
    return rms, crossings * rate / len(samples)


@pytest.mark.skipif(not BARESIP.exists(), reason="no baresip (run scripts/build_baresip.sh)")
def test_every_caller_hears_the_game(tmp_path):
    port = free_port()
    phone = Phone(lambda event: None, f"<sip:dpp@127.0.0.1:{port}>;regint=0", tmp_path / "hotline", f"127.0.0.1:{port}",
                  net_interface="127.0.0.1")
    phone.start()
    callers = [_Caller(tmp_path / f"caller{n}", f"caller{n}") for n in range(2)]
    playing = threading.Event()

    def play():  # a 440 Hz tone, sent the way the client sends the game's sound: about one frame at a time
        rate, chunk, sent = 16000, 268, 0
        start = time.monotonic()
        while not playing.is_set():
            samples = array.array("h", (int(8000 * math.sin(2 * math.pi * 440 * (sent + i) / rate)) for i in range(chunk)))
            phone.send_audio(samples.tobytes())
            sent += chunk
            time.sleep(max(0.0, start + sent / rate - time.monotonic()))

    player = threading.Thread(target=play, daemon=True)
    player.start()
    try:
        for caller in callers:
            caller.control.command("dial", f"sip:dpp@127.0.0.1:{port}")
        assert all(caller.established.wait(10) for caller in callers), "the hotline did not answer"
        time.sleep(2.5)
        for caller in callers:
            caller.control.command("hangup")
        assert _wait_for(lambda: phone.callers == 0)
    finally:
        playing.set()
        for caller in callers:
            caller.close()
        phone.stop()
    for caller in callers:
        rms, frequency = _tone(caller.heard)
        assert rms > 1000, f"{caller.heard} is (nearly) silent: RMS {rms:.0f}"
        assert 420 < frequency < 460, f"{caller.heard} has {frequency:.0f} Hz instead of 440"


@pytest.mark.skipif(not BARESIP.exists(), reason="no baresip (run scripts/build_baresip.sh)")
def test_a_call_whose_phone_vanished_is_hung_up(tmp_path):
    import os
    import signal

    events = []
    port = free_port()
    phone = Phone(events.append, f"<sip:dpp@127.0.0.1:{port}>;regint=0", tmp_path / "hotline", f"127.0.0.1:{port}",
                  net_interface="127.0.0.1", rtp_timeout=3)
    phone.start()
    callers = [_Caller(tmp_path / f"caller{n}", f"caller{n}") for n in range(2)]
    try:
        for caller in callers:
            caller.control.command("dial", f"sip:dpp@127.0.0.1:{port}")
        assert all(caller.established.wait(10) for caller in callers), "the hotline did not answer"
        assert _wait_for(lambda: phone.callers == 2)
        time.sleep(1)  # audio has flowed both ways

        # The first caller's phone vanishes: no more audio, and no hang-up either.
        os.kill(callers[0].process.pid, signal.SIGSTOP)
        assert _wait_for(lambda: phone.callers == 1, timeout=10), "the vanished call is still on the line"
        hung_up = [e for e in events if e.kind == "hung_up"]
        assert len(hung_up) == 1 and "rtp" in hung_up[0].reason
        time.sleep(4)
        assert phone.callers == 1, "the caller who is still there stays on the line"
        os.kill(callers[0].process.pid, signal.SIGCONT)
    finally:
        for caller in callers:
            caller.close()
        phone.stop()
