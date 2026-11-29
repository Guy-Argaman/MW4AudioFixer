"""Thin helpers around the PipeWire command-line tools (pw-dump, pw-link, pw-metadata, pw-cli)."""

from __future__ import annotations

import ctypes
import json
import math
import signal
import subprocess
import threading
from dataclasses import dataclass, field

SILENCE_DB = -120.0

_libc = ctypes.CDLL(None, use_errno=True)
_PR_SET_PDEATHSIG = 1


def _die_with_parent() -> None:
    _libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)


def spawn(args: list[str], **kwargs) -> subprocess.Popen:
    """Start a helper process that is killed automatically if Voice Boost dies."""
    return subprocess.Popen(args, preexec_fn=_die_with_parent, **kwargs)


def db_to_lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


def lin_to_db(lin: float) -> float:
    return 20.0 * math.log10(lin) if lin > 1e-6 else SILENCE_DB


def dump() -> list[dict]:
    try:
        out = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout
        return json.loads(out) if out.strip() else []
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return []


@dataclass
class Stream:
    id: int
    serial: int
    app: str
    ports: dict[str, int] = field(default_factory=dict)


def _props(obj: dict) -> dict:
    return (obj.get("info") or {}).get("props") or {}


def find_streams(objects: list[dict], match: str) -> list[Stream]:
    """Playback streams whose application name contains `match`, oldest first."""
    streams: dict[int, Stream] = {}
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        props = _props(obj)
        app = str(props.get("application.name", ""))
        if props.get("media.class") != "Stream/Output/Audio" or match.lower() not in app.lower():
            continue
        streams[obj["id"]] = Stream(obj["id"], int(props.get("object.serial", obj["id"])), app)
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Port":
            continue
        info = obj.get("info") or {}
        props = _props(obj)
        stream = streams.get(props.get("node.id"))
        if stream and info.get("direction") == "output":
            channel = str(props.get("audio.channel") or props.get("port.name"))
            stream.ports[channel] = obj["id"]
    return sorted(streams.values(), key=lambda s: s.serial)


def find_node(objects: list[dict], name: str) -> dict | None:
    for obj in objects:
        if obj.get("type") == "PipeWire:Interface:Node" and _props(obj).get("node.name") == name:
            return obj
    return None


def stream_targets(objects: list[dict]) -> dict[int, str]:
    """The `target.object` each stream has been moved to, from the default metadata."""
    targets: dict[int, str] = {}
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Metadata" or obj.get("props", {}).get("metadata.name") != "default":
            continue
        for entry in obj.get("metadata") or []:
            if entry.get("key") == "target.object" and entry.get("value") not in (None, "", -1):
                targets[int(entry["subject"])] = str(entry["value"])
    return targets


def links_from(objects: list[dict], node_id: int) -> set[int]:
    """Ids of the nodes that `node_id`'s outputs are linked to."""
    return {
        (obj.get("info") or {}).get("input-node-id")
        for obj in objects
        if obj.get("type") == "PipeWire:Interface:Link" and (obj.get("info") or {}).get("output-node-id") == node_id
    }


def set_target(stream_id: int, target: str | None) -> None:
    """Move a stream to the sink called `target`, or back to the default output when None."""
    if target is None:
        args = ["pw-metadata", "-d", str(stream_id), "target.object"]
    else:
        args = ["pw-metadata", str(stream_id), "target.object", target]
    subprocess.run(args, capture_output=True, timeout=5)


def link(output_port: int, input_port: str) -> bool:
    result = subprocess.run(["pw-link", str(output_port), input_port], capture_output=True, text=True, timeout=5)
    return result.returncode == 0 or "exists" in result.stderr


class Control:
    """A long-running pw-cli used to change filter settings many times a second."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def set_params(self, node_id: int, params: dict[str, float]) -> None:
        body = " ".join(f'"{name}" {value:.6f}' for name, value in params.items())
        self._send(f"s {node_id} Props {{ params = [ {body} ] }}")

    def _send(self, line: str) -> None:
        with self._lock:
            for _ in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    self._proc = spawn(
                        ["pw-cli"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, text=True,
                    )
                try:
                    self._proc.stdin.write(line + "\n")
                    self._proc.stdin.flush()
                    return
                except (BrokenPipeError, OSError):
                    self._proc = None

    def close(self) -> None:
        with self._lock:
            if self._proc:
                try:
                    self._proc.stdin.close()  # pw-cli exits at end of input
                    self._proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    self._proc.kill()
            self._proc = None
