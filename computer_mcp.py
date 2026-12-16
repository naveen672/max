"""Max computer server: lets Claude see and drive this Mac.

An MCP server (stdio) that Claude Code starts. Tools:
  screenshot, zoom, do_actions (batched mouse/keyboard), open_app, open_url,
  confirm_with_user.

Safety: move the mouse into the top-left corner of the main screen, or
create ~/freefall/.stop, and every pending action is refused.
"""
import io
import math
import threading
import os
import subprocess
import tempfile
import time
from pathlib import Path

import Quartz as Q
from PIL import Image as PILImage
from mcp.server.mcpserver import MCPServer, Image

HERE = Path(__file__).resolve().parent
STOP_FILE = HERE / ".stop"
DISPLAY = os.environ.get("FREEFALL_DISPLAY", "auto")  # "auto" = screen with the front window; 1 = main; 2 = second

mcp = MCPServer("computer")
UI_URL = os.environ.get("FREEFALL_UI", "http://127.0.0.1:47111")
CURSOR_MS = float(os.environ.get("FREEFALL_CURSOR_MS", "140")) / 1000


def _ui(event, timeout=0.15):
    """Tell the Max overlay what is happening (ghost cursor, active screen). Silent if no overlay."""
    import json, urllib.request
    try:
        req = urllib.request.Request(UI_URL + "/event", data=json.dumps(event).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=timeout).read()
        return True
    except Exception:
        return False

# ---------------------------------------------------------------- display

def _displays():
    err, ids, n = Q.CGGetActiveDisplayList(16, None, None)
    ids = list(ids)[:n]
    main = Q.CGMainDisplayID()
    ids.sort(key=lambda d: d != main)  # main display first
    out = []
    for d in ids:
        b = Q.CGDisplayBounds(d)
        out.append((int(b.origin.x), int(b.origin.y), int(b.size.width), int(b.size.height)))
    return out


def _front_window_center():
    """Center of the frontmost normal app window (layer 0), in global points."""
    wins = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
                                        Q.kCGNullWindowID) or []
    for w in wins:  # ordered front to back
        if w.get("kCGWindowLayer", 1) != 0:
            continue
        b = w.get("kCGWindowBounds", {})
        if b.get("Width", 0) < 200 or b.get("Height", 0) < 150:
            continue
        return b["X"] + b["Width"] / 2, b["Y"] + b["Height"] / 2
    return None


def _display_bounds():
    """Returns (x, y, w, h, index, count) of the screen to look at."""
    ds = _displays()
    if DISPLAY != "auto":
        i = max(1, min(int(DISPLAY), len(ds))) - 1
    else:
        i = 0
        c = _front_window_center()
        if c:
            for j, (x, y, w, h) in enumerate(ds):
                if x <= c[0] < x + w and y <= c[1] < y + h:
                    i = j
                    break
    return (*ds[i], i + 1, len(ds))


def _fit(w, h):
    """Largest size <= w x h within the model's image limits (2576px long edge, 4784 visual tokens)."""
    s = min(1.0, 2576 / max(w, h))
    while s > 0.1:
        tw, th = int(w * s), int(h * s)
        if math.ceil(tw / 28) * math.ceil(th / 28) <= 4784:
            return tw, th
        s -= 0.02
    return int(w * 0.1), int(h * 0.1)


# image px -> global screen points
_MAP = {"ox": 0, "oy": 0, "k": 1.0, "w": 0, "h": 0, "pw": 0, "ph": 0, "screen": "1 of 1"}


