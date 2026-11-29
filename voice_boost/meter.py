"""Live level meters on the game's streams, plus the numbers used to recognise the voice stream."""

from __future__ import annotations

import subprocess
import threading

import numpy as np

from . import pw
from .pw import SILENCE_DB

ACTIVE_DB = -75.0        # a 100 ms block louder than this counts as "something is playing"
TALK_MARGIN_DB = 10.0    # "someone is talking" = this much louder than the stream's background level
SPEECH_BAND = (300.0, 3400.0)
FULL_BAND = (60.0, 7900.0)


def speech_share(block: np.ndarray, rate: int) -> float:
    """Fraction of a block's energy that sits in the speech band."""
    spectrum = np.abs(np.fft.rfft(block * np.hanning(len(block)))) ** 2
    freqs = np.fft.rfftfreq(len(block), 1.0 / rate)
    speech = spectrum[(freqs > SPEECH_BAND[0]) & (freqs < SPEECH_BAND[1])].sum()
    total = spectrum[(freqs > FULL_BAND[0]) & (freqs < FULL_BAND[1])].sum()
    return float(speech / total) if total > 0 else 0.0


def rms_db(samples: np.ndarray) -> float:
    if samples.size == 0:
        return SILENCE_DB
    return pw.lin_to_db(float(np.sqrt(np.mean(samples.astype(np.float64) ** 2))))


class VoiceStats:
    """How speech-like a stream has sounded lately. Older sound fades out (half-life 30 s)."""

    MIN_ACTIVE_BLOCKS = 50  # 5 s of sound before we judge
    _DECAY = 0.5 ** (1 / 300)  # per 100 ms block

    def __init__(self) -> None:
        self.active = 0.0
        self._speech_total = 0.0

    def add(self, level_db: float, share: float) -> None:
        self.active *= self._DECAY
        self._speech_total *= self._DECAY
        if level_db > ACTIVE_DB:
            self.active += 1
            self._speech_total += share

    @property
    def likeness(self) -> float | None:
        if self.active < self.MIN_ACTIVE_BLOCKS:
            return None
        return self._speech_total / self.active


def pick_voice_rank(stats: dict[int, VoiceStats], minimum: float = 0.6, margin: float = 0.15) -> int | None:
    """The stream (by rank) that sounds most like speech, only if it clearly stands out from the others."""
    scored = sorted(((s.likeness, rank) for rank, s in stats.items() if s.likeness is not None), reverse=True)
    if not scored or scored[0][0] < minimum:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < margin:
        return None
    return scored[0][1]


class BackgroundLevel:
    """Tracks a stream's quiet-moment level so 'talking' can be told apart from constant chatter."""

    def __init__(self) -> None:
        self.db: float | None = None

    def add(self, level_db: float) -> None:
        if self.db is None or level_db < self.db:
            self.db = level_db if self.db is None else (self.db + level_db) / 2
        else:
            self.db += 0.02 * (level_db - self.db)  # creeps up over ~5 s of sustained sound

    def talking(self, level_db: float) -> bool:
        floor = self.db if self.db is not None else ACTIVE_DB
        return level_db > max(floor + TALK_MARGIN_DB, ACTIVE_DB)


class Meter:
    RATE = 16000
    CHUNK = 320          # 20 ms
    BLOCK_CHUNKS = 5     # 100 ms blocks for the voice analysis

    def __init__(self, stream: pw.Stream, prefix: str) -> None:
        self.ports = dict(stream.ports)
        self.node_name = f"{prefix}.meter.{stream.serial}"
        self.level_db = SILENCE_DB
        self.display_db = SILENCE_DB
        self.stats = VoiceStats()
        self.background = BackgroundLevel()
        self.linked = False
        props = (
            "{ node.autoconnect = false "
            f'node.name = "{self.node_name}" node.description = "Voice Boost meter" '
            'application.name = "Voice Boost" state.restore-props = false state.restore-target = false }'
        )
        self._proc = pw.spawn(
            ["pw-record", "--target", "0", "-P", props, "--rate", str(self.RATE), "--channels", "2",
             "--format", "f32", "--latency", "20ms", "--raw", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._read, daemon=True).start()

    @property
    def talking(self) -> bool:
        return self.background.talking(self.level_db)

    def try_link(self) -> bool:
        if self.linked or not self.ports:
            return self.linked
        fl = self.ports.get("FL", next(iter(self.ports.values())))
        fr = self.ports.get("FR", fl)
        self.linked = pw.link(fl, f"{self.node_name}:input_FL") and pw.link(fr, f"{self.node_name}:input_FR")
        return self.linked

    def _read(self) -> None:
        chunk_bytes = self.CHUNK * 2 * 4
        block: list[np.ndarray] = []
        stdout = self._proc.stdout
        while True:
            data = stdout.read(chunk_bytes)
            if not data or len(data) < chunk_bytes:
                break
            mono = np.frombuffer(data, dtype=np.float32).reshape(-1, 2).mean(axis=1)
            self.level_db = rms_db(mono)
            self.display_db = max(self.level_db, self.display_db - 1.0)  # falls 50 dB/s
            block.append(mono)
            if len(block) == self.BLOCK_CHUNKS:
                samples = np.concatenate(block)
                block.clear()
                level = rms_db(samples)
                share = speech_share(samples, self.RATE) if level > ACTIVE_DB else 0.0
                self.stats.add(level, share)
                self.background.add(level)
        self.level_db = self.display_db = SILENCE_DB

    def close(self) -> None:
        if self._proc.poll() is None:
            self._proc.terminate()
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        self._proc.stdout.close()
