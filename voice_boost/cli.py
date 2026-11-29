"""Command line: start Voice Boost (window or headless), or send a command to the running one."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading

from . import __version__
from .engine import GAME_MATCH, Engine

APP_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def socket_path(prefix: str) -> str:
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir(), f"{prefix}.sock")


def describe(s: dict) -> str:
    if not s["enabled"]:
        return "Voice Boost off"
    duck = f"ducking {-s['duck_db']:.0f} dB" if s["duck"] else "ducking off"
    return (f"Voices {s['voice_db']:+.0f} dB · clarity +{s['clarity_db']:.0f} dB · "
            f"everything else {s['rest_db']:+.0f} dB · {duck}")


class ControlServer(threading.Thread):
    """Accepts one-line commands (`voice +2`, `toggle`, …) from `voice-boost ctl`."""

    def __init__(self, engine: Engine, path: str) -> None:
        super().__init__(daemon=True)
        self.engine = engine
        self.path = path
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if os.path.exists(path):
            os.unlink(path)  # stale socket from a crashed run (callers check for a live one first)
        self.sock.bind(path)
        self.sock.listen(4)

    def run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                words = conn.recv(4096).decode(errors="replace").split()
                try:
                    if words[:1] == ["streams"]:
                        reply = "ok " + json.dumps(self.engine.snapshot()["streams"])
                    elif words[:1] == ["redetect"]:
                        self.engine.redetect()
                        reply = "ok Listening for the voice stream again (game sound is untouched until it's found)"
                    else:
                        reply = "ok " + describe(self.engine.command(words))
                except (ValueError, TypeError) as error:
                    reply = f"error {error}"
                conn.sendall(reply.encode())

    def close(self) -> None:
        self.sock.close()
        if os.path.exists(self.path):
            os.unlink(self.path)


def send(path: str, words: list[str]) -> str | None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect(path)
            sock.sendall(" ".join(words).encode())
            return sock.recv(4096).decode()
    except OSError:
        return None


def notify(text: str) -> None:
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Voice Boost", "-t", "1500", "-h", "string:x-canonical-private-synchronous:voiceboost",
                        "Voice Boost", text], check=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="voice-boost", description="Make character voices louder in Modern Warfare 4.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--headless", action="store_true", help="run without a window (Ctrl+C to stop)")
    parser.add_argument("--match", default=GAME_MATCH, help="part of the game's audio app name (default: %(default)s)")
    parser.add_argument("--output", help="play through this sink instead of the default output")
    parser.add_argument("--prefix", default="voiceboost", help=argparse.SUPPRESS)
    parser.add_argument("--settings", default=os.path.join(APP_DIR, "settings.json"), help="settings file")
    sub = parser.add_subparsers(dest="cmd")
    ctl = sub.add_parser("ctl", help="change the running Voice Boost, e.g. `ctl voice +2` (good for hotkeys)")
    ctl.add_argument("--notify", action="store_true", help="show a desktop notification with the result")
    ctl.add_argument("words", nargs="+", metavar="command",
                     help="voice ±N | clarity ±N | rest ±N | duck N|±N|on|off|toggle | preset NAME | on | off | toggle")
    args = parser.parse_args(argv)
    path = socket_path(args.prefix)

    if args.cmd == "ctl":
        reply = send(path, args.words)
        if reply is None:
            reply = "error Voice Boost isn't running"
        text = reply.split(" ", 1)[1] if " " in reply else reply
        print(text)
        if args.notify:
            notify(text)
        return 0 if reply.startswith("ok") else 1

    if send(path, ["status"]) is not None:
        print("Voice Boost is already running.", file=sys.stderr)
        return 1

    engine = Engine(match=args.match, output=args.output, prefix=args.prefix, settings_path=args.settings)
    engine.start()
    server = ControlServer(engine, path)
    server.start()
    try:
        if args.headless:
            print(f"Voice Boost running ({describe(engine.snapshot()['settings'])}). Ctrl+C to stop.", flush=True)
            stop = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stop.set())
            stop.wait()
            return 0
        from .app import run

        return run(engine, args.prefix)
    finally:
        server.close()
        engine.stop()
