"""The control window."""

from __future__ import annotations

import signal

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from .engine import LIMITS, PRESETS, Engine  # noqa: E402

ROLE_KEYS = ["voices", "rest", "off"]
ROLE_LABELS = ["Voices", "Everything else", "Leave alone"]

CSS = b"""
levelbar.vb-meter block.filled { background-color: alpha(@accent_bg_color, 0.85); }
levelbar.vb-talking block.filled { background-color: @success_color; }
.vb-presets button { padding: 6px 14px; }
"""


def signed_db(value: float) -> str:
    return "0 dB" if abs(value) < 0.5 else f"{value:+.0f} dB"


class SliderRow(Adw.ActionRow):
    def __init__(self, title: str, subtitle: str, limits: tuple[float, float], fmt, on_change) -> None:
        super().__init__(title=title, subtitle=subtitle)
        low, high = limits
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, 1)
        self.scale.set_round_digits(0)
        self.scale.set_size_request(280, -1)
        self.scale.set_valign(Gtk.Align.CENTER)
        self.scale.set_draw_value(True)
        self.scale.set_value_pos(Gtk.PositionType.RIGHT)
        self.scale.set_format_value_func(lambda _scale, value: fmt(value))
        if low < 0 < high:
            self.scale.add_mark(0, Gtk.PositionType.BOTTOM, None)
        self._quiet = False
        self.scale.connect("value-changed", lambda scale: None if self._quiet else on_change(scale.get_value()))
        self.add_suffix(self.scale)

    def show_value(self, value: float) -> None:
        if abs(self.scale.get_value() - value) > 0.01:
            self._quiet = True
            self.scale.set_value(value)
            self._quiet = False


