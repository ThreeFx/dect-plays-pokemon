"""The hotline: a baresip child process takes every call and reports calls and the keys callers press as events.

Callers hear the game: send_audio() passes its sound to baresip's gameaudio module (baresip-modules/), which
plays it into every call.

baresip (built by scripts/build_baresip.sh) registers the SIP account, answers incoming calls by itself and
reports what happens on its JSON control socket (the ctrl_tcp module, netstring framed). A background thread
reads those events; a CALL_DTMF_START event carries the key in "param" and the call in "id".
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

BARESIP = Path(__file__).resolve().parent.parent / "vendor" / "baresip-build" / "baresip"

RESTART_SECONDS = 5  # wait before restarting a baresip that exited
CONNECT_SECONDS = 10  # how long a freshly started baresip may take to open its control socket
# A call that has received no audio for this long is hung up. Phones send audio all the time, even when
# the caller is silent; without this, a phone that vanishes without hanging up stays "on the line" forever.
RTP_TIMEOUT_SECONDS = 60
_AUDIO_DATAGRAM = 4096  # bytes of samples per UDP datagram to baresip's gameaudio module


@dataclass(frozen=True)
class PhoneEvent:
    """Something that happened on the hotline."""

    kind: str  # "connected", "hung_up" or "press"
    call: str | None  # a UUID (hex) for the call, made up when it connected; None for a press from no known call
    uri: str = ""  # connected: the caller's SIP URI
    key: str = ""  # press: "0"-"9", "*", "#" or "A"-"D"
    reason: str = ""  # hung_up: why the call ended
    at: float = field(default_factory=time.time)  # when it happened, Unix time
    id: str = field(default_factory=lambda: uuid.uuid4().hex)


def account_line(account: str) -> str:
    """The accounts-file line for a baresip account, e.g. '<sip:7653@example.org>;auth_pass=secret'.

    Incoming calls are always answered at once, whatever the account says.
    """
    params = [p for p in account.strip().split(";") if not p.strip().startswith("answermode=")]
    return ";".join([*params, "answermode=auto"])


def write_config(
    directory: Path,
    account: str,
    sip_listen: str | None,
    ctrl_port: int,
    net_interface: str | None = None,
    audio_port: int | None = None,
    audio_player: str = "/dev/null",
    rtp_timeout: int = RTP_TIMEOUT_SECONDS,
) -> None:
    """Write a baresip configuration directory (config, accounts, silence.wav) for `baresip -f directory`.

    With audio_port, callers hear what arrives there (see Phone.send_audio); otherwise silence. What
    callers send is written to audio_player, a WAV file, or nowhere.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if audio_port is None:
        # baresip ends a call when it has no audio source, so it plays a moment of silence; at the end of the
        # file the call simply goes on.
        silence = directory / "silence.wav"
        with wave.open(str(silence), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(bytes(1600))
        audio = [f"audio_source aufile,{silence}"]
    else:
        # The game's sound arrives at 16 kHz mono (Emulator.AUDIO_RATE); auresamp converts it for the codec.
        audio = [
            "audio_source gameaudio,game",  # baresip needs module,device; the device is not used
            f"gameaudio_listen 127.0.0.1:{audio_port}",
            "ausrc_srate 16000",
            "ausrc_channels 1",
        ]
    lines = [
        f"ctrl_tcp_listen 127.0.0.1:{ctrl_port}",
        *audio,
        f"audio_player aufile,{audio_player}",
        "call_max_calls 16",
        f"rtp_timeout {rtp_timeout}",
        # By default baresip puts the other calls on hold when it answers one; held callers' keys never arrive.
        "call_hold_other_calls no",
        "statmode_default off",  # no call status line every second on the console
        "module g711.so",
        "module aufile.so",
        *(["module gameaudio.so", "module auresamp.so"] if audio_port is not None else []),
        "module_app account.so",
        "module_app menu.so",
        "module_app ctrl_tcp.so",
    ]
    if sip_listen:
        lines.append(f"sip_listen {sip_listen}")
    if net_interface:
        # An interface name or an IP address; baresip ignores loopback addresses unless named here.
        lines.append(f"net_interface {net_interface}")
    (directory / "config").write_text("\n".join(lines) + "\n")
    accounts = directory / "accounts"
    accounts.touch(mode=0o600)  # may hold the SIP password
    accounts.chmod(0o600)
    accounts.write_text(account_line(account) + "\n")


def free_port(kind: int = socket.SOCK_STREAM) -> int:
    """A port on localhost that is free right now, for TCP or (SOCK_DGRAM) UDP."""
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def split_netstrings(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Split complete netstrings ('5:hello,') off the front of buffer; returns them and the incomplete rest."""
    items = []
    while True:
        length, colon, rest = buffer.partition(b":")
        if not colon:
            return items, buffer
        if not length.isdigit():
            raise ValueError(f"not a netstring: {buffer[:20]!r}")
        size = int(length)
        if len(rest) < size + 1:
            return items, buffer
        if rest[size : size + 1] != b",":
            raise ValueError(f"netstring without trailing comma: {buffer[:20]!r}")
        items.append(rest[:size])
        buffer = rest[size + 1 :]


class Control:
    """One connection to baresip's ctrl_tcp socket: send commands, read events and responses."""

    def __init__(self, port: int, timeout: float = CONNECT_SECONDS):
        deadline = time.monotonic() + timeout
        while True:
            try:
                self._sock = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        self._sock.settimeout(None)
        self._lock = threading.Lock()

    def command(self, name: str, params: str = "") -> None:
        """Send a command, e.g. command("dial", "sip:7653@example.org"); its response arrives among messages()."""
        data = json.dumps({"command": name, "params": params, "token": name}).encode()
        with self._lock:
            self._sock.sendall(b"%d:%s," % (len(data), data))

    def messages(self) -> Iterator[dict]:
        """Every event and command response, until the connection closes."""
        buffer = b""
        while True:
            try:
                data = self._sock.recv(65536)
            except OSError:
                return
            if not data:
                return
            items, buffer = split_netstrings(buffer + data)
            for item in items:
                yield json.loads(item)

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()


class Phone:
    """Runs baresip for one SIP account and reports what happens on the hotline as on_event(PhoneEvent) calls.

    on_event is called on a background thread. Every call that connected gets a hung_up event, also when
    baresip exits or the phone is stopped.
    """

    def __init__(
        self,
        on_event: Callable[[PhoneEvent], object],
        account: str,
        directory: Path,
        sip_listen: str | None = None,
        net_interface: str | None = None,
        binary: Path = BARESIP,
        rtp_timeout: int = RTP_TIMEOUT_SECONDS,
    ):
        self._on_event = on_event
        self._account = account
        self._directory = directory.resolve()  # baresip runs in it, so a relative path would point elsewhere
        self._sip_listen = sip_listen
        self._net_interface = net_interface
        self._binary = binary
        self._rtp_timeout = rtp_timeout
        self._calls: dict[str, str] = {}  # baresip's call id -> our UUID for it, for every answered call
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._process: subprocess.Popen | None = None
        self._control: Control | None = None
        self._thread: threading.Thread | None = None
        self._audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._audio_port: int | None = None  # where the running baresip takes the game's sound

    @property
    def callers(self) -> int:
        """How many calls are connected right now."""
        with self._lock:
            return len(self._calls)

    def send_audio(self, samples: bytes) -> None:
        """Pass on the game's sound: 16-bit mono samples at 16 kHz (Emulator.audio()). Never blocks."""
        port = self._audio_port
        if port is None or not samples:
            return
        for start in range(0, len(samples), _AUDIO_DATAGRAM):
            try:
                self._audio.sendto(samples[start : start + _AUDIO_DATAGRAM], ("127.0.0.1", port))
            except OSError:
                return  # baresip is restarting; callers hear silence meanwhile

    def start(self) -> None:
        if not self._binary.exists():
            raise FileNotFoundError(f"no baresip at {self._binary}; run scripts/build_baresip.sh")
        self._thread = threading.Thread(target=self._run, name="phone", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._audio_port = None
        if self._process and self._process.poll() is None:
            self._process.terminate()
        if self._control:
            self._control.close()
        if self._thread:
            self._thread.join(timeout=5)
        if self._process:
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()

    def handle(self, message: dict) -> None:
        """Act on one message from baresip's control socket."""
        if not message.get("event"):
            if message.get("response") and not message.get("ok"):
                print(f"phone: command {message.get('token')} failed: {message.get('data', '').strip()}")
            return
        kind, call, peer, param = message.get("type"), message.get("id"), message.get("peeruri"), message.get("param")
        if kind == "CALL_DTMF_START" and param:
            with self._lock:
                ours = self._calls.get(call)
            self._on_event(PhoneEvent("press", ours, key=param))
        elif kind == "CALL_ESTABLISHED" and call:
            ours = uuid.uuid4().hex
            with self._lock:
                self._calls[call] = ours
            print(f"phone: call from {peer} connected ({self.callers} on the line)")
            self._on_event(PhoneEvent("connected", ours, uri=peer or ""))
        elif kind == "CALL_CLOSED" and call:
            with self._lock:
                ours = self._calls.pop(call, None)
            if ours:
                print(f"phone: call from {peer} ended: {param} ({self.callers} on the line)")
                self._on_event(PhoneEvent("hung_up", ours, reason=param or ""))
        elif kind in ("REGISTER_OK", "REGISTER_FAIL"):
            print(f"phone: {message.get('accountaor')} {kind.lower().replace('_', ' ')}: {param or ''}".rstrip())

    def _run(self) -> None:
        while not self._stopping.is_set():
            ctrl_port = free_port()
            audio_port = free_port(socket.SOCK_DGRAM)
            write_config(
                self._directory, self._account, self._sip_listen, ctrl_port, self._net_interface, audio_port,
                rtp_timeout=self._rtp_timeout,
            )
            self._audio_port = audio_port
            command = [str(self._binary), "-f", str(self._directory)]
            if shutil.which("setpriv"):
                # Linux ends baresip when this thread goes, even if the client is killed outright; otherwise an
                # orphaned baresip would keep the SIP port, and the restarted client's baresip could not listen.
                command = ["setpriv", "--pdeathsig", "TERM", *command]
            self._process = subprocess.Popen(command, stdin=subprocess.DEVNULL, cwd=self._directory)
            try:
                self._control = Control(ctrl_port)
                for message in self._control.messages():
                    self.handle(message)
            except OSError as error:
                if not self._stopping.is_set():
                    print(f"phone: no connection to baresip: {error}")
            finally:
                if self._control:
                    self._control.close()
                if self._process.poll() is None:
                    self._process.terminate()
                code = self._process.wait()
                with self._lock:
                    lost, self._calls = list(self._calls.values()), {}
                reason = "client stopped" if self._stopping.is_set() else "baresip exited"
                for ours in lost:
                    self._on_event(PhoneEvent("hung_up", ours, reason=reason))
            if not self._stopping.wait(RESTART_SECONDS):
                print(f"phone: baresip exited ({code}), restarting")


def main() -> None:
    """Run only the phone part and print what happens on the hotline: python -m dpp.phone ACCOUNT"""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("account", nargs="?", default=os.environ.get("DPP_SIP_ACCOUNT"))
    parser.add_argument("--sip-listen")
    parser.add_argument("--net-interface")
    parser.add_argument("--data", type=Path, default=Path("data"))
    args = parser.parse_args()
    if not args.account:
        parser.error("give a SIP account or set DPP_SIP_ACCOUNT")
    phone = Phone(print, args.account, args.data / "baresip", args.sip_listen, args.net_interface)
    phone.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        phone.stop()


if __name__ == "__main__":
    main()