def _capture(region=None):
    if region and _MAP["w"]:  # zoom: stay on the screen of the last screenshot
        ox, oy, w, h, tw, th = _MAP["ox"], _MAP["oy"], _MAP["pw"], _MAP["ph"], _MAP["w"], _MAP["h"]
    else:
        ox, oy, w, h, idx, cnt = _display_bounds()
        tw, th = _fit(w, h)
        _MAP.update(ox=ox, oy=oy, k=tw / w, w=tw, h=th, pw=w, ph=h, screen=f"{idx} of {cnt}")
        _ui({"type": "screen", "bounds": [ox, oy, w, h]})
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        subprocess.run(["screencapture", "-x", "-C", "-t", "png", "-R", f"{ox},{oy},{w},{h}", path],
                       check=True, timeout=10)
        img = PILImage.open(path).convert("RGB")
        img = img.resize((tw, th), PILImage.LANCZOS)
        if region:  # crop from the full-resolution capture for detail
            x0, y0, x1, y1 = [int(v) for v in region]
            x0, x1 = sorted((max(0, x0), min(tw, x1)))
            y0, y1 = sorted((max(0, y0), min(th, y1)))
            x1, y1 = max(x1, x0 + 8), max(y1, y0 + 8)
            full = PILImage.open(path).convert("RGB")
            fx = full.width / tw
            crop = full.crop((int(x0 * fx), int(y0 * fx), int(x1 * fx), int(y1 * fx)))
            img = crop.resize(_fit(crop.width, crop.height), PILImage.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue()
    finally:
        os.unlink(path)


def _pt(coord):
    x, y = coord
    x = max(0, min(_MAP["w"] - 1, float(x)))
    y = max(0, min(_MAP["h"] - 1, float(y)))
    return Q.CGPointMake(_MAP["ox"] + x / _MAP["k"], _MAP["oy"] + y / _MAP["k"])


# ---------------------------------------------------------------- safety

class Stopped(Exception):
    pass


CONFIRM_PENDING = threading.Event()


def _check_stop():
    if STOP_FILE.exists():
        raise Stopped("Stopped by the user.")
    if CONFIRM_PENDING.is_set():
        raise Stopped("Waiting for the user's approval; no actions allowed until confirm_with_user returns.")
    loc = Q.CGEventGetLocation(Q.CGEventCreate(None))
    if 0 <= loc.x <= 3 and 0 <= loc.y <= 3:  # top-left corner of the main screen
        raise Stopped("Stopped: mouse is in the top-left corner (kill switch).")


# ---------------------------------------------------------------- input events

KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31,
    "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
    "return": 36, "enter": 36, "kp_enter": 76, "tab": 48, "space": 49, "backspace": 51,
    "delete": 117, "forwarddelete": 117, "escape": 53, "esc": 53,
    "home": 115, "end": 119, "page_up": 116, "pageup": 116, "page_down": 121, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
    "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}
MODS = {
    "cmd": Q.kCGEventFlagMaskCommand, "command": Q.kCGEventFlagMaskCommand,
    "super": Q.kCGEventFlagMaskCommand, "meta": Q.kCGEventFlagMaskCommand,
    "ctrl": Q.kCGEventFlagMaskControl, "control": Q.kCGEventFlagMaskControl,
    "alt": Q.kCGEventFlagMaskAlternate, "option": Q.kCGEventFlagMaskAlternate, "opt": Q.kCGEventFlagMaskAlternate,
    "shift": Q.kCGEventFlagMaskShift,
}
MOD_KEYCODES = {Q.kCGEventFlagMaskCommand: 55, Q.kCGEventFlagMaskShift: 56,
                Q.kCGEventFlagMaskAlternate: 58, Q.kCGEventFlagMaskControl: 59}


FREEFALL_TAG = 0x46524545  # marks our own synthetic events so the app's Esc-Esc stop ignores them


def _post(ev):
    Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, FREEFALL_TAG)
    Q.CGEventPost(Q.kCGHIDEventTap, ev)


def _flags(text):
    f = 0
    for part in (text or "").lower().replace(" ", "").split("+"):
        if part in MODS:
            f |= MODS[part]
    return f


def _parse_combo(combo):
    parts = [p for p in combo.replace(" ", "").split("+") if p]
    flags, key = 0, None
    for p in parts:
        lp = p.lower()
        if lp in MODS:
            flags |= MODS[lp]
        else:
            key = lp
    if key is None:
        raise ValueError(f"No key in combo '{combo}'")
    if key not in KEYCODES:
        raise ValueError(f"Unknown key '{key}'")
    return flags, KEYCODES[key]


def _key(combo, down=True, up=True):
    flags, code = _parse_combo(combo)
    if down:
        ev = Q.CGEventCreateKeyboardEvent(None, code, True)
        Q.CGEventSetFlags(ev, flags)
        _post(ev)
    if up:
        ev = Q.CGEventCreateKeyboardEvent(None, code, False)
        Q.CGEventSetFlags(ev, flags)
        _post(ev)


SHIFTED = {"~": "`", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9",
           ")": "0", "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/"}


def _press(code, flags=0):
    for down in (True, False):
        ev = Q.CGEventCreateKeyboardEvent(None, code, down)
        Q.CGEventSetFlags(ev, flags)
        _post(ev)


