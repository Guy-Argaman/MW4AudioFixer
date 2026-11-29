# MW4 Voice Boost

Makes character voices in Call of Duty: Modern Warfare 4 louder and clearer, and only the voices.

Made with love for everyone who's ever turned the subtitles on because the story was drowning under
the gunfire. Every line of dialogue in this campaign was written and performed to be heard. Now it will be. ❤️

The game plays its sound as several separate PipeWire streams, and one of them carries the voices.
Voice Boost finds that stream, sends it through its own volume and clarity filter, and leaves the rest
at whatever level you choose. It doesn't touch the game files or inject anything into the game. Closing
it puts the sound back exactly as it was.

## Install

Linux only: it works on PipeWire, the sound system on SteamOS and most current distros. It should work
with any copy of the game running through Proton or Wine.

1. Install what it needs (Python 3, numpy, GTK 4 and libadwaita 1.4 or newer):

   ```bash
   sudo pacman -S python-gobject gtk4 libadwaita python-numpy                  # Arch, CachyOS, Manjaro
   sudo dnf install python3-gobject gtk4 libadwaita python3-numpy              # Fedora
   sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-numpy       # Ubuntu 24.04+, Debian 13+
   ```

2. Download `MW4VoiceBoost-v0.1.0.zip` from the
   [latest release](https://github.com/Guy-Argaman/MW4AudioFixer/releases/latest) and unzip it anywhere.

## Run it

```bash
./voice-boost
```

Start it before or after the game; it hooks in by itself. The first time, play until characters have
talked for a few seconds: it works out which stream is the voices on its own (the stream list shows
"Sounds NN% like speech"), and leaves the game's sound untouched until it's sure.
If it picks wrong, watch which meter jumps when someone talks and set that one to **Voices**.

| Control | What it does |
|---|---|
| Voice volume | Makes voices louder (up to +30 dB) |
| Clarity | Lifts the 3 kHz range where consonants are, so words are easier to make out |
| Quiet other sounds while someone talks | Gunfire and music dip while a character speaks, then come back |
| Everything else → Volume | Turns down the non-voice sound, which gives voices room without the game getting louder overall |
| Switch in the top-left | Turns the boost on/off, so you can compare |

Settings are saved in `settings.json` next to the program.

## Hotkeys (change it without leaving the game)

KDE: System Settings → Keyboard → Shortcuts → Add New → Command or Script, then use the **full path**
to `voice-boost` with one of these:

```text
voice-boost ctl --notify voice +2      # voices louder
voice-boost ctl --notify voice -2      # voices quieter
voice-boost ctl --notify toggle        # boost on/off
voice-boost ctl --notify duck toggle   # auto-ducking on/off
voice-boost ctl --notify preset max    # presets: subtle, clear, max, off
```

Other commands: `clarity ±N`, `rest ±N`, `duck N` (how many dB quieter), `on`, `off`, `status`,
`streams` (what each game stream sounds like and its role), `redetect` (find the voice stream again).

## Tests

```bash
python3 -m unittest discover tests                       # logic only
VOICEBOOST_LIVE=1 python3 -m unittest discover tests     # also runs the real filters, silently
```

The live test plays fake game streams into a temporary silent output and measures the boost, the clarity
and the ducking. It never touches the real game's streams.

## Needs

PipeWire with WirePlumber, Python 3 with numpy, GTK 4 and libadwaita 1.4+ (PyGObject).

## License

MIT, see [LICENSE](LICENSE). Share it, change it, make it better.

Fan-made and unofficial. Not affiliated with or endorsed by Activision or Infinity Ward. Call of Duty and
Modern Warfare are trademarks of their owners.
