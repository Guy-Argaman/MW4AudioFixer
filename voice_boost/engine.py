"""Finds the game's audio streams, routes the voice stream through the boost filter, and runs auto-ducking."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field, fields

from . import pw
from .filters import REST_GAIN, VOICE_CLARITY, VOICE_GAIN, Filters
from .meter import Meter, VoiceStats, pick_voice_rank

GAME_MATCH = "Modern Warfare"
ROLES = ("voices", "rest", "off")

LIMITS = {
    "voice_db": (-12.0, 30.0),
    "clarity_db": (0.0, 12.0),
    "rest_db": (-30.0, 6.0),
    "duck_db": (-24.0, 0.0),
}

PRESETS = {
    "subtle": dict(voice_db=4.0, clarity_db=2.0, rest_db=0.0, duck=True, duck_db=-4.0),
    "clear": dict(voice_db=8.0, clarity_db=4.0, rest_db=-2.0, duck=True, duck_db=-8.0),
    "max": dict(voice_db=14.0, clarity_db=6.0, rest_db=-4.0, duck=True, duck_db=-14.0),
    "off": dict(voice_db=0.0, clarity_db=0.0, rest_db=0.0, duck=False, duck_db=-8.0),
}


@dataclass
class Settings:
    enabled: bool = True
    voice_db: float = 8.0
    clarity_db: float = 4.0
    rest_db: float = -2.0
    duck: bool = True
    duck_db: float = -8.0
    # Which of the game's streams (counted in the order the game opened them) carries what.
    roles: dict[str, str] = field(default_factory=dict)
    roles_chosen_by: str = "auto"  # "auto" until the user picks a role by hand

    @classmethod
    def load(cls, path: str) -> "Settings":
        try:
            with open(path) as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError):
            return cls()
        known = {f.name for f in fields(cls)}
        settings = cls(**{k: v for k, v in raw.items() if k in known})
        settings.clamp()
        return settings

    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(asdict(self), f, indent=2)
        os.replace(tmp, path)

    def clamp(self) -> None:
        for name, (lo, hi) in LIMITS.items():
            setattr(self, name, float(min(hi, max(lo, getattr(self, name)))))


class Ducker:
    """Smoothly lowers everything else while someone is talking."""

    def __init__(self, attack: float = 0.08, release: float = 0.6, hold: float = 0.35) -> None:
        self.attack, self.release, self.hold = attack, release, hold
        self.db = 0.0
        self._hold_left = 0.0

    def update(self, talking: bool, depth_db: float, dt: float) -> float:
        self._hold_left = self.hold if talking else max(0.0, self._hold_left - dt)
        target = depth_db if self._hold_left > 0 else 0.0
        tau = self.attack if target < self.db else self.release
        self.db += (target - self.db) * (1.0 - math.exp(-dt / tau))
        return self.db


def parse_command(words: list[str], settings: Settings) -> dict:
    """Turn a control command like `voice +2` or `duck toggle` into settings changes."""
    if not words:
        raise ValueError("empty command")
    head, args = words[0].lower(), words[1:]
    if head == "status":
        return {}
    if head in ("on", "off"):
        return {"enabled": head == "on"}
    if head == "toggle":
        return {"enabled": not settings.enabled}
    if head == "preset":
        if not args or args[0] not in PRESETS:
            raise ValueError(f"presets: {', '.join(PRESETS)}")
        return dict(PRESETS[args[0]])
    if head == "duck" and args and args[0] in ("on", "off", "toggle"):
        return {"duck": (not settings.duck) if args[0] == "toggle" else args[0] == "on"}
    if head == "duck" and len(args) == 1:
        # Ducking is spoken of as "how much quieter": `duck 8` = 8 dB quieter, `duck +2` = 2 dB more.
        text = args[0]
        if text[0] in "+-":
            return {"duck_db": settings.duck_db - float(text)}
        return {"duck_db": -abs(float(text))}
    names = {"voice": "voice_db", "voices": "voice_db", "clarity": "clarity_db", "rest": "rest_db"}
    if head in names and len(args) == 1:
        name, text = names[head], args[0]
        value = float(text)
        if text[0] in "+-":
            value += getattr(settings, name)  # relative step: `voice +2`
        return {name: value}
    raise ValueError(f"unknown command: {' '.join(words)}")


class Engine:
    POLL_SECONDS = 1.0
    DUCK_SECONDS = 0.025

    def __init__(self, match: str = GAME_MATCH, output: str | None = None, prefix: str = "voiceboost",
                 settings_path: str | None = None) -> None:
        self.match = match
        self.settings_path = settings_path
        self.settings = Settings.load(settings_path) if settings_path else Settings()
        self.filters = Filters(prefix, output)
        self.control = pw.Control()
        self.ducker = Ducker()
        self.streams: list[pw.Stream] = []
        self.meters: dict[int, Meter] = {}
        self.filters_ok = False
        self._sink_ids: dict[str, int] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._dirty = False
        self._sent_rest_db: float | None = None
        self._threads: list[threading.Thread] = []

    # ---- lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        self.filters_ok = self.filters.start()
        self._poll_once()
        for target in (self._poll_loop, self._duck_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=3)
        with self._lock:
            targets = pw.stream_targets(pw.dump())
            ours = {self.filters.voices_name, self.filters.rest_name}
            for stream in self.streams:
                if targets.get(stream.id) in ours:
                    pw.set_target(stream.id, None)  # back to the normal output
            for meter in self.meters.values():
                meter.close()
            self.meters.clear()
            self.filters.stop()
            self.control.close()
            self._save()

    # ---- settings --------------------------------------------------------------------------

    def update(self, **changes) -> None:
        with self._lock:
            for name, value in changes.items():
                setattr(self.settings, name, value)
            self.settings.clamp()
            self._dirty = True
            self._sent_rest_db = None
            self._apply_params()

    def set_role(self, rank: int, role: str) -> None:
        assert role in ROLES
        with self._lock:
            self.settings.roles[str(rank)] = role
            self.settings.roles_chosen_by = "user"
            self._dirty = True

    def redetect(self) -> None:
        with self._lock:
            self.settings.roles = {}
            self.settings.roles_chosen_by = "auto"
            for meter in self.meters.values():
                meter.stats = VoiceStats()
            self._dirty = True

    def command(self, words: list[str]) -> dict:
        with self._lock:
            self.update(**parse_command(words, self.settings))
            return asdict(self.settings)

    def role(self, rank: int) -> str:
        return self.settings.roles.get(str(rank), "off")

    def snapshot(self) -> dict:
        with self._lock:
            rows = []
            for rank, stream in enumerate(self.streams):
                meter = self.meters.get(stream.id)
                rows.append({
                    "rank": rank, "id": stream.id, "serial": stream.serial, "role": self.role(rank),
                    "level_db": meter.display_db if meter else pw.SILENCE_DB,
                    "talking": bool(meter and meter.talking),
                    "likeness": meter.stats.likeness if meter else None,
                })
            return {"streams": rows, "duck_db": self.ducker.db, "filters_ok": self.filters_ok,
                    "settings": asdict(self.settings)}

    # ---- internals -------------------------------------------------------------------------

    def _save(self) -> None:
        if self.settings_path and self._dirty:
            self.settings.save(self.settings_path)
            self._dirty = False

    def _poll_loop(self) -> None:
        while not self._stop.wait(self.POLL_SECONDS):
            try:
                self._poll_once()
            except Exception as error:  # keep running; one bad poll shouldn't kill the boost
                print(f"voice-boost: poll failed: {error}", flush=True)

    def _poll_once(self) -> None:
        if not self.filters.alive():
            self.filters_ok = self.filters.start()
            self._sink_ids.clear()
        objects = pw.dump()
        streams = pw.find_streams(objects, self.match)
        sink_ids = {}
        for name in (self.filters.voices_name, self.filters.rest_name):
            node = pw.find_node(objects, name)
            if node:
                sink_ids[name] = node["id"]
        with self._lock:
            if sink_ids != self._sink_ids:
                self._sink_ids = sink_ids
                self._sent_rest_db = None
                self._apply_params()
            self._update_meters(streams)
            self.streams = streams
            self._auto_detect()
            self._route(pw.stream_targets(objects))
            self._save()

    def _update_meters(self, streams: list[pw.Stream]) -> None:
        current = {s.id for s in streams}
        for stream_id in list(self.meters):
            if stream_id not in current:
                self.meters.pop(stream_id).close()
        for stream in streams:
            meter = self.meters.get(stream.id)
            if meter is None:
                meter = self.meters[stream.id] = Meter(stream, self.filters.prefix)
            meter.try_link()

    def _auto_detect(self) -> None:
        if self.settings.roles_chosen_by != "auto" or not self.streams:
            return
        stats = {rank: self.meters[s.id].stats for rank, s in enumerate(self.streams) if s.id in self.meters}
        voice_rank = pick_voice_rank(stats)
        if voice_rank is None:
            return
        roles = {str(rank): ("voices" if rank == voice_rank else "rest") for rank in range(len(self.streams))}
        if roles != self.settings.roles:
            self.settings.roles = roles
            self._dirty = True

    def _route(self, targets: dict[int, str]) -> None:
        ours = {self.filters.voices_name, self.filters.rest_name}
        for rank, stream in enumerate(self.streams):
            role = self.role(rank)
            if not self.settings.enabled or role == "off" or not self.filters_ok:
                want = None
            else:
                want = self.filters.voices_name if role == "voices" else self.filters.rest_name
            have = targets.get(stream.id)
            if want is None and have in ours:
                pw.set_target(stream.id, None)
            elif want is not None and have != want:
                pw.set_target(stream.id, want)

    def _apply_params(self) -> None:
        voices = self._sink_ids.get(self.filters.voices_name)
        if voices is not None:
            self.control.set_params(voices, {
                VOICE_GAIN: pw.db_to_lin(self.settings.voice_db),
                VOICE_CLARITY: self.settings.clarity_db,
            })
        self._apply_rest()

    def _apply_rest(self) -> None:
        rest = self._sink_ids.get(self.filters.rest_name)
        rest_db = self.settings.rest_db + self.ducker.db
        if rest is not None and (self._sent_rest_db is None or abs(rest_db - self._sent_rest_db) > 0.2):
            self.control.set_params(rest, {REST_GAIN: pw.db_to_lin(rest_db)})
            self._sent_rest_db = rest_db

    def _duck_loop(self) -> None:
        last = time.monotonic()
        while not self._stop.wait(self.DUCK_SECONDS):
            now = time.monotonic()
            dt, last = now - last, now
            with self._lock:
                talking = any(
                    self.meters[s.id].talking for rank, s in enumerate(self.streams)
                    if self.role(rank) == "voices" and s.id in self.meters
                )
                active = self.settings.enabled and self.settings.duck
                self.ducker.update(talking and active, self.settings.duck_db, dt)
                self._apply_rest()
