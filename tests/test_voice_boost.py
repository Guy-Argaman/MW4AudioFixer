"""Unit tests, plus a live test (VOICEBOOST_LIVE=1) that runs the real filters on fake game streams.

The live test plays everything into a temporary silent virtual output, so nothing is heard and the real
game's streams are never touched (they don't match the fake app name).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from voice_boost import pw  # noqa: E402
from voice_boost.engine import Ducker, Engine, Settings, parse_command  # noqa: E402
from voice_boost.filters import filter_conf  # noqa: E402
from voice_boost.meter import BackgroundLevel, VoiceStats, pick_voice_rank, speech_share  # noqa: E402

RATE = 48000


def _node(id_, serial, app, media_class="Stream/Output/Audio"):
    return {"id": id_, "type": "PipeWire:Interface:Node",
            "info": {"props": {"application.name": app, "media.class": media_class, "object.serial": serial}}}


def _port(id_, node, channel, direction="output"):
    return {"id": id_, "type": "PipeWire:Interface:Port",
            "info": {"direction": direction, "props": {"node.id": node, "audio.channel": channel}}}


class FindStreamsTest(unittest.TestCase):
    def test_matches_game_streams_oldest_first_with_ports(self):
        objects = [
            _node(55, 1890, "Call of Duty®: Modern Warfare® 4 SP"),
            _node(122, 1598, "Call of Duty®: Modern Warfare® 4 SP"),
            _node(125, 1591, "Call of Duty®: Modern Warfare® 4 SP", "Stream/Input/Audio"),
            _node(7, 10, "Firefox"),
            _port(110, 55, "FL"), _port(120, 55, "FR"), _port(134, 122, "FL"), _port(136, 122, "FR"),
            _port(999, 55, "FL", direction="input"),
        ]
        streams = pw.find_streams(objects, "modern warfare")
        self.assertEqual([s.id for s in streams], [122, 55])
        self.assertEqual(streams[1].ports, {"FL": 110, "FR": 120})

    def test_reads_stream_targets_from_default_metadata(self):
        objects = [{"id": 39, "type": "PipeWire:Interface:Metadata", "props": {"metadata.name": "default"},
                    "metadata": [{"subject": 55, "key": "target.object", "value": "voiceboost.voices"},
                                 {"subject": 0, "key": "default.audio.sink", "value": {"name": "x"}}]}]
        self.assertEqual(pw.stream_targets(objects), {55: "voiceboost.voices"})


class VoiceDetectionTest(unittest.TestCase):
    def tone(self, freq, seconds=0.1, rate=16000, amp=0.1):
        t = np.arange(int(seconds * rate)) / rate
        return amp * np.sin(2 * np.pi * freq * t)

    def test_speech_share_separates_speech_band_from_rumble(self):
        self.assertGreater(speech_share(self.tone(1000), 16000), 0.9)
        self.assertLess(speech_share(self.tone(100), 16000), 0.1)

    def test_picks_most_speech_like_stream_once_enough_was_heard(self):
        voice, effects, silent = VoiceStats(), VoiceStats(), VoiceStats()
        for _ in range(49):  # 4.9 s
            voice.add(-40, 0.85)
            effects.add(-20, 0.4)
        self.assertIsNone(pick_voice_rank({0: silent, 1: effects, 2: voice}))  # not enough heard yet
        for _ in range(30):
            voice.add(-40, 0.85)
            effects.add(-20, 0.4)
            silent.add(-120, 0.0)
        self.assertEqual(pick_voice_rank({0: silent, 1: effects, 2: voice}), 2)
        self.assertIsNone(pick_voice_rank({0: silent, 1: effects}))

    def test_no_pick_when_two_streams_sound_alike(self):
        a, b = VoiceStats(), VoiceStats()
        for _ in range(100):
            a.add(-40, 0.85)
            b.add(-40, 0.78)
        self.assertIsNone(pick_voice_rank({0: a, 1: b}))

    def test_an_early_misread_fades_out(self):
        stream = VoiceStats()
        for _ in range(600):  # a minute of something speech-like…
            stream.add(-40, 0.9)
        for _ in range(1200):  # …then two minutes of music (an all-time average would still say 0.37)
            stream.add(-35, 0.1)
        self.assertLess(stream.likeness, 0.3)

    def test_talking_means_clearly_above_the_streams_background(self):
        background = BackgroundLevel()
        for _ in range(50):
            background.add(-66)  # constant faint chatter
        self.assertFalse(background.talking(-63))
        self.assertTrue(background.talking(-50))


class DuckerTest(unittest.TestCase):
    def test_dips_fast_holds_then_recovers_slowly(self):
        ducker = Ducker(attack=0.08, release=0.6, hold=0.35)
        for _ in range(20):  # 0.5 s of talking
            ducker.update(True, -10.0, 0.025)
        self.assertLess(ducker.db, -9.5)
        for _ in range(10):  # 0.25 s silence: still inside hold
            ducker.update(False, -10.0, 0.025)
        self.assertLess(ducker.db, -9.5)
        for _ in range(12):  # hold ends, release starts
            ducker.update(False, -10.0, 0.025)
        self.assertGreater(ducker.db, -9.5)
        for _ in range(200):
            ducker.update(False, -10.0, 0.025)
        self.assertGreater(ducker.db, -0.1)


class SettingsAndCommandsTest(unittest.TestCase):
    def test_commands(self):
        s = Settings(voice_db=8, duck_db=-8, duck=True, enabled=True)
        self.assertEqual(parse_command(["voice", "+2"], s), {"voice_db": 10})
        self.assertEqual(parse_command(["voice", "-3"], s), {"voice_db": 5})
        self.assertEqual(parse_command(["voice", "12"], s), {"voice_db": 12})
        self.assertEqual(parse_command(["duck", "10"], s), {"duck_db": -10})
        self.assertEqual(parse_command(["duck", "+2"], s), {"duck_db": -10})
        self.assertEqual(parse_command(["duck", "toggle"], s), {"duck": False})
        self.assertEqual(parse_command(["toggle"], s), {"enabled": False})
        self.assertEqual(parse_command(["preset", "max"], s)["voice_db"], 14.0)
        with self.assertRaises(ValueError):
            parse_command(["louder"], s)

    def test_settings_round_trip_and_clamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            Settings(voice_db=99, roles={"4": "voices"}, roles_chosen_by="user").save(path)
            loaded = Settings.load(path)
            self.assertEqual(loaded.voice_db, 30.0)
            self.assertEqual(loaded.roles, {"4": "voices"})
            self.assertEqual(Settings.load(os.path.join(tmp, "missing.json")), Settings())

    def test_test_copies_get_their_own_app_id(self):
        from voice_boost.app import app_id

        self.assertEqual(app_id("voiceboost"), "local.mw4.VoiceBoost")
        self.assertEqual(app_id("vbtest"), "local.mw4.VoiceBoost.vbtest")

    def test_filter_conf_names_sinks_and_pins_test_output(self):
        conf = filter_conf("vbx", output="null_sink")
        for text in ('node.name = "vbx.voices"', 'node.name = "vbx.rest"', 'label = bq_peaking',
                     'target.object = "null_sink" node.dont-fallback = true'):
            self.assertIn(text, conf)
        self.assertNotIn("target.object", filter_conf("vbx"))


# ---------------------------------------------------------------------------------------------------
# Live test

def _write_wav(path, samples):
    data = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(np.repeat(data[:, None], 2, axis=1).tobytes())


def _band_level(x, freq, rate=RATE):
    """Amplitude (dB) of a pure tone at `freq` in x."""
    spectrum = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / (len(x) / 4)
    freqs = np.fft.rfftfreq(len(x), 1 / rate)
    width = max(freq * 0.03, 2.0 * rate / len(x))  # at least two bins either side for short windows
    band = (freqs > freq - width) & (freqs < freq + width)
    return pw.lin_to_db(float(spectrum[band].max()))


@unittest.skipUnless(os.environ.get("VOICEBOOST_LIVE") == "1", "set VOICEBOOST_LIVE=1 to run against PipeWire")
class LiveTest(unittest.TestCase):
    APP = "VBTEST fake game"
    VOICE_HZ = 2000.0   # inside the speech band, where the clarity boost acts
    FX_HZ = 150.0       # well outside it
    SINK = "vbtest_null"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        out = subprocess.run(["pactl", "load-module", "module-null-sink", f"sink_name={cls.SINK}",
                              "sink_properties=device.description=VoiceBoostTest"],
                             capture_output=True, text=True, check=True)
        cls.module = out.stdout.strip()
        time.sleep(0.5)
        t = np.arange(40 * RATE) / RATE
        # Voice: 2 kHz bursts, 1 s on / 1.5 s off. Effects: constant 150 Hz hum.
        gate = ((t % 2.5) < 1.0).astype(float)
        _write_wav(os.path.join(cls.tmp, "voice.wav"), 0.05 * gate * np.sin(2 * np.pi * cls.VOICE_HZ * t))
        _write_wav(os.path.join(cls.tmp, "fx.wav"), 0.1 * np.sin(2 * np.pi * cls.FX_HZ * t))
        cls.players = []
        for name in ("fx", "voice"):  # fx first: it's the older stream (rank 0)
            props = (f'{{ application.name = "{cls.APP}" node.dont-fallback = true '
                     'state.restore-props = false state.restore-target = false }')
            cls.players.append(pw.spawn(["pw-play", "--target", cls.SINK, "-P", props,
                                         os.path.join(cls.tmp, f"{name}.wav")]))
            time.sleep(0.3)
        cls.engine = Engine(match="VBTEST", output=cls.SINK, prefix="vbtest",
                            settings_path=os.path.join(cls.tmp, "settings.json"))
        cls.engine.update(enabled=False, voice_db=0, clarity_db=0, rest_db=0, duck=False)
        cls.engine.start()

    @classmethod
    def tearDownClass(cls):
        for player in cls.players:  # stop the fake game before routing is undone, so nothing reaches the speakers
            player.terminate()
            player.wait()
        cls.engine.stop()
        subprocess.run(["pactl", "unload-module", cls.module], check=False)

    def record(self, seconds):
        path = os.path.join(self.tmp, f"rec{time.monotonic_ns()}.wav")
        subprocess.run(["timeout", str(seconds), "pw-record", "--target", self.SINK, "-P",
                        "{ stream.capture.sink = true }", "--rate", str(RATE), "--channels", "2",
                        "--format", "s16", path], check=False)
        with open(path, "rb") as f:
            raw = f.read()[44:]
        return np.frombuffer(raw[: len(raw) // 4 * 4], dtype="<i2").reshape(-1, 2)[:, 0].astype(float) / 32768

    def envelopes(self, x):
        win = RATE // 20  # 50 ms
        starts = range(0, len(x) - win, win)
        voice = np.array([_band_level(x[i:i + win], self.VOICE_HZ) for i in starts])
        fx = np.array([_band_level(x[i:i + win], self.FX_HZ) for i in starts])
        return voice, fx, voice > voice.max() - 10

    def voice_minus_fx_db(self, seconds=5):
        """Voice level while a burst is playing, minus the effects level (no ducking active)."""
        voice, fx, talking = self.envelopes(self.record(seconds))
        return float(np.median(voice[talking]) - np.median(fx)), None

    def wait_for(self, condition, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.2)
        return False

    def test_live(self):
        engine = self.engine
        self.assertTrue(engine.filters_ok, "filter sinks did not come up")
        self.assertTrue(self.wait_for(lambda: len(engine.snapshot()["streams"]) == 2), "fake game streams not found")

        baseline, _ = self.voice_minus_fx_db()

        # Auto-detect picks the voice stream (rank 1) once ~5 s of it has played (it plays 40% of the time).
        self.assertTrue(self.wait_for(lambda: engine.settings.roles.get("1") == "voices", timeout=25),
                        f"voice stream not detected: {engine.snapshot()['streams']}")
        self.assertEqual(engine.settings.roles.get("0"), "rest")

        engine.update(enabled=True, voice_db=6)
        objects_ok = self.wait_for(lambda: self._routed())
        self.assertTrue(objects_ok, "streams were not routed through the filters")
        time.sleep(0.5)
        boosted, _ = self.voice_minus_fx_db()
        print(f"\n  voice +6 dB  -> measured {boosted - baseline:+.1f} dB")
        self.assertAlmostEqual(boosted - baseline, 6.0, delta=1.0)

        engine.update(clarity_db=6)  # 2 kHz sits on the presence peak's shoulder
        time.sleep(0.3)
        clearer, _ = self.voice_minus_fx_db()
        print(f"  clarity +6  -> measured {clearer - boosted:+.1f} dB at {self.VOICE_HZ:.0f} Hz")
        self.assertGreater(clearer - boosted, 2.0)

        engine.update(clarity_db=0, rest_db=-6)
        time.sleep(0.3)
        quieter_rest, _ = self.voice_minus_fx_db()
        print(f"  voice +6, rest -6 -> voices stand out by {quieter_rest - baseline:+.1f} dB")
        self.assertAlmostEqual(quieter_rest - baseline, 12.0, delta=1.0)

        # Ducking: effects dip while the voice bursts play, and recover in the gaps.
        engine.update(rest_db=0, duck=True, duck_db=-10)
        time.sleep(0.5)
        _, fx_env, talking = self.envelopes(self.record(8))
        # Compare effects mid-burst with effects at the very end of each gap (fully recovered).
        during = fx_env[talking][2:]
        gap_ends = [i for i in range(1, len(talking)) if talking[i] and not talking[i - 1]]
        recovered = np.array([fx_env[i - 1] for i in gap_ends])
        self.assertTrue(len(recovered) >= 2, "not enough voice bursts captured")
        print(f"  ducking 10   -> effects dip {np.median(recovered) - np.median(during):.1f} dB while talking")
        self.assertAlmostEqual(np.median(recovered) - np.median(during), 10.0, delta=3.0)

        # Turning the boost off puts the streams back (here: on the null sink they started on).
        engine.update(enabled=False, duck=False)
        self.assertTrue(self.wait_for(lambda: not pw.stream_targets(pw.dump()).keys()
                                      & {s.id for s in engine.streams}), "routing not undone")

    def _routed(self):
        objects = pw.dump()
        targets = pw.stream_targets(objects)
        streams = self.engine.streams
        voices = pw.find_node(objects, "vbtest.voices")
        rest = pw.find_node(objects, "vbtest.rest")
        if len(streams) != 2 or not voices or not rest:
            return False
        return (targets.get(streams[1].id) == "vbtest.voices" and targets.get(streams[0].id) == "vbtest.rest"
                and voices["id"] in pw.links_from(objects, streams[1].id)
                and rest["id"] in pw.links_from(objects, streams[0].id))


if __name__ == "__main__":
    unittest.main()