class StreamRow(Adw.ActionRow):
    def __init__(self, rank: int, on_role) -> None:
        super().__init__(title=f"Game sound {rank + 1}", subtitle="Listening…")
        self.rank = rank
        self.level = Gtk.LevelBar(min_value=0.0, max_value=1.0, valign=Gtk.Align.CENTER)
        for offset in ("low", "high", "full"):
            self.level.remove_offset_value(offset)
        self.level.add_css_class("vb-meter")
        self.level.set_size_request(150, 8)
        self.dropdown = Gtk.DropDown.new_from_strings(ROLE_LABELS)
        self.dropdown.set_valign(Gtk.Align.CENTER)
        self.dropdown.set_size_request(175, -1)
        self._quiet = False
        self.dropdown.connect(
            "notify::selected",
            lambda dd, _p: None if self._quiet else on_role(self.rank, ROLE_KEYS[dd.get_selected()]),
        )
        self.add_suffix(self.level)
        self.add_suffix(self.dropdown)

    def show(self, row: dict) -> None:
        self.level.set_value(min(1.0, max(0.0, (row["level_db"] + 70.0) / 70.0)))
        if row["talking"] and row["role"] == "voices":
            self.level.add_css_class("vb-talking")
        else:
            self.level.remove_css_class("vb-talking")
        likeness = row["likeness"]
        self.set_subtitle("Listening…" if likeness is None else f"Sounds {likeness * 100:.0f}% like speech")
        index = ROLE_KEYS.index(row["role"])
        if self.dropdown.get_selected() != index:
            self._quiet = True
            self.dropdown.set_selected(index)
            self._quiet = False


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, engine: Engine) -> None:
        super().__init__(application=app, title="MW4 Voice Boost", default_width=680, default_height=820)
        self.engine = engine
        self.stream_rows: list[StreamRow] = []
        self._stream_ids: list[int] = []

        header = Adw.HeaderBar()
        self.title = Adw.WindowTitle(title="MW4 Voice Boost", subtitle="")
        header.set_title_widget(self.title)
        self.power = Gtk.Switch(valign=Gtk.Align.CENTER, tooltip_text="Boost on/off (flip it to compare)")
        self._power_quiet = False
        self.power.connect(
            "notify::active", lambda sw, _p: None if self._power_quiet else engine.update(enabled=sw.get_active())
        )
        header.pack_start(self.power)

        self.banner = Adw.Banner(title="Waiting for Modern Warfare 4. Start the game and Voice Boost hooks in by itself.")

        page = Adw.PreferencesPage()

        voices = Adw.PreferencesGroup(title="Character voices")
        self.voice = SliderRow("Voice volume", "How much louder characters talk", LIMITS["voice_db"], signed_db,
                               lambda v: engine.update(voice_db=v))
        self.clarity = SliderRow("Clarity", "Brings out consonants so words are easier to make out",
                                 LIMITS["clarity_db"], signed_db, lambda v: engine.update(clarity_db=v))
        self.duck = Adw.SwitchRow(title="Quiet other sounds while someone talks",
                                  subtitle="Gunfire and music dip automatically, then come back")
        self._duck_quiet = False
        self.duck.connect("notify::active",
                          lambda row, _p: None if self._duck_quiet else engine.update(duck=row.get_active()))
        low, high = LIMITS["duck_db"]
        self.duck_depth = SliderRow("How much quieter", "", (-high, -low), lambda v: f"−{v:.0f} dB",
                                    lambda v: engine.update(duck_db=-v))
        for row in (self.voice, self.clarity, self.duck, self.duck_depth):
            voices.add(row)
        page.add(voices)

        rest = Adw.PreferencesGroup(title="Everything else", description="Gunfire, explosions, music")
        self.rest = SliderRow("Volume", "Turn this down to make room for voices without getting louder overall",
                              LIMITS["rest_db"], signed_db, lambda v: engine.update(rest_db=v))
        rest.add(self.rest)
        page.add(rest)

        presets = Adw.PreferencesGroup(title="Quick presets")
        box = Gtk.Box(spacing=8, homogeneous=True)
        box.add_css_class("vb-presets")
        for key, label in (("subtle", "Subtle"), ("clear", "Clear dialogue"), ("max", "Max voices"), ("off", "Flat")):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, k=key: engine.update(**PRESETS[k]))
            box.append(button)
        presets.add(box)
        page.add(presets)

        self.streams_group = Adw.PreferencesGroup(
            title="Game sound streams",
            description=("The game plays its sound as separate streams, and Voice Boost picks the voice stream "
                         "by itself. If it guessed wrong, watch which meter jumps when a character talks and set "
                         "that one to Voices."),
        )
        redetect = Gtk.Button(label="Detect again", valign=Gtk.Align.CENTER)
        redetect.add_css_class("flat")
        redetect.connect("clicked", lambda _b: engine.redetect())
        self.streams_group.set_header_suffix(redetect)
        page.add(self.streams_group)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.add_top_bar(self.banner)
        toolbar.set_content(page)
        self.set_content(toolbar)

        GLib.timeout_add(50, self._tick)

    def _sync_stream_rows(self, rows: list[dict]) -> None:
        ids = [row["id"] for row in rows]
        if ids == self._stream_ids:
            return
        for old in self.stream_rows:
            self.streams_group.remove(old)
        self.stream_rows = [StreamRow(row["rank"], self.engine.set_role) for row in rows]
        for new in self.stream_rows:
            self.streams_group.add(new)
        self._stream_ids = ids

    def _tick(self) -> bool:
        snap = self.engine.snapshot()
        settings = snap["settings"]
        rows = snap["streams"]

        self._sync_stream_rows(rows)
        for widget, row in zip(self.stream_rows, rows):
            widget.show(row)

        self.voice.show_value(settings["voice_db"])
        self.clarity.show_value(settings["clarity_db"])
        self.rest.show_value(settings["rest_db"])
        self.duck_depth.show_value(-settings["duck_db"])
        if self.duck.get_active() != settings["duck"]:
            self._duck_quiet = True
            self.duck.set_active(settings["duck"])
            self._duck_quiet = False
        self.duck_depth.set_sensitive(settings["duck"])
        if self.power.get_active() != settings["enabled"]:
            self._power_quiet = True
            self.power.set_active(settings["enabled"])
            self._power_quiet = False
        ducking = snap["duck_db"]
        self.duck_depth.set_subtitle(f"Lowered by {-ducking:.0f} dB right now" if ducking < -0.5 else "")

        has_voices = any(row["role"] == "voices" for row in rows)
        self.banner.set_revealed(not rows)
        if not snap["filters_ok"]:
            status = "Couldn't create the audio filter"
        elif not rows:
            status = "Game not running"
        elif not settings["enabled"]:
            status = "Off: game sound is untouched"
        elif not has_voices:
            status = "Listening for the voice stream…"
        else:
            status = "Boosting voices"
        self.title.set_subtitle(status)
        return True


def app_id(prefix: str) -> str:
    """The desktop app ID. Test copies (another --prefix) get their own, so they don't hand off to the real one."""
    base = "local.mw4.VoiceBoost"
    return base if prefix == "voiceboost" else f"{base}.{prefix}"


def run(engine: Engine, prefix: str = "voiceboost") -> int:
    app = Adw.Application(application_id=app_id(prefix))

    def activate(application: Adw.Application) -> None:
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        windows = application.get_windows()
        (windows[0] if windows else Window(application, engine)).present()

    app.connect("activate", activate)
    # Quit cleanly (and so put the game's sound back) when stopped from outside, e.g. `kill` or logging out.
    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *_: (app.quit(), False)[1])
    return app.run([])
