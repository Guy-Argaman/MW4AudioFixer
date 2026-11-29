"""The two virtual outputs the game's streams are routed through: one for voices, one for everything else.

Both are PipeWire filter-chain sinks hosted by a child `pipewire -c <conf>` process, so nothing is
installed into the system config and both disappear as soon as Voice Boost exits.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time

from . import pw

# Parameter names used with Control.set_params on each sink.
VOICE_GAIN = "gain:Gain 1"
VOICE_CLARITY = "presence:Gain"
REST_GAIN = "gain:Gain 1"

CLARITY_FREQ = 3000.0  # Hz: where consonants and speech intelligibility live

_BASE = """\
context.properties = { log.level = 0 }
context.spa-libs = {
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}
context.modules = [
    { name = libpipewire-module-rt flags = [ ifexists nofail ] }
    { name = libpipewire-module-protocol-native }
    { name = libpipewire-module-client-node }
    { name = libpipewire-module-adapter }
%s
]
"""

_SAFETY_CLIP = '{ type = builtin name = clip label = clamp control = { "Min" = -1.0 "Max" = 1.0 } }'


def _chain(name: str, description: str, nodes: list[str], links: list[tuple[str, str]],
           graph_in: str, output: str | None) -> str:
    link_text = " ".join(f'{{ output = "{o}" input = "{i}" }}' for o, i in links)
    if output:
        # Explicit output (used by the tests): never fall back to the real speakers.
        out_target = f'target.object = "{output}" node.dont-fallback = true'
    else:
        out_target = ""  # follow the system's default output, even if it changes later
    return f"""\
    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "{description}"
            media.name = "{description}"
            filter.graph = {{
                nodes = [ {' '.join(nodes)} ]
                links = [ {link_text} ]
                inputs = [ "{graph_in}" ]
                outputs = [ "clip:Out" ]
            }}
            audio.channels = 2
            audio.position = [ FL FR ]
            capture.props = {{
                node.name = "{name}"
                media.class = Audio/Sink
                state.restore-props = false
            }}
            playback.props = {{
                node.name = "{name}.out"
                node.passive = true
                state.restore-props = false
                state.restore-target = false
                {out_target}
            }}
        }}
    }}"""


def filter_conf(prefix: str, output: str | None = None) -> str:
    voices = _chain(
        f"{prefix}.voices", "Voice Boost: Voices",
        [
            # Cut low rumble first so boosting voices doesn't also boost explosions bleeding into the voice bus.
            '{ type = builtin name = hp label = bq_highpass control = { "Freq" = 90.0 "Q" = 0.707 } }',
            f'{{ type = builtin name = presence label = bq_peaking control = {{ "Freq" = {CLARITY_FREQ} "Q" = 0.8 "Gain" = 0.0 }} }}',
            '{ type = builtin name = gain label = mixer control = { "Gain 1" = 1.0 } }',
            _SAFETY_CLIP,
        ],
        [("hp:Out", "presence:In"), ("presence:Out", "gain:In 1"), ("gain:Out", "clip:In")],
        "hp:In", output,
    )
    rest = _chain(
        f"{prefix}.rest", "Voice Boost: Everything else",
        ['{ type = builtin name = gain label = mixer control = { "Gain 1" = 1.0 } }', _SAFETY_CLIP],
        [("gain:Out", "clip:In")],
        "gain:In 1", output,
    )
    return _BASE % (voices + "\n" + rest)


class Filters:
    """Runs the filter sinks in a child PipeWire process."""

    def __init__(self, prefix: str, output: str | None = None) -> None:
        self.prefix = prefix
        self.output = output
        self.voices_name = f"{prefix}.voices"
        self.rest_name = f"{prefix}.rest"
        self._proc: subprocess.Popen | None = None
        runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
        self._conf_path = os.path.join(runtime, f"{prefix}-filters.conf")

    def start(self, wait: float = 5.0) -> bool:
        self.stop()
        with open(self._conf_path, "w") as f:
            f.write(filter_conf(self.prefix, self.output))
        self._proc = pw.spawn(["pipewire", "-c", self._conf_path],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            objects = pw.dump()
            if pw.find_node(objects, self.voices_name) and pw.find_node(objects, self.rest_name):
                return True
            time.sleep(0.2)
        return False

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        if os.path.exists(self._conf_path):
            os.unlink(self._conf_path)
