# Max — talk to your Mac, and Claude drives it

An open, local take on "AI that uses your computer" (think ChatGPT Skydive), built on **Claude Code** in a day.
Hold **⌃Space**, say what you want, let go — Max sees your screen and does it: opens apps and sites, plays videos,
types, scrolls, clicks, writes emails, and can **draw on your screen** to show you where things are.

- **Instant commands, no AI wait** — "scroll down", "next tab", "zoom in", "open Safari", "volume 10 percent",
  "what is 800 into 600" … run in well under a second.
- **Claude for everything else** — one warm `claude -p` session drives the Mac through a local MCP server
  (screenshots, batched clicks/typing, open app/URL, write or draw on screen).
- **On-device speech** — NVIDIA Parakeet v3 (ONNX) by default, Whisper as fallback. Your voice never leaves the Mac.
- **Guide mode** — "Where do I book the tickets?" → Max circles it with an arrow instead of clicking.
- **Recipes** — `recipes.json` turns your common commands into tested fast paths.
- **Push to talk** (⌃Space or right ⌥) and an optional "Max, …" wake word; Esc twice / "stop" / mouse to the
  top-left corner stops it.
- Frosted-glass panel, live orb, rainbow edge glow while working, ghost cursor.

## Requirements
- macOS 14+ (Apple Silicon recommended), Python 3.12+
- [Claude Code](https://claude.com/claude-code) installed and signed in (`claude` on your PATH)
- `brew install ffmpeg whisper-cpp` and a Whisper ggml model (only for the fallback) — set `MAX_WHISPER_DIR`
  to the folder that has `ggml-small.bin`

## Install
```bash
git clone https://github.com/naveen672/max && cd max
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
ln -s "$PWD/freefall" ~/bin/max          # any folder on your PATH
max                                       # first run downloads Parakeet (~670 MB) once
```
Grant your terminal **Accessibility**, **Screen Recording** and **Microphone** in System Settings → Privacy & Security.

## Use
| | |
|---|---|
| `max` | start (panel appears at the top of the screen) |
| `max --ptt-only` | only listen while ⌃Space / right ⌥ is held (best for recording videos) |
| `max stop` · `max restart` · `max status` | |
| `max --confirm` | ask Allow/Stop before sending, deleting or buying |
| `max --speak` | read answers aloud (Kokoro voice, set `MAX_KOKORO_DIR`) |

Examples: "Open YouTube and play the Avengers Doomsday trailer" · "Stop it" · "Volume 10 percent" ·
"What is 100 plus 100" · "Compose a mail to Alex, subject Hello, saying see you at 5" → "Send" ·
"Open Photo Booth" · "When I give a thumbs up, capture a photo" · "Where do I book the tickets?"

**Private files** (never committed): `contacts.json` (name → email for Gmail), `aliases.json` (how speech
mis-hears your contacts' names), `recordings/`, logs, `.token`.

## Safety
Max can control your whole Mac with your permissions. It never types passwords, card numbers or one-time codes.
By default it acts without asking; start it with `--confirm` if you want an Allow/Stop step for risky actions.

## Credits
Instant-command grammar adapted from [Freefall](https://github.com/walidboulanouar/freefall) (MIT) — see `NOTICE.md`.
Speech: NVIDIA Parakeet TDT 0.6B v3 (CC BY 4.0) via onnx-asr. Hand-pose: Apple Vision. Agent: Claude via Claude Code.