def _type(text):
    """Plain keyboard characters are sent as real key presses (some apps, e.g. WhatsApp's search, ignore
    synthetic unicode text); anything else (emoji, Kannada...) is sent as unicode text."""
    shift = Q.kCGEventFlagMaskShift
    for ch in text:
        low = ch.lower()
        if ch == "\n":
            _press(36)
        elif ch == " ":
            _press(49)
        elif low in KEYCODES and len(low) == 1:
            _press(KEYCODES[low], shift if ch != low else 0)
        elif ch in SHIFTED:
            _press(KEYCODES[SHIFTED[ch]], shift)
        else:
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, len(ch.encode("utf-16-le")) // 2, ch)
                _post(ev)
        time.sleep(0.004)


def _mouse(kind, pt, button=Q.kCGMouseButtonLeft, flags=0, clicks=1):
    ev = Q.CGEventCreateMouseEvent(None, kind, pt, button)
    if flags:
        Q.CGEventSetFlags(ev, flags)
    if clicks > 1:
        Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, clicks)
    _post(ev)


def _cursor():
    return Q.CGEventGetLocation(Q.CGEventCreate(None))


def _ghost(pt, action):
    if _ui({"type": "cursor", "x": pt.x, "y": pt.y, "action": action}):
        time.sleep(CURSOR_MS)


def _panel_rects():
    wins = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly, Q.kCGNullWindowID) or []
    out = []
    for w in wins:
        if w.get("kCGWindowName") == "Max":
            b = w.get("kCGWindowBounds", {})
            out.append((b["X"], b["Y"], b["Width"], b["Height"]))
    return out


def _click(coord, button="left", clicks=1, mods=None):
    pt = _pt(coord) if coord else _cursor()
    for x, y, w, h in _panel_rects():
        if x <= pt.x <= x + w and y <= pt.y <= y + h:
            raise ValueError("that point is on Max's own panel; you may never click it (only the user can)")
    _ghost(pt, "click")
    flags = _flags(mods)
    down, up = {
        "left": (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp),
        "right": (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp),
        "middle": (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp),
    }[button]
    btn = {"left": Q.kCGMouseButtonLeft, "right": Q.kCGMouseButtonRight, "middle": Q.kCGMouseButtonCenter}[button]
    _mouse(Q.kCGEventMouseMoved, pt)
    time.sleep(0.02)
    for n in range(1, clicks + 1):
        _mouse(down, pt, btn, flags, n)
        _mouse(up, pt, btn, flags, n)
        time.sleep(0.03)


def _run_action(a):
    _check_stop()
    kind = a.get("action")
    c = a.get("coordinate")
    if kind in ("left_click", "click"):
        _click(c, "left", 1, a.get("text"))
    elif kind == "right_click":
        _click(c, "right", 1, a.get("text"))
    elif kind == "middle_click":
        _click(c, "middle", 1, a.get("text"))
    elif kind == "double_click":
        _click(c, "left", 2, a.get("text"))
    elif kind == "triple_click":
        _click(c, "left", 3, a.get("text"))
    elif kind == "mouse_move":
        _ghost(_pt(c), "move")
        _mouse(Q.kCGEventMouseMoved, _pt(c))
    elif kind == "left_click_drag":
        a0, a1 = _pt(a["start_coordinate"]), _pt(c)
        _ghost(a0, "move")
        _mouse(Q.kCGEventMouseMoved, a0)
        _mouse(Q.kCGEventLeftMouseDown, a0)
        steps = 12
        for s in range(1, steps + 1):
            p = Q.CGPointMake(a0.x + (a1.x - a0.x) * s / steps, a0.y + (a1.y - a0.y) * s / steps)
            _mouse(Q.kCGEventLeftMouseDragged, p)
            if s % 4 == 0:
                _ui({"type": "cursor", "x": p.x, "y": p.y, "action": "drag"}, timeout=0.05)
            time.sleep(0.01)
        _mouse(Q.kCGEventLeftMouseUp, a1)
    elif kind == "scroll":
        if c:
            _mouse(Q.kCGEventMouseMoved, _pt(c))
        amt = int(a.get("scroll_amount", 3))
        d = a.get("scroll_direction", "down")
        dy = {"up": amt, "down": -amt}.get(d, 0) * 3
        dx = {"left": amt, "right": -amt}.get(d, 0) * 3
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 2, dy, dx)
        _post(ev)
    elif kind == "type":
        _type(a["text"])
    elif kind == "key":
        for _ in range(int(a.get("repeat", 1))):
            _key(a["text"])
            time.sleep(0.02)
    elif kind == "hold_key":
        _key(a["text"], up=False)
        time.sleep(min(float(a.get("duration", 0.5)), 10))
        _key(a["text"], down=False)
    elif kind == "wait":
        time.sleep(min(float(a.get("duration", 0.5)), 10))
    else:
        raise ValueError(f"Unknown action '{kind}'")
    time.sleep(0.05)


# ---------------------------------------------------------------- tools

@mcp.tool(structured_output=False)
def screenshot() -> list:
    """Screenshot of the screen that holds the front window (the user has more than one screen; it follows the
    active window). Coordinates for every action are pixels in the latest screenshot."""
    img = Image(data=_capture(), format="jpeg")
    return [f"Screen {_MAP['screen']}", img]


@mcp.tool(structured_output=False)
def zoom(region: list[int]) -> Image:
    """See a region [x0, y0, x1, y1] (screenshot pixels) in more detail. Coordinates for actions stay in full-screenshot pixels."""
    return Image(data=_capture(region), format="jpeg")


@mcp.tool(structured_output=False)
def do_actions(actions: list[dict], screenshot_after: bool = True) -> list:
    """Run mouse/keyboard actions in order, then (by default) return one screenshot. Batch as many steps as you can
    predict in one call. Each action is an object with "action" and its fields:
      left_click | right_click | middle_click | double_click | triple_click: coordinate [x,y] (optional), text (modifiers e.g. "cmd")
      mouse_move: coordinate | left_click_drag: start_coordinate, coordinate
      scroll: scroll_direction up/down/left/right, scroll_amount, coordinate (optional)
      type: text  (types any unicode text; "\\n" presses Return)
      key: text e.g. "cmd+space", "return", "cmd+shift+4", repeat (optional)
      hold_key: text, duration | wait: duration (seconds)
    Stops at the first failing action and reports which ones ran."""
    done = []
    try:
        for i, a in enumerate(actions):
            _run_action(a)
            done.append(a.get("action"))
    except Stopped as e:
        return [f"{e} Ran {len(done)} of {len(actions)} actions. Do not continue; wait for new instructions."]
    except Exception as e:  # noqa: BLE001
        msg = f"Action {len(done) + 1} ({actions[len(done)].get('action')}) failed: {e}. Ran {len(done)} of {len(actions)}."
        if screenshot_after:
            time.sleep(0.15)
            return [msg, Image(data=_capture(), format="jpeg")]
        return [msg]
    if screenshot_after:
        time.sleep(float(os.environ.get("FREEFALL_SETTLE", "0.25")))
        img = Image(data=_capture(), format="jpeg")
        return [f"OK ({len(done)} actions). Screen {_MAP['screen']}", img]
    return [f"OK ({len(done)} actions)"]


@mcp.tool(structured_output=False)
def open_app(name: str) -> list:
    """Open (or bring to the front) a Mac app by name, e.g. "Safari", "Notes", "Edits". Faster than clicking."""
    _check_stop()
    r = subprocess.run(["open", "-a", name], capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return [f"Could not open '{name}': {r.stderr.strip()}"]
    time.sleep(0.7)
    img = Image(data=_capture(), format="jpeg")
    return [f"Opened {name}. Screen {_MAP['screen']}", img]


@mcp.tool(structured_output=False)
def open_url(url: str, browser: str = "") -> list:
    """Open a web address. If that site is already open in a browser tab, that tab is brought to the front and
    the page loads there (no duplicate tabs). browser: "Google Chrome" or "Safari" when the user names one."""
    _check_stop()
    from urllib.parse import urlparse
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    u = urlparse(url)
    host = u.netloc.lower().removeprefix("www.")
    is_home = u.path in ("", "/") and not u.query
    browsers = [browser] if browser else []
    for b in ("Google Chrome", "Safari"):  # running browsers, if none was named
        if not browser and subprocess.run(["pgrep", "-xq", "Google Chrome" if b == "Google Chrome" else "Safari"]).returncode == 0:
            browsers.append(b)
    for b in browsers:
        if b not in ("Google Chrome", "Safari"):
            continue
        r = subprocess.run(["osascript", str(HERE / "tabs.applescript"), b, host, "" if is_home else url],
                           capture_output=True, text=True, timeout=10)
        if r.stdout.strip() == "reused":
            time.sleep(0.4 if is_home else 1.2)
            img = Image(data=_capture(), format="jpeg")
            what = "switched to the open" if is_home else "loaded it in the already-open"
            return [f"{host} was already open in {b}: {what} tab (no new tab). Screen {_MAP['screen']}", img]
    subprocess.run(["open", "-a", browser, url] if browser else ["open", url], timeout=20)
    time.sleep(1.2)
    img = Image(data=_capture(), format="jpeg")
    return [f"Opened {url} in a new tab. Screen {_MAP['screen']}", img]


@mcp.tool(structured_output=False)
def write_on_screen(text: str, seconds: float = 6) -> str:
    """Show big glowing text on the user's screen for a few seconds (e.g. when they ask you to write or say
    something on screen, or to greet viewers). Keep it short: up to ~8 words, emoji allowed."""
    ok = _ui({"type": "write", "text": text[:80], "seconds": max(2, min(float(seconds), 20))}, timeout=0.5)
    return "Shown on screen." if ok else "Overlay not running; could not show text."


@mcp.tool(structured_output=False)
def draw_on_screen(shapes: list[dict], seconds: float = 8) -> str:
    """Draw on the user's screen to point something out (Guide mode; nothing is clicked). Coordinates are pixels
    in the latest screenshot. Each shape: {"type":"circle","x","y","r","label"?} | {"type":"arrow","x1","y1","x2","y2",
    "label"?} | {"type":"highlight","x","y","w","h","label"?}. An empty list clears the drawings."""
    if not _MAP["w"]:
        _capture()
    k, ox, oy = _MAP["k"], _MAP["ox"], _MAP["oy"]
    out = []
    for s in shapes[:8]:
        t = {"type": s.get("type"), "label": str(s.get("label", ""))[:40]}
        for a in ("x", "x1", "x2"):
            if a in s: t[a] = ox + float(s[a]) / k
        for a in ("y", "y1", "y2"):
            if a in s: t[a] = oy + float(s[a]) / k
        for a in ("r", "w", "h"):
            if a in s: t[a] = float(s[a]) / k
        out.append(t)
    ok = _ui({"type": "draw", "shapes": out, "seconds": max(2, min(float(seconds), 30))}, timeout=0.5)
    return "Drawn on screen." if ok else "Overlay not running; could not draw."


@mcp.tool(structured_output=False)
def set_volume(percent: int) -> str:
    """Set the Mac's output volume, 0-100."""
    p = max(0, min(int(percent), 100))
    subprocess.run(["osascript", "-e", f"set volume output volume {p}"], timeout=5)
    return f"Volume set to {p}%."


def confirm_with_user(what_will_happen: str) -> str:
    """REQUIRED before anything irreversible or outward-facing: sending a message/email/comment, posting,
    buying, deleting, submitting a form, changing settings. Shows the user a dialog. Proceed only if it says APPROVED."""
    import json, urllib.request
    CONFIRM_PENDING.set()
    try:
        return _confirm(what_will_happen)
    finally:
        CONFIRM_PENDING.clear()


def _confirm(what_will_happen):
    import json, urllib.request
    try:
        req = urllib.request.Request(UI_URL + "/confirm", data=json.dumps({"text": what_will_happen[:400]}).encode(),
                                     headers={"Content-Type": "application/json"})
        ok = json.loads(urllib.request.urlopen(req, timeout=75).read()).get("ok")
        return "APPROVED" if ok else "DENIED: the user did not approve. Do not do it; tell the user you stopped."
    except Exception:
        pass
    msg = what_will_happen.replace('"', "'")[:400]
    script = (f'display dialog "{msg}" with title "Max needs your OK" '
              f'buttons {{"Stop", "Allow"}} default button "Allow" cancel button "Stop" giving up after 60')
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if r.returncode == 0 and "Allow" in r.stdout and "gave up:true" not in r.stdout:
        return "APPROVED"
    return "DENIED: the user did not approve. Do not do it; tell the user you stopped."


if os.environ.get("FREEFALL_CONFIRM", "0") == "1":  # off by default: the user gave full permission
    mcp.tool(structured_output=False)(confirm_with_user)

if __name__ == "__main__":
    mcp.run()
