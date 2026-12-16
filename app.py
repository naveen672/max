#!/usr/bin/env python3
"""Max app: always listening. Say "Max, <command>" and Claude drives the Mac.

Floating panel (top centre, draggable) + a glow on the screen it's working on + a ghost cursor.
Stop: say "Max stop", press Esc twice, click Stop, or push the mouse into the top-left corner.
"""
import argparse
import collections
import http.server
import io
import json
import math
import os
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
from pathlib import Path

import numpy as np
import webview

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from freefall import SYSTEM as BASE_SYSTEM, describe, mic_index, _keys  # noqa: E402
import instant  # noqa: E402  (instant command grammar, adapted from Freefall, MIT)

PY = HERE / ".venv" / "bin" / "python"
STOP = HERE / ".stop"
UI_PORT, WHISPER_PORT, WHISPER_FINAL_PORT = 47111, 47112, 47113
WHISPER_DIR = Path(os.environ.get("MAX_WHISPER_DIR", Path.home() / ".cache/hyperframes/whisper/models"))
KOKORO = Path(os.environ.get("MAX_KOKORO_DIR", Path.home() / ".cache/hyperframes/tts"))
LOG = HERE / "freefall.log"

SYSTEM = BASE_SYSTEM + """

The user talks to you by voice; their words were transcribed (and translated to English if they spoke Kannada or another language), so allow for small transcription mistakes.
On screen you'll see Max's own overlay: a small dark panel with a glowing orb near the top, a soft blue glow around the screen edge and a pointer labelled "Max". Ignore them; they are not part of any app, and never click the panel's buttons (only the user may).

Names come from speech, so match them by sound: "jon" is probably the contact "John", "aleks" could be "Alex ❤️". Pick the closest match and carry on.
To show the user where something is ("where is…", "show me…", "point to…"), don't click: use draw_on_screen (circle, arrow, highlight, with a short label).
Websites: look at the screenshot first. If the site is already open (e.g. YouTube), work in that tab (its search box, its play button); open_url also reuses an open tab of the same site, so never open duplicates.
Gmail: to write an email, open_url https://mail.google.com/mail/?view=cm&fs=1&to=<email>&su=<subject>&body=<body> (URL-encoded) in ONE step with everything you know, then fill only what's missing.
Chat apps (WhatsApp, Telegram, Teams…): open the app, click its search box (or press cmd+F), type the name, open the top result, type the message in the message box and press Return."""

QUIET_RULE = """
Don't mention other things you happen to see on screen (meetings, messages, notifications) unless the user asks."""
FULL_PERMISSION = """
The user has given you full permission on this Mac: don't ask for confirmation, just do what they say, including sending messages."""
CONFIRM_RULE = """
Call confirm_with_user on its own (never alongside other tools) and wait for its answer before doing the action."""

from difflib import SequenceMatcher

FREE_LIKE = {"free", "three", "pre", "tree", "fee", "fri", "frey", "fre", "fry", "pree", "phree"}
WAKE_ALIASES = {"freefall", "freefalls", "threefall", "prefall", "treefall", "freifall", "frifall", "freefol", "freeful"}


def wake_split(text):
    """If the sentence opens with "Max" (or "Hey Max", or something that sounds like it), return the rest; else None."""
    words = list(re.finditer(r"[A-Za-z0-9']+", text))
    if not words:
        return None
    w = [x.group().lower() for x in words[:3]]
    if w[0] in WAKE_ALIASES:
        return text[words[0].end():]
    if len(w) > 1 and w[0] in LEAD_INS and w[1] in WAKE_ALIASES:
        return text[words[1].end():]
    return None


SCAN_WAKE = re.compile(r"(?:^|[.!?,]\s*|\s)(?:(?:hey|ok|okay|hi)\s+)?(?:max|maxx|macs|mac|maks|mags|mack)\s*[,.!?]", re.I)


def scan_wake(text):
    """Over music the 3 s window can start mid-sentence: accept "Max" anywhere if a pause follows it."""
    return wake_split(text) is not None or SCAN_WAKE.search(text) is not None


WAKE_ALIASES = {"max", "maxx", "macs", "mac", "maks", "mags", "maxs", "mack", "mak"}
LEAD_INS = {"hey", "hi", "ok", "okay", "yo", "oi", "a", "ay"}
SAFETY_CONFIRM_LINE = next(l for l in BASE_SYSTEM.splitlines(True) if "confirm_with_user" in l)
WAKE = re.compile(r"\b(free|pre|three|tree|fee)\s*-?\s*(fall|falls|fal|fol|fault|foal|full)\b[\s,.!?:;-]*", re.I)
STOP_WORDS = re.compile(r"^(stop|cancel|wait|pause|never ?mind|enough|halt|abort)\b", re.I)
YES = re.compile(r"\b(allow|allowed|approve|approved|yes,? do it|yes,? go ahead)\b", re.I)
NO = re.compile(r"\b(no|nope|stop|don't|do not|cancel|deny|wait)\b", re.I)


RECIPES_FILE = HERE / "recipes.json"


def find_recipe(command):
    """Demo recipes: tested fast paths for known commands. Claude still does the task, following the recipe."""
    try:
        recipes = json.loads(RECIPES_FILE.read_text())
    except Exception as e:  # noqa: BLE001
        log("recipes", e)
        return None
    sq = re.sub(r"[^a-z0-9]", "", command.lower()).replace("cloud", "claude")
    best, score = None, 0
    for r in recipes:
        for keys in r.get("match", []):
            sc = r.get("priority", 0) * 10 + len(keys)
            if all(re.sub(r"[^a-z0-9]", "", k.lower()) in sq for k in keys) and sc > score:
                best, score = r, sc
    return best


CLAUDE_PROMPT = ("Build a beautiful single-page Avengers Doomsday countdown to 17 December 2026, 9:00 AM IST, "
                 "as an HTML artifact. Make it look cinematic.")
APP_ALIASES = {"cloud": "Claude", "claude": "Claude", "chrome": "Google Chrome", "google chrome": "Google Chrome",
               "whatsapp": "WhatsApp", "calculator": "Calculator", "safari": "Safari", "notes": "Notes",
               "finder": "Finder", "photo booth": "Photo Booth", "photobooth": "Photo Booth", "spotify": "Spotify",
               "music": "Music", "edits": "Edits", "teams": "Microsoft Teams", "calendar": "Calendar",
               "vs code": "Visual Studio Code", "vscode": "Visual Studio Code", "vs good": "Visual Studio Code",
               "visual studio code": "Visual Studio Code", "code": "Visual Studio Code", "outlook": "Microsoft Outlook",
               "word": "Microsoft Word", "excel": "Microsoft Excel", "powerpoint": "Microsoft PowerPoint",
               "settings": "System Settings", "system settings": "System Settings", "app store": "App Store",
               "terminal": "Terminal", "messages": "Messages", "facetime": "FaceTime", "photos": "Photos",
               "reminders": "Reminders", "maps": "Maps", "quicktime": "QuickTime Player", "preview": "Preview"}
SITES = {"youtube": "https://www.youtube.com", "ut": "https://www.youtube.com", "u tube": "https://www.youtube.com",
         "you tube": "https://www.youtube.com", "utube": "https://www.youtube.com", "yt": "https://www.youtube.com", "gmail": "https://mail.google.com", "email": "https://mail.google.com",
         "mail": "https://mail.google.com", "my email": "https://mail.google.com", "google": "https://www.google.com",
         "instagram": "https://www.instagram.com", "linkedin": "https://www.linkedin.com", "github": "https://github.com",
         "chatgpt": "https://chatgpt.com", "netflix": "https://www.netflix.com", "amazon": "https://www.amazon.in",
         "twitter": "https://x.com", "x": "https://x.com", "google maps": "https://www.google.com/maps",
         "whatsapp web": "https://web.whatsapp.com", "flipkart": "https://www.flipkart.com", "swiggy": "https://www.swiggy.com",
         "zomato": "https://www.zomato.com", "bookmyshow": "https://in.bookmyshow.com", "hotstar": "https://www.hotstar.com"}


_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                       "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_TENS["fourty"] = 40


def words_to_digits(text):
    """'eight hundred into six hundred' -> '800 into 600'; 'hundred plus hundreds' -> '100 plus 100'."""
    out, cur, total, have = [], 0, 0, False
    for raw in re.findall(r"[A-Za-z]+|\d+|\S", text) + [""]:
        w = raw.lower().rstrip("s") if raw.lower() in ("hundreds", "thousands") else raw.lower()
        if w in _UNITS:
            cur += _UNITS[w]; have = True
        elif w in _TENS:
            cur += _TENS[w]; have = True
        elif w == "hundred":
            cur = (cur or 1) * 100; have = True
        elif w == "thousand":
            total += (cur or 1) * 1000; cur = 0; have = True
        elif w == "and" and have:
            continue
        else:
            if have:
                out.append(str(total + cur)); cur, total, have = 0, 0, False
            if raw:
                out.append(raw)
    return " ".join(out)


def parse_expr(text):
    """'work out 999 plus 326' -> '999+326'"""
    t = words_to_digits(text).lower().replace(",", "")
    t = re.sub(r"multiplied by|times|into|\bx\b", " * ", t)
    t = re.sub(r"divided by|\bover\b", " / ", t)
    t = t.replace("plus", " + ").replace("minus", " - ")
    toks = re.findall(r"\d+(?:\.\d+)?|[+\-*/]", t)
    while toks and not toks[0][0].isdigit():
        toks.pop(0)
    while toks and not toks[-1][0].isdigit():
        toks.pop()
    expr = "".join(toks)
    return expr if re.search(r"\d[+\-*/]\d", expr) else ""


NUM_WORDS = {"zero": 0, "five": 5, "ten": 10, "fifteen": 15, "twenty": 20, "twenty five": 25, "thirty": 30, "forty": 40,
             "fourty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "seventy five": 75, "eighty": 80, "ninety": 90,
             "one hundred": 100, "hundred": 100}


def parse_volume(text):
    t = words_to_digits(text).lower()
    if re.search(r"\b(max|maximum|full|hundred)\b", t):
        return "100"
    if re.search(r"\b(mute|zero|silent)\b", t):
        return "0"
    if "half" in t:
        return "50"
    m = re.search(r"(\d{1,3})", t)
    return str(min(100, int(m.group(1)))) if m else ""


def _load_aliases():
    """How speech-to-text mis-hears your contacts' names -> the real name. Kept in aliases.json (private, not in git),
    e.g. {"jon": "John", "aleks": "Alex"}."""
    try:
        return {k.lower(): v for k, v in json.loads((HERE / "aliases.json").read_text()).items()}
    except Exception:  # noqa: BLE001
        return {}


NAME_ALIASES = _load_aliases()


def parse_mail(text):
    """'compose a mail to Aleks, subject Max is live, saying that Max is awesome'
       -> ('Alex', 'Max is live', 'Max is awesome.')   (subject/title optional, in any order)"""
    t = text.strip()
    subj = ""
    m = re.search(r"\b(?:subject|title|heading)\s*(?:is|as|:|-)?\s+(.+?)(?=[,.]?\s+(?:and\s+)?(?:saying|say|that says|"
                  r"message|body|with\s+the\s+message|telling|to\s+\w)\b|$)", t, re.I)
    if m:
        subj = m.group(1).strip(" ,.")
        t = (t[:m.start()] + " " + t[m.end():]).strip()
    to, body = "", ""
    m = re.search(r"\bto\s+(.+?)(?=[,.]?\s+(?:saying|say|that says|telling|with|message|body)\b|[,.]|$)", t, re.I)
    if m:
        to = m.group(1).strip(" ,.").removesuffix(" on gmail").strip()
        to = NAME_ALIASES.get(to.lower(), to)
    m = (re.search(r"\b(?:saying|that says|telling them|telling)\s+(?:that\s+)?(.+)$", t, re.I)
         or re.search(r"(?<!\ba )(?<!\ban )\b(?:message|body)\s*(?:is|:)?\s+(?!to\b)(?:that\s+)?(.+)$", t, re.I))
    if m:
        body = m.group(1).strip(" ,")

    def tidy(x, end=True):
        x = re.sub(r"\bsky\s?(deck|dive|desk)\b", "Skydive", x, flags=re.I)
        x = re.sub(r"\bchat\s?(gpt|deputy|g p t)\b", "ChatGPT", x, flags=re.I)
        x = re.sub(r"\s+", " ", x).strip(" ,")
        x = x[0].upper() + x[1:] if x else x
        if end and x and x[-1] not in ".!?":
            x += "."
        return x
    return to, tidy(body), tidy(subj, end=False)


def chrome_video_playing():
    """True if the big Chrome window's video area is changing (a video is playing)."""
    import Quartz as Q
    def shot():
        best = None
        for w in Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly, Q.kCGNullWindowID) or []:
            if w.get("kCGWindowOwnerName") == "Google Chrome" and w.get("kCGWindowLayer") == 0:
                b = w["kCGWindowBounds"]
                if best is None or b["Width"] * b["Height"] > best[0]:
                    best = (b["Width"] * b["Height"], w["kCGWindowNumber"])
        if best is None:
            return None
        img = Q.CGWindowListCreateImage(Q.CGRectNull, Q.kCGWindowListOptionIncludingWindow, best[1],
                                        Q.kCGWindowImageNominalResolution)
        w, h, bpr = Q.CGImageGetWidth(img), Q.CGImageGetHeight(img), Q.CGImageGetBytesPerRow(img)
        a = np.frombuffer(bytes(Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(img))), np.uint8)
        a = a.reshape(h, bpr)[:, :w * 4].reshape(h, w, 4)
        return a[int(h * .15):int(h * .6), int(w * .05):int(w * .65)].astype(np.int16)
    a = shot()
    time.sleep(0.4)
    b = shot()
    if a is None or b is None or a.shape != b.shape:
        return None
    diff = float(np.abs(a - b).mean())
    if diff >= 1.0:
        return True       # clearly moving
    if diff <= 0.05:
        return False      # perfectly still: paused
    return None           # ambiguous (dark/slow scene, loading): decide from what Max did last


MAIL = {"active": False, "focus": None, "t": 0.0}
MAIL_FIELDS = ["to", "subject", "body"]


def load_contacts():
    try:
        return json.loads((HERE / "contacts.json").read_text())
    except Exception:  # noqa: BLE001
        return {}


def spoken_email(text):
    """'alex dot b at gmail dot com' -> 'alex.b@gmail.com' (or '')."""
    t = text.lower().strip(" .")
    t = re.sub(r"\s+at\s+", "@", t)
    t = re.sub(r"\s+dot\s+", ".", t)
    t = t.replace(" ", "")
    return t if re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", t) else ""


def resolve_recipient(text):
    """Name or spoken address -> (what to type in To, label). Fuzzy-matches saved contacts (Aleks -> Alex)."""
    contacts = load_contacts()
    t = re.sub(r"^(?:to|send it to|for)\s+", "", text.strip(" ."), flags=re.I).strip()
    email = spoken_email(t)
    if email:
        for name, addr in contacts.items():
            if SequenceMatcher(None, email, addr.lower()).ratio() >= 0.8:
                return addr, name.title()
        return email, email
    name = NAME_ALIASES.get(t.lower(), t)
    best = max(contacts.items(), key=lambda kv: SequenceMatcher(None, name.lower(), kv[0]).ratio(), default=None)
    if best and SequenceMatcher(None, name.lower(), best[0]).ratio() >= 0.6:
        return best[1], best[0].title()
    return name, name


def media_play_pause():
    """The keyboard's ▶︎⏸ media key: pauses/plays YouTube in Chrome (or Music, Spotify…)."""
    import AppKit
    import Quartz as Q
    for down in (True, False):
        ev = AppKit.NSEvent.otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_(
            AppKit.NSEventTypeSystemDefined, (0, 0), 0xA00 if down else 0xB00, 0, 0, None, 8,
            (16 << 16) | ((0xA if down else 0xB) << 8), -1)
        Q.CGEventPost(Q.kCGHIDEventTap, ev.CGEvent())
        time.sleep(0.02)


def find_app(command):
    """'open cloud' -> 'Claude' if it's an installed app."""
    m = re.match(r"^\W*(?:please\s+)?(?:open|launch|start)\s+(?:the\s+|my\s+)?([a-z][a-z .]*?)(?:\s+app)?\W*$", command.lower())
    if not m:
        return None
    name = APP_ALIASES.get(m.group(1).strip(), m.group(1).strip())
    for d in ("/Applications", "/System/Applications", "/System/Applications/Utilities", str(Path.home() / "Applications")):
        try:
            for f in os.listdir(d):
                if f.lower() == name.lower() + ".app":
                    return f[:-4]
        except OSError:
            pass
    return None


def resolve_open(name):
    """An app name, a home folder or a link -> (kind, target), or None if we can't tell (let Claude handle it)."""
    if name.startswith(("http://", "https://", "mailto:")):
        return ("url", name)
    low = name.strip().lower().rstrip(".")
    if low in SITES and not (low in ("mail",) and False):
        app = find_app("open " + name)
        if not app or low in ("youtube", "ut", "u tube", "you tube", "utube", "yt", "gmail", "email", "mail",
                              "my email", "google", "instagram"):
            return ("url", SITES[low])
    folder = Path.home() / name.strip().title()
    if low in ("downloads", "documents", "desktop", "movies", "music", "pictures", "applications") and folder.exists():
        return ("path", str(folder))
    app = find_app("open " + name)
    return ("app", app) if app else None


def frontmost_app():
    try:
        import AppKit
        return AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().localizedName()
    except Exception:  # noqa: BLE001
        return None


def log(*a):
    with open(LOG, "a") as f:
        f.write(time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a) + "\n")


# ---------------------------------------------------------------- displays (global top-left points)

def displays():
    import Quartz as Q
    err, ids, n = Q.CGGetActiveDisplayList(16, None, None)
    ids = list(ids)[:n]
    main = Q.CGMainDisplayID()
    ids.sort(key=lambda d: d != main)
    out = []
    for d in ids:
        b = Q.CGDisplayBounds(d)
        out.append((int(b.origin.x), int(b.origin.y), int(b.size.width), int(b.size.height)))
    return out


# ---------------------------------------------------------------- UI

class UI:
    W = 440
    H_ROW = 64

    def __init__(self):
        self.panel = None
        self.glows = []
        self.disp = displays()
        self.state = {}
        self.steps = []
        self.ready = threading.Event()
        self.active_glow = None

    def js(self, win, code):
        """Fire-and-forget: never wait for the page (waiting froze the app when called from the main thread)."""
        if win is None or not self.ready.is_set():
            return
        from PyObjCTools import AppHelper
        from webview.platforms.cocoa import BrowserView
        inst = BrowserView.instances.get(win.uid)
        if inst is not None:
            AppHelper.callAfter(inst.webview.evaluateJavaScript_completionHandler_, code, None)

    def size_for(self, s):
        st = s.get("state", "idle")
        n = len(self.steps)
        if st == "idle":
            return 168, 48, 24
        if st == "awake":
            return (440, 56, 28) if len(s.get("main") or "") > 24 else (300, 56, 28)
        if st == "confirm":
            return 420, 176, 22
        if st in ("working", "thinking"):
            return (420, 56 + 10 + 20 * min(3, n), 22) if n else (420, 56, 28)
        return 400, 56, 28  # done / error

    def set(self, **s):
        if "steps" not in s:
            s["steps"] = self.steps
        w, h, r = self.size_for(s)
        s["radius"] = r
        self.js(self.panel, f"ui.set({json.dumps(s)})")
        self._native_frame(w, h, r)

    def level(self, v):  # coalesced: at most one pending level update on the main thread
        self._lvl = v
        if getattr(self, "_lvl_pending", False) or not self.ready.is_set():
            return
        self._lvl_pending = True
        from PyObjCTools import AppHelper
        from webview.platforms.cocoa import BrowserView

        def go():
            self._lvl_pending = False
            inst = BrowserView.instances.get(self.panel.uid)
            if inst is not None:
                inst.webview.evaluateJavaScript_completionHandler_(f"ui.level({self._lvl:.3f})", None)
        AppHelper.callAfter(go)

    # --- native window tweaks (main thread)
    def _native_frame(self, w, h, r):
        """Resize around the panel's top-centre, animated, and re-round the frosted glass."""
        from PyObjCTools import AppHelper

        def go():
            try:
                win = self.panel.native
                f = win.frame()
                if abs(f.size.height - h) < 1 and abs(f.size.width - w) < 1:
                    return
                cx, top = f.origin.x + f.size.width / 2, f.origin.y + f.size.height
                win.setFrame_display_animate_(((cx - w / 2, top - h), (w, h)), True, True)
                self._round(r)
            except Exception as e:  # noqa: BLE001
                log("resize", e)
        AppHelper.callAfter(go)

    def _round(self, r):
        import AppKit
        fx = getattr(self, "fx", None)
        if fx is None:
            return
        size = AppKit.NSMakeSize(r * 2 + 1, r * 2 + 1)

        def draw(rect):
            AppKit.NSColor.blackColor().set()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, r, r).fill()
            return True
        img = AppKit.NSImage.imageWithSize_flipped_drawingHandler_(size, False, draw)
        img.setCapInsets_(AppKit.NSEdgeInsets(r, r, r, r))
        img.setResizingMode_(AppKit.NSImageResizingModeStretch)
        fx.setMaskImage_(img)
        self.panel.native.invalidateShadow()

    def setup_native(self):
        import AppKit
        from PyObjCTools import AppHelper
        main_h = self.disp[0][3]

        def cocoa_rect(x, y, w, h):
            return ((x, main_h - y - h), (w, h))

        def go():
            behaviour = (AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces | AppKit.NSWindowCollectionBehaviorStationary
                         | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
            for (x, y, w, h), g in zip(self.disp, self.glows):
                nw = g.native
                nw.setIgnoresMouseEvents_(True)
                nw.setLevel_(AppKit.NSPopUpMenuWindowLevel)
                nw.setCollectionBehavior_(behaviour)
                nw.setHasShadow_(False)
                nw.setFrame_display_(cocoa_rect(x, y, w, h), True)
                nw.orderFrontRegardless()
            pw = self.panel.native
            pw.setLevel_(AppKit.NSPopUpMenuWindowLevel + 1)
            pw.setCollectionBehavior_(behaviour)
            pw.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
            self.fx = None  # the frosted-glass view pywebview put behind the page
            stack = [pw.contentView()]
            while stack:
                v = stack.pop()
                if isinstance(v, AppKit.NSVisualEffectView):
                    self.fx = v
                    break
                stack.extend(v.subviews() or [])
            if self.fx is not None:
                self.fx.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
                self.fx.setState_(AppKit.NSVisualEffectStateActive)
                self.fx.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
            x, y, w, h = self.disp[0]
            w0, h0, r0 = self.size_for({"state": "idle"})
            pw.setFrame_display_(cocoa_rect(x + (w - w0) // 2, y + 36, w0, h0), True)
            self._round(r0)
            pw.setHasShadow_(True)
            pw.orderFrontRegardless()
            AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
            if PREV_APP is not None:
                PREV_APP.activateWithOptions_(0)
        AppHelper.callAfter(go)

    # --- glow + ghost cursor
    def screen(self, bounds):
        ox, oy = bounds[0], bounds[1]
        for i, (x, y, w, h) in enumerate(self.disp):
            if x == ox and y == oy:
                self.active_glow = i
        if BUSY.is_set():
            self.glow(True)

    def glow(self, on):
        for i, g in enumerate(self.glows):
            self.js(g, f"g.on({'true' if (on and i == (self.active_glow or 0)) else 'false'})")

    def draw(self, shapes, secs):  # shapes in global points; drawn on the screen holding the first point
        if not shapes:
            for g in self.glows:
                self.js(g, "g.clear()")
            return
        s0 = shapes[0]
        px, py = s0.get("x", s0.get("x1", 0)), s0.get("y", s0.get("y1", 0))
        for i, (dx, dy, w, h) in enumerate(self.disp):
            if dx <= px < dx + w and dy <= py < dy + h:
                loc = []
                for s in shapes:
                    t = dict(s)
                    for kx in ("x", "x1", "x2"):
                        if kx in t: t[kx] -= dx
                    for ky in ("y", "y1", "y2"):
                        if ky in t: t[ky] -= dy
                    loc.append(t)
                self.js(self.glows[i], f"g.draw({json.dumps(loc)}, {secs})")

    def write(self, text, secs):
        i = self.active_glow or 0
        self.js(self.glows[i], f"g.write({json.dumps(text)}, {secs})")

    def cursor(self, x, y, action):
        for i, (dx, dy, w, h) in enumerate(self.disp):
            g = self.glows[i]
            if dx <= x < dx + w and dy <= y < dy + h:
                self.js(g, f"g.cursor({x - dx:.1f},{y - dy:.1f},{json.dumps(action)})")
            else:
                self.js(g, "g.hide()")


UIX = UI()
TOKEN = uuid.uuid4().hex  # for POST /command (local shortcuts/tests); written to .token, readable only by you
BUSY = threading.Event()
PREV_APP = None


# ---------------------------------------------------------------- voice out (Kokoro)

class Voice:
    def __init__(self, voice, speed, enabled=True):
        self.voice, self.speed, self.enabled = voice, speed, enabled
        self.k = None
        self.proc = None
        self.speaking_until = 0.0
        self.spoken = collections.deque(maxlen=20)  # (start, end) of everything we played
        self.lock = threading.Lock()
        if enabled:
            threading.Thread(target=self._load, daemon=True).start()

    def _load(self):
        import kokoro_onnx
        self.k = kokoro_onnx.Kokoro(str(KOKORO / "models/kokoro-v1.0.onnx"), str(KOKORO / "voices/voices-v1.0.bin"))
        log("kokoro ready")

    def busy(self):
        return time.time() < self.speaking_until

    def overlaps(self, a, b):
        """True if [a, b] overlaps anything Max itself said (so the mic heard our own voice)."""
        if self.busy():
            return True
        return any(a < e + 0.6 and b > st - 0.3 for st, e in self.spoken)

    def stop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
            self.speaking_until = 0

    def say(self, text):
        if not self.enabled or not text:
            return
        threading.Thread(target=self._say, args=(text,), daemon=True).start()

    def _say(self, text):
        import soundfile as sf
        for _ in range(50):
            if self.k:
                break
            time.sleep(0.1)
        if not self.k:
            return
        try:
            audio, sr = self.k.create(text[:400], voice=self.voice, speed=self.speed, lang="en-us")
        except Exception as e:  # noqa: BLE001
            log("tts", e)
            return
        path = tempfile.mktemp(suffix=".wav")
        sf.write(path, audio, sr)
        if os.environ.get("FREEFALL_REC"):  # keep a clean copy of every reply for video editing
            rec = HERE / "recordings" / "tts"
            rec.mkdir(parents=True, exist_ok=True)
            sf.write(rec / f"{time.time():.3f}.wav", audio, sr)
        self.stop()
        with self.lock:
            st = time.time()
            self.speaking_until = st + len(audio) / sr + 0.6
            self.proc = subprocess.Popen(["afplay", path])
        self.proc.wait()
        self.spoken.append((st, time.time()))
        log(f"spoke {st:.3f}: {text[:80]}")
        os.unlink(path)


def chime(name="Tink"):
    subprocess.Popen(["afplay", "-v", "0.5", f"/System/Library/Sounds/{name}.aiff"])


# ---------------------------------------------------------------- ears (mic -> VAD -> whisper-server)

class EchoCancelledMic:
    """Mic through Apple's voice processing (like FaceTime): removes whatever the Mac itself is playing
    (music, videos) so the user's voice still gets through. Gives 16 kHz mono int16, like ffmpeg did."""

    def __init__(self):
        import queue
        import AVFoundation as A
        self.q = queue.Queue()
        self.pending = b""
        self.engine = A.AVAudioEngine.alloc().init()
        inp = self.engine.inputNode()
        ok, err = inp.setVoiceProcessingEnabled_error_(True, None)
        if not ok:
            raise RuntimeError(f"voice processing unavailable: {err}")
        try:  # don't turn the user's music down while we listen
            inp.setVoiceProcessingOtherAudioDuckingConfiguration_(
                A.AVAudioVoiceProcessingOtherAudioDuckingConfiguration(False, A.AVAudioVoiceProcessingOtherAudioDuckingLevelMin))
        except Exception as e:  # noqa: BLE001
            log("ducking config", e)
        fmt = inp.outputFormatForBus_(0)
        self.sr = fmt.sampleRate()
        log("echo-cancelled mic", self.sr, "Hz,", fmt.channelCount(), "ch")

        def tap(buf, when):
            n = buf.frameLength()
            x = np.frombuffer(buf.floatChannelData()[0].as_buffer(n), dtype=np.float32).copy()
            self.q.put(x)
        inp.installTapOnBus_bufferSize_format_block_(0, 1024, fmt, tap)
        self.engine.prepare()
        ok, err = self.engine.startAndReturnError_(None)
        if not ok:
            raise RuntimeError(f"audio engine failed: {err}")

    def _to16k(self, x):
        f = self.sr / 16000
        if abs(f - round(f)) < 1e-6:
            k = int(round(f))
            x = x[: len(x) // k * k].reshape(-1, k).mean(axis=1)
        else:
            n = int(len(x) / f)
            x = np.interp(np.arange(n) * f, np.arange(len(x)), x)
        return (np.clip(x * 1.0, -1, 1) * 32767).astype(np.int16).tobytes()

    def close(self):
        try:
            self.engine.stop()
            self.engine.inputNode().removeTapOnBus_(0)
        except Exception:  # noqa: BLE001
            pass

    def read(self, nbytes):
        while len(self.pending) < nbytes:
            self.pending += self._to16k(self.q.get(timeout=3))  # raises queue.Empty if the mic stalls
        b, self.pending = self.pending[:nbytes], self.pending[nbytes:]
        return b


MUSIC_MODE = [False]
PTT_ONLY = [False]
VIDEO_STATE = ["unknown"]  # what Max last did to the video: playing / paused
FINAL_MODEL = [False]
STT = ["parakeet"]  # set when the accurate (medium) server is up


class Ears(threading.Thread):
    FRAME = 480  # 30 ms at 16 kHz

    def __init__(self, on_text, voice):
        super().__init__(daemon=True)
        self.on_text, self.voice = on_text, voice
        self.q = collections.deque()
        self.cv = threading.Condition()

    def run(self):
        threading.Thread(target=self._transcriber, daemon=True).start()
        read = self._open_mic()
        floor, onset, silence, voiced = -55.0, 0, 0, 0
        u_start, last_partial = 0.0, 0
        pre = collections.deque(maxlen=22)
        ring = collections.deque(maxlen=200)  # last 6 s, for wake-word scans over music
        buf, speech, last_lvl = [], False, 0
        ptt_buf, ptt_was = [], False
        cmd_buf, cmd_peak = None, -99.0  # recording a command after a wake word heard over music
        nbytes = self.FRAME * 2
        SCAN_AFTER = 133  # 4 s of non-stop sound = music/noise (commands are shorter): start scanning
        SCAN_WIN = 100    # each scan looks at the last 3 s
        SCAN_EVERY = 33   # ~1 s
        MAX_FRAMES = 230  # 7 s
        since_scan = 0
        while True:
            try:
                b = read(nbytes)
            except Exception as e:  # noqa: BLE001  (mic stalled, device changed...)
                stalls = [t for t in getattr(self, "stalls", []) if time.time() - t < 60] + [time.time()]
                self.stalls = stalls
                if len(stalls) >= 3 and MUSIC_MODE[0]:
                    MUSIC_MODE[0] = False
                    log("echo-cancelled mic keeps stalling; using the normal mic")
                log("mic stalled, restarting:", type(e).__name__)
                read = self._open_mic()
                continue
            if not b or len(b) < nbytes:
                log("mic stream ended, restarting")
                time.sleep(1)
                read = self._open_mic()
                continue
            x = np.frombuffer(b, np.int16).astype(np.float32) / 32768
            db = 20 * math.log10(float(np.sqrt(np.mean(x * x))) + 1e-9)
            now = time.time()
            ring.append(b)
            self.frame_no = getattr(self, "frame_no", 0) + 1
            if now - last_lvl > 0.06:
                last_lvl = now
                UIX.level(max(0.0, min(1.0, (db - floor - 4) / 28)) if not self.voice.busy() else 0.0)

            # --- 1. hold-to-talk: everything said while the key is down is the command
            if PTT["on"]:
                if not ptt_was:
                    ptt_buf, ptt_was = list(pre), True
                    speech, cmd_buf = False, None
                    PTT["partial"], last_partial = "", 0
                ptt_buf.append(b)
                # live words in the panel while you talk (like Freefall's partial transcripts)
                # (live transcript in the panel is off: the user doesn't want their words shown)
                continue
            if ptt_was:
                ptt_was = False
                if len(ptt_buf) > 12:
                    self._push(b"".join(ptt_buf), True)
                pre.clear()
                continue

            if PTT_ONLY[0]:
                continue
            # --- 2. wake word was heard over music: music is ducked now, record until the user pauses
            hit = self.scan_hit
            if hit is not None and cmd_buf is None:
                self.scan_hit = None
                back = min(len(ring), self.frame_no - hit + 1)
                cmd_buf = list(ring)[-back:]  # from the start of the window that had "Max"
                cmd_peak, silence, speech = -99.0, 0, False
            if cmd_buf is not None:
                cmd_buf.append(b)
                cmd_peak = max(cmd_peak, db)
                silence = silence + 1 if db < max(floor + 4, cmd_peak - 15) else 0
                if (silence >= 18 and len(cmd_buf) > 50) or len(cmd_buf) > 300:
                    self._push(b"".join(cmd_buf), True)
                    cmd_buf, pre = None, collections.deque(maxlen=10)
                    floor = -55.0
                continue

            # --- 3. normal hands-free: voice activity -> sentence -> whisper -> wake word
            if not speech:
                floor = floor * 0.98 + db * 0.02 if db < floor + 8 else floor * 0.999 + db * 0.001
                floor = max(-75.0, min(floor, -25.0))
                onset = onset + 1 if db > floor + 10 and db > -50 else 0
                pre.append(b)
                if onset >= 3:
                    speech, buf, silence, voiced = True, list(pre), 0, onset
                    u_start = now - len(pre) * 0.03  # pre-roll keeps ~0.65 s so a short "Max" isn't clipped
                    since_scan = 0
            else:
                buf.append(b)
                if db < floor + 7:
                    silence += 1
                else:
                    silence, voiced = 0, voiced + 1
                # non-stop sound (music): scan the last 2.4 s for "Max" about once a second
                if len(buf) >= SCAN_AFTER:
                    since_scan += 1
                    if since_scan >= SCAN_EVERY and not self.scanning:
                        since_scan = 0
                        self._scan(b"".join(list(ring)[-SCAN_WIN:]), self.frame_no - SCAN_WIN)
                if silence >= 20:  # 0.6 s pause ends a sentence
                    speech = False
                    pre.clear()
                    u_end = now - silence * 0.03
                    if voiced >= 8 and not self.voice.overlaps(u_start, u_end):
                        self._push(b"".join(buf[-MAX_FRAMES:]), False)
                    elif voiced >= 8:
                        log("ignored our own voice")
                elif len(buf) > MAX_FRAMES * 3:  # endless sound: keep scanning, don't build a huge blob
                    buf = buf[-MAX_FRAMES:]

    # wake-word scan over music: whisper the last 2.4 s; if it starts with "Max", duck and record
    scanning = False
    scan_hit = None

    def _scan(self, pcm, start_no):
        self.scanning = True

        def go():
            try:
                if time.time() - getattr(self, "last_hit", 0) < 3:
                    return
                text = whisper(pcm)
                if text:
                    log("scan:", text[:70])
                if text and scan_wake(text):
                    self.last_hit = time.time()
                    log("wake word over music:", text)
                    duck()
                    chime("Tink")
                    UIX.set(state="awake", status="Listening…", main="Go ahead", mainStyle="dim")
                    self.scan_hit = start_no
            finally:
                self.scanning = False
        threading.Thread(target=go, daemon=True).start()

    def _open_mic(self):
        old = getattr(self, "src", None)
        if old is not None:
            old.close()
        self.src = None
        try:
            if not MUSIC_MODE[0]:
                raise RuntimeError("normal mic")
            # Core Audio needs the engine built on the main thread (it stalled when built on this one)
            from PyObjCTools import AppHelper
            box, done = {}, threading.Event()

            def make():
                try:
                    box["mic"] = EchoCancelledMic()
                except Exception as e:  # noqa: BLE001
                    box["err"] = e
                done.set()
            AppHelper.callAfter(make)
            if not done.wait(8):
                raise RuntimeError("audio engine didn't start")
            if "err" in box:
                raise box["err"]
            self.src = box["mic"]
            return self.src.read
        except Exception as e:  # noqa: BLE001
            log("mic:", e)
            if getattr(self, "ff", None) is not None:
                self.ff.kill()
            self.ff = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "avfoundation", "-i",
                                        f":{mic_index()}", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                                       stdout=subprocess.PIPE)
            return self.ff.stdout.read

    partial_busy = False

    def _partial(self, pcm, sid):
        self.partial_busy = True

        def go():
            try:
                text = whisper(pcm)
                if text and PTT["on"] and PTT["sid"] == sid:
                    PTT["partial"] = text
                    shown = text if len(text) <= 46 else "…" + text[-45:]
                    UIX.set(state="awake", status="Listening…", main=shown, mainStyle="quote")
            finally:
                self.partial_busy = False
        threading.Thread(target=go, daemon=True).start()

    def _push(self, pcm, direct):
        with self.cv:
            self.q.append((pcm, direct))
            self.cv.notify()

    def _transcriber(self):
        while True:
            with self.cv:
                while not self.q:
                    self.cv.wait()
                pcm, direct = self.q.popleft()
            t = time.time()
            text = whisper(pcm, WHISPER_FINAL_PORT) if direct and FINAL_MODEL[0] else ""
            if not text:
                text = whisper(pcm)
            log(f"heard{' (key)' if direct else ''} ({time.time() - t:.2f}s):", text)
            if direct:
                save_clip(pcm, text)
            if direct:
                unduck()
            if text:
                self.on_text(text, direct)
            elif direct:
                UIX.set(state="idle", status="Didn't catch that", main="Hold right ⌥ and speak", mainStyle="dim")


PTT = {"on": False, "src": None, "sid": 0, "partial": ""}


PARAKEET = {"asr": None, "lock": threading.Lock()}


def load_parakeet():
    """NVIDIA Parakeet v3 (int8, ONNX) on this Mac: ~0.05 s per command, like Freefall's recommended on-device model."""
    try:
        import onnx_asr
        t = time.time()
        PARAKEET["asr"] = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v3", quantization="int8")
        PARAKEET["asr"].recognize(np.zeros(16000, np.float32), sample_rate=16000)  # warm up
        log(f"parakeet ready ({time.time() - t:.1f}s)")
    except Exception as e:  # noqa: BLE001
        log("parakeet unavailable, using whisper:", e)


def parakeet(pcm):
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
    x = np.concatenate([np.zeros(4000, np.float32), x, np.zeros(3200, np.float32)])
    with PARAKEET["lock"]:
        return (PARAKEET["asr"].recognize(x, sample_rate=16000) or "").strip()


def save_clip(pcm, text):
    """Keep the last 40 push-to-talk clips + what was heard (local only) to tune for the user's accent."""
    try:
        d = HERE / "recordings" / "clips"
        d.mkdir(parents=True, exist_ok=True)
        stem = d / time.strftime("%Y%m%d-%H%M%S")
        with wave.open(str(stem) + ".wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        (Path(str(stem) + ".txt")).write_text(text)
        for old in sorted(d.glob("*.wav"))[:-40]:
            old.unlink(missing_ok=True)
            Path(str(old)[:-4] + ".txt").unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        log("clip", e)


def whisper(pcm, port=None):
    if PARAKEET["asr"] is not None and STT[0] == "parakeet":
        try:
            return parakeet(pcm)
        except Exception as e:  # noqa: BLE001
            log("parakeet error, falling back to whisper:", e)
    wav = io.BytesIO()
    with wave.open(wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 4000 + pcm)  # 0.25 s of silence first: whisper drops a clipped first word less
    boundary = uuid.uuid4().hex
    fields = {"temperature": "0.0", "response_format": "json", "language": "auto", "translate": "true",
              }
    body = b""
    for k, v in fields.items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
             f"Content-Type: audio/wav\r\n\r\n").encode() + wav.getvalue() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port or WHISPER_PORT}/inference", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        text = json.loads(urllib.request.urlopen(req, timeout=30).read()).get("text", "")
    except Exception as e:  # noqa: BLE001
        log("whisper", e)
        return ""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*", "", text).strip()
    return text


# ---------------------------------------------------------------- brain (claude -p + computer MCP)

class Brain:
    """One warm `claude -p` session kept alive (stream-json in/out), so a command starts in ~1 s."""

    def __init__(self, args, voice):
        self.args, self.voice = args, voice
        self.sid, self.sid_used, self.last = None, False, time.time()
        self.proc = None
        self.working = False
        self.cfg = HERE / ".mcp-freefall.json"
        self.cfg.write_text(json.dumps({"mcpServers": {"computer": {
            "command": str(PY), "args": [str(HERE / "computer_mcp.py")],
            "env": {"FREEFALL_DISPLAY": str(args.display), "FREEFALL_UI": f"http://127.0.0.1:{UI_PORT}",
                    "FREEFALL_CONFIRM": "1" if args.confirm else "0"}}}}))
        self.confirm_evt, self.confirm_ok = None, False
        if args.confirm:
            self.system = SYSTEM + CONFIRM_RULE
        else:
            self.system = SYSTEM.replace(SAFETY_CONFIRM_LINE, "") + FULL_PERMISSION + QUIET_RULE
        self.gen = 0
        self.lock = threading.RLock()
        self.spawn(new=True)
        threading.Thread(target=self._refresher, daemon=True).start()

    # --- process management
    def spawn(self, new):
        with self.lock:
            resume = (not new) and self.sid and self.sid_used
            if not resume:
                self.sid, self.sid_used = str(uuid.uuid4()), False
            cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                   "--model", self.args.model, "--effort", self.args.effort,
                   "--tools", "", "--strict-mcp-config", "--mcp-config", str(self.cfg),
                   "--allowedTools", "mcp__computer", "--system-prompt", self.system]
            cmd += ["--resume", self.sid] if resume else ["--session-id", self.sid]
            self.proc = subprocess.Popen(cmd, cwd=HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, text=True, bufsize=1)
            threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
            log("warm session", "resumed" if resume else "new", self.sid[:8])

    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()

    def _refresher(self):  # start a fresh conversation after a long idle, kept warm
        while True:
            time.sleep(20)
            with self.lock:
                if not self.working and self.sid_used and time.time() - self.last > self.args.fresh_after:
                    self._kill()
                    self.spawn(new=True)

    def busy(self):
        return self.working

    def stop(self, quiet=False):
        with self.lock:
            self.gen += 1
            if self.confirm_evt:
                self.confirm_ok = False
                self.confirm_evt.set()
            if self.working:
                STOP.touch()
                self.working = False  # before the kill, so the reader thread doesn't respawn too
                self._kill()
                BUSY.clear()
                UIX.glow(False)
                STOP.unlink(missing_ok=True)
                self.spawn(new=False)  # same conversation, warm again
                if not quiet:
                    UIX.set(state="idle", status="Stopped", main="Ask Max", mainStyle="dim",
                            timer="stop")

    def run(self, command, no_recipe=False):
        if not no_recipe and MAIL["active"] and time.time() - MAIL["t"] < 300:
            if self.mail_step(command):
                return
        if not no_recipe:
            recipe = find_recipe(command)
            if recipe and recipe["name"] == "compose" and self.compose(command):
                return
            app_name = find_app(command)
            if app_name and not recipe:
                recipe = {"name": f"open {app_name}", "run": [{"app": app_name}]}
            short = not recipe or len(command.split()) <= recipe.get("max_words", 99)  # details? let Claude fill them
            if recipe and recipe.get("run") and short and self.run_direct(command, recipe):
                return
            plain = re.sub(r"\s+(?:in|on|using)\s+(?:google\s+)?(?:chrome|safari)\W*$", "", command, flags=re.I)
            it = None if recipe else instant.match(plain, last_scroll=self.last_scroll, now=time.time(),
                                                   app=frontmost_app())
            if it is not None:
                steps = self.instant_steps(it)
                if steps and self.run_direct(command, {"name": f"instant {it.kind}", "run": steps}):
                    return
        with self.lock:
            interrupted = self.working
            if interrupted:
                self.stop(quiet=True)
            self.voice.stop()
            if self.proc is None or self.proc.poll() is not None:
                self.spawn(new=False)
            prompt = f"(I interrupted you.) {command}" if interrupted else command
            recipe = None if no_recipe else find_recipe(command)
            if recipe and recipe.get("do"):
                prompt += f"\n\n[Tested fast path — follow it exactly, no extra checks]: {recipe['do']}"
                log("recipe:", recipe["name"])
            STOP.unlink(missing_ok=True)
            UIX.steps = []
            UIX.set(state="thinking", status="Thinking…", main="Working on it", mainStyle="dim", timer="start")
            BUSY.set()
            UIX.glow(True)
            self.gen += 1
            self.cur = {"command": command, "gen": self.gen, "reply": ""}
            self.t0 = time.time()
            self.working = True
            self.sid_used = True
            try:
                self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
                self.proc.stdin.flush()
            except Exception as e:  # noqa: BLE001
                log("send failed", e)
                self._kill()
                self.spawn(new=False)
                self.proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
                self.proc.stdin.flush()
            log("run:", command)

    last_scroll = None  # (time, dy) for "again" / "a little more"

    def instant_steps(self, it):
        if it.kind == "open":
            r = resolve_open(it.text)
            if r is None:
                return None
            return [{"url": r[1]}] if r[0] == "url" else [{"open_path": r[1]}] if r[0] == "path" else [{"app": r[1]}]
        if it.kind == "press":
            return [{"key": it.text}]
        if it.kind == "type":
            return [{"type": it.text}]
        if it.kind == "click":
            return [{"click": it.button, "count": it.count}]
        if it.kind in ("scroll", "repeat"):
            dy = it.dy
            if it.kind == "repeat":
                dy = instant.scaled(it.dy, it.scale)
            return [{"scroll": dy, "pages": it.pages}]
        return None

    # ---------- email mode: compose, then fill To / Subject / Message by voice, then "send"
    def _goto(self, field):
        """Key presses that move Gmail's focus from the tracked field to `field`."""
        cur = MAIL["focus"]
        if cur not in MAIL_FIELDS:
            return None
        d = MAIL_FIELDS.index(field) - MAIL_FIELDS.index(cur)
        MAIL["focus"] = field
        return [{"key": "tab" if d > 0 else "shift+tab"}] * abs(d)

    def _to_steps(self, who):
        addr, label = resolve_recipient(who)
        move = self._goto("to")
        if move is None:
            return None, label
        return move + [{"type": addr}, {"wait": 1.4}, {"key": "return"}, {"wait": 0.3}], label

    def compose(self, command):
        to, body, subject = parse_mail(command)
        if to and body:
            return False  # everything in one sentence: the one-shot compose recipe handles it
        steps = [{"url": "https://mail.google.com/mail/?view=cm&fs=1", "browser": "Google Chrome"},
                 {"wait_loaded": True, "timeout": 20, "settle": 1.5}]
        MAIL.update(active=True, focus="to", t=time.time())
        if to:
            more, _ = self._to_steps(to)
            steps += more or []
        if subject:
            steps += (self._goto("subject") or []) + [{"type": subject}]
        log("mail: compose", to, subject)
        return self.run_direct(command, {"name": "compose (new email)", "run": steps})

    def mail_step(self, command):
        """One spoken piece of the email being written. Returns False if it isn't about the email."""
        t = command.strip()
        low = t.lower().strip(" .!?")
        low = re.sub(r"^(?:ok(?:ay)?|so|and|i mean|now|then|max)[,\s]+", "", low)
        if re.fullmatch(r"(?:please\s+)?send(?: it| the (?:mail|email|message)| mail| email| now)?(?: please)?", low):
            MAIL["active"] = False
            return self.run_direct(command, {"name": "send email", "run": [{"app": "Google Chrome"}, {"wait": 0.3},
                                                                          {"key": "cmd+return"}]})
        if re.fullmatch(r"(?:cancel|discard|close)(?: it| the (?:mail|email|draft))?", low):
            MAIL["active"] = False
            return False
        m = re.match(r"^(?:set |add |put |change |the )?(?:subject|title|heading)\s*(?:is|as|to|:|-)?\s+(.+)$", t.strip(" ."),
                     re.I) or re.match(r"^(?:ok(?:ay)?|so|and|i mean|now)[,\s]+(?:the )?(?:subject|title)\s*(?:is|as|to|:)?\s+(.+)$",
                                       t.strip(" ."), re.I)
        if m:
            move = self._goto("subject")
            if move is None:
                return False
            text = m.group(1).strip(" .")
            text = text[0].upper() + text[1:]
            MAIL["t"] = time.time()
            return self.run_direct(command, {"name": "email subject", "run": [{"app": "Google Chrome"}, {"wait": 0.3}]
                                             + move + [{"key": "cmd+a"}, {"type": text}]})
        m = re.match(r"^(?:(?:the )?(?:message|body|mail)\s*(?:is|:)?|saying|say|write|type)\s+(?:that\s+)?(.+)$", t, re.I)
        to_like = re.match(r"^to\s+\S", low) or spoken_email(low) or (
            len(low.split()) <= 3 and MAIL["focus"] == "to" and not find_recipe(t) and not instant.match(t))
        if not m and to_like:
            steps, label = self._to_steps(t)
            if steps is None:
                return False
            MAIL["t"] = time.time()
            return self.run_direct(command, {"name": f"email to {label}", "run": [{"app": "Google Chrome"}, {"wait": 0.3}]
                                             + steps})
        if not m:
            r = find_recipe(t)
            if (r and r["name"] not in ("compose", "sendmail")) or instant.match(t) or find_app(t):
                MAIL["active"] = False  # a different command: leave email mode
                return False
        body = (m.group(1) if m else t).strip()
        body = re.sub(r"\bsky\s?(deck|dive|desk)\b", "Skydive", body, flags=re.I)
        body = re.sub(r"\bchat\s?(gpt|deputy|g p t)\b", "ChatGPT", body, flags=re.I)
        body = body[0].upper() + body[1:]
        if body[-1] not in ".!?":
            body += "."
        move = self._goto("body")
        if move is None:
            return False
        MAIL["t"] = time.time()
        return self.run_direct(command, {"name": "email message", "run": [{"app": "Google Chrome"}, {"wait": 0.3}]
                                         + move + [{"key": "cmd+a"}, {"type": body}]})

    def run_direct(self, command, recipe):
        """Pre-decided demo steps, run instantly by Max itself (no thinking needed)."""
        from urllib.parse import quote
        to, body, subject = parse_mail(command)
        low = command.lower()
        try:
            contacts = json.loads((HERE / "contacts.json").read_text())
        except Exception:  # noqa: BLE001
            contacts = {}
        email = contacts.get(to.lower(), "") if to else ""
        ctx = {"expr": parse_expr(command), "number": parse_volume(command), "claude_prompt": CLAUDE_PROMPT,
               "mail_to_email_q": quote(email),
               "who": "YouTube" if "youtube" in low and "instagram" not in low else "Instagram",
               "mail_to": to, "mail_body_q": quote(body), "mail_subject_q": quote(subject) or "%20"}
        steps = recipe["run"]
        if recipe.get("run_by_name") and not email:  # no saved address: type the name and pick the suggestion
            steps = recipe["run_by_name"]
        needed = re.findall(r"\{(\w+)\}", json.dumps(steps))
        if any(not ctx.get(k) for k in needed):
            if recipe.get("run_bare"):
                steps = recipe["run_bare"]  # e.g. "open calculator" with no sum: just open it
            else:
                return False  # couldn't parse (e.g. no number): let Claude handle it
        recipe = dict(recipe, run=steps)
        if self.working:
            self.stop(quiet=True)
        self.voice.stop()
        self.gen += 1
        gen = self.gen
        UIX.steps = []
        UIX.set(state="working", status="Working", main="Working on it", mainStyle="dim", timer="start")
        BUSY.set()
        UIX.glow(True)
        log("direct:", recipe["name"], "|", command)
        t0 = time.time()

        def go():
            import computer_mcp as CM
            try:
                for st in recipe["run"]:
                    if gen != self.gen:
                        return
                    st = {k: (re.sub(r"\{(\w+)\}", lambda m: str(ctx.get(m.group(1), m.group(0))), v)
                              if isinstance(v, str) else v) for k, v in st.items()}
                    if "write" in st:
                        UIX.write(st["write"], float(st.get("seconds", 5)))
                        label = f"Writing “{st['write']}”"
                    elif "url" in st:
                        label = open_url_fast(st["url"], st.get("browser", ""))
                        if "youtube.com/watch" in st["url"]:
                            VIDEO_STATE[0] = "playing"
                    elif "app" in st:
                        subprocess.run(["open", "-a", st["app"]], timeout=10)
                        label = f"Opening {st['app']}"
                    elif "key" in st:
                        CM._key(st["key"])
                        label = f"Pressing {_keys(st['key'])}"
                    elif "type" in st:
                        CM._type(st["type"])
                        label = f"Typing “{st['type'][:28]}”"
                    elif "scroll" in st:
                        dy = do_scroll(int(st["scroll"]), float(st.get("pages", 0) or 0))
                        self.last_scroll = (time.time(), dy)
                        label = f"Scrolling {'down' if dy > 0 else 'up'}"
                    elif "click" in st:
                        CM._click(None, st["click"], int(st.get("count", 1)))
                        label = "Double-clicking" if int(st.get("count", 1)) == 2 else ("Right-clicking" if st["click"] == "right" else "Clicking")
                    elif "wait_loaded" in st:  # until Chrome's tab has finished loading (+ a settle delay)
                        end = time.time() + float(st.get("timeout", 15))
                        time.sleep(0.8)
                        while time.time() < end and gen == self.gen:
                            r = subprocess.run(["osascript", "-e", 'tell application "Google Chrome" to get loading of active tab of front window'],
                                               capture_output=True, text=True, timeout=5)
                            if r.stdout.strip() == "false":
                                break
                            time.sleep(0.3)
                        time.sleep(float(st.get("settle", 1.5)))
                        continue
                    elif "media" in st:
                        playing = chrome_video_playing()
                        if playing is None:
                            playing = VIDEO_STATE[0] == "playing"
                        if st["media"] == "pause" and playing is False:
                            label = "Video already paused"
                        elif st["media"] == "play" and playing is True:
                            label = "Video already playing"
                        else:
                            media_play_pause()
                            label = "Pausing the video" if st["media"] != "play" else "Playing the video"
                        VIDEO_STATE[0] = "playing" if st["media"] == "play" else "paused"
                    elif "gesture" in st:
                        label = self.wait_gesture(st, gen, t0)
                        if label is None:
                            return
                    elif "clear" in st:
                        UIX.draw([], 0)
                        label = "Clearing drawings"
                    elif "open_path" in st:
                        subprocess.run(["open", st["open_path"]], timeout=10)
                        label = f"Opening {Path(st['open_path']).name}"
                    elif "volume" in st:
                        subprocess.run(["osascript", "-e", f"set volume output volume {int(st['volume'])}"], timeout=5)
                        label = f"Volume {st['volume']}%"
                    elif "wait" in st:
                        time.sleep(float(st["wait"]))
                        continue
                    else:
                        continue
                    UIX.steps.append({"t": f"{time.time() - t0:.1f}s", "text": label})
                    log("  step:", label)
                    UIX.set(state="working", status="Working", main="Working on it", mainStyle="dim")
            except Exception as e:  # noqa: BLE001
                log("direct error:", e)
            dt = time.time() - t0
            if gen != self.gen:
                return
            BUSY.clear()
            UIX.glow(False)
            n = len(UIX.steps)
            UIX.set(state="done", status=f"{dt:.1f}s · {n} step{'s' if n != 1 else ''}", main="Done",
                    mainStyle="", timer="clear")
            log(f"done {dt:.1f}s (direct): {recipe['name']}")
            if recipe.get("then"):  # a part that needs eyes (e.g. read the travel time): Claude does it
                self.run(recipe["then"], no_recipe=True)
            else:
                def back_to_idle(g=self.gen):
                    time.sleep(6)
                    if g == self.gen and not self.working:
                        UIX.set(state="idle", status="Max", main="Ask Max", mainStyle="dim")
                threading.Thread(target=back_to_idle, daemon=True).start()
        threading.Thread(target=go, daemon=True).start()
        return True

    def wait_gesture(self, st, gen, t0):
        """Watch Photo Booth's live preview until the user shows the gesture, then press the key (take the photo)."""
        import gestures
        UIX.steps.append({"t": f"{time.time() - t0:.1f}s", "text": "Waiting for your 👍"})
        UIX.set(state="working", status="Watching", main="Show a thumbs up 👍", mainStyle="dim")
        seen, end = 0, time.time() + float(st.get("timeout", 30))
        while time.time() < end:
            if gen != self.gen:
                return None
            try:
                up = gestures.thumbs_up(st.get("app", "Photo Booth"))
            except Exception as e:  # noqa: BLE001
                log("gesture", e)
                up = False
            seen = seen + 1 if up else 0
            if seen >= 2:  # two frames in a row, so a passing hand doesn't trigger it
                subprocess.run(["open", "-a", st.get("app", "Photo Booth")], timeout=5)
                time.sleep(0.25)
                import computer_mcp as CM
                CM._key(st.get("key", "cmd+t"))
                return "Thumbs up seen: photo taken 📸"
            time.sleep(0.12)
        return "No thumbs up seen"

    def _read(self, proc):
        for line in proc.stdout:
            if proc is not self.proc:
                return
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not self.working:
                continue
            cur = self.cur
            if ev.get("type") == "assistant":
                for b in ev["message"].get("content", []):
                    if b.get("type") == "tool_use":
                        UIX.steps.append({"t": f"{time.time() - self.t0:.1f}s", "text": describe(b["name"], b.get("input", {}))})
                        UIX.set(state="working", status="Working", main="Working on it", mainStyle="dim")
                    elif b.get("type") == "text" and b.get("text", "").strip():
                        cur["reply"] = b["text"].strip()
            elif ev.get("type") == "result":
                err = ""
                if ev.get("is_error") or ev.get("subtype") != "success":
                    err = str(ev.get("result") or ev.get("subtype"))
                elif ev.get("result"):
                    cur["reply"] = ev["result"].strip()
                self._finish(cur, err)
        # the process ended
        with self.lock:
            crashed = proc is self.proc and self.working
        if crashed:
            err = (proc.stderr.read() or "").strip()[-200:] or "Claude stopped unexpectedly."
            self._finish(self.cur, err)
            self.spawn(new=False)

    def _finish(self, cur, err):
        if cur["gen"] != self.gen:
            return
        self.working = False
        self.last = time.time()
        BUSY.clear()
        UIX.glow(False)
        dt = time.time() - self.t0
        if err:
            UIX.set(state="error", status="Error", main=err, mainStyle="dim", timer="stop")
            log("error:", err)
            return
        reply = cur["reply"].strip()
        n = len(UIX.steps)
        quiet_done = reply.rstrip(".!").lower() in ("", "done")
        UIX.set(state="done", status=f"Done · {dt:.1f}s · {n} step{'s' if n != 1 else ''}",
                main="Done" if quiet_done else reply, mainStyle="", timer="clear")
        log(f"done {dt:.1f}s:", reply)
        if not quiet_done:
            self.voice.say(reply)

        def back_to_idle(g=self.gen):
            time.sleep(6)
            if g == self.gen and not self.working:
                UIX.set(state="idle", status="Max", main="Ask Max", mainStyle="dim")
        threading.Thread(target=back_to_idle, daemon=True).start()

    # called from the HTTP thread; blocks until answered
    def confirm(self, text):
        evt = threading.Event()
        self.confirm_evt, self.confirm_ok = evt, False
        UIX.set(state="confirm", status="Needs your OK", main=f"“{text}”", mainStyle="quote", ask=text, askSecs=60)
        chime("Glass")
        evt.wait(60)
        ok = self.confirm_ok
        self.confirm_evt = None
        if self.working:
            UIX.set(state="working", status="Working" if ok else "Not approved", main=f"“{text}”", mainStyle="quote")
        log("confirm", ok, text)
        return ok

    def answer(self, ok, src="?"):
        log("answer", ok, "from", src)
        if self.confirm_evt:
            self.confirm_ok = bool(ok)
            self.confirm_evt.set()


def do_scroll(dy, pages=0.0):
    """Scroll at the pointer: dy pixels (down > 0) or `pages` screens (85% of the screen's height)."""
    import Quartz as Q
    loc = Q.CGEventGetLocation(Q.CGEventCreate(None))
    if pages:
        h = 900
        for x, y, w, hh in displays():
            if x <= loc.x < x + w and y <= loc.y < y + hh:
                h = hh
        dy = int(math.copysign(max(instant.NOTCH_PX, round(abs(pages) * h * instant.PAGE_FRACTION)), pages))
    step = 60 if dy > 0 else -60
    left = dy
    while left:  # smooth: many small pixel scrolls
        d = step if abs(left) > abs(step) else left
        ev = Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitPixel, 1, -d)
        Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, 0x46524545)
        Q.CGEventPost(Q.kCGHIDEventTap, ev)
        left -= d
        time.sleep(0.008)
    return dy


def open_url_fast(url, browser=""):
    from urllib.parse import urlparse
    u = urlparse(url)
    host = u.netloc.lower().removeprefix("www.")
    is_home = u.path in ("", "/") and not u.query
    for b in ([browser] if browser else ["Google Chrome", "Safari"]):
        if b not in ("Google Chrome", "Safari"):
            continue
        if subprocess.run(["pgrep", "-xq", b]).returncode != 0:
            continue
        r = subprocess.run(["osascript", str(HERE / "tabs.applescript"), b, host, "" if is_home else url],
                           capture_output=True, text=True, timeout=10)
        if r.stdout.strip() == "reused":
            return f"Opening {host}"
    subprocess.run(["open", "-a", browser, url] if browser else ["open", url], timeout=10)
    return f"Opening {host}"


# ---------------------------------------------------------------- local HTTP for the computer server

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n) or b"{}")
        out = {"ok": True}
        if self.path == "/event":
            if data.get("type") == "cursor":
                UIX.cursor(data["x"], data["y"], data.get("action", "move"))
            elif data.get("type") == "screen":
                UIX.screen(data["bounds"])
            elif data.get("type") == "draw":
                UIX.draw(data.get("shapes", []), float(data.get("seconds", 8)))
            elif data.get("type") == "write":
                UIX.write(data.get("text", ""), float(data.get("seconds", 6)))
        elif self.path == "/command":
            if self.headers.get("X-Freefall-Token") != TOKEN:
                self.send_response(403)
                self.end_headers()
                return
            threading.Thread(target=on_text, args=(data.get("text", ""), True), daemon=True).start()
        elif self.path == "/confirm":
            out = {"ok": BRAIN.confirm(data.get("text", ""))}
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- wake word routing

AWAKE_UNTIL = [0.0]
DUCK = {"prev": None}


def duck():
    """Turn loud music down while we wait for the command after a bare "Max"."""
    if os.environ.get("FREEFALL_NODUCK"):  # testing only
        return
    try:
        v = int(subprocess.run(["osascript", "-e", "output volume of (get volume settings)"],
                               capture_output=True, text=True, timeout=3).stdout.strip())
        if DUCK["prev"] is None and v > 25:
            DUCK["prev"] = v
            subprocess.run(["osascript", "-e", "set volume output volume 20"], timeout=3)
    except Exception as e:  # noqa: BLE001
        log("duck", e)


def unduck():
    if DUCK["prev"] is not None:
        subprocess.run(["osascript", "-e", f"set volume output volume {DUCK['prev']}"], timeout=3)
        DUCK["prev"] = None


def on_text(text, direct=False):
    t = text.strip()
    if direct:  # hold-to-talk: no wake word needed
        AWAKE_UNTIL[0] = time.time() + 1
    if BRAIN.confirm_evt:  # waiting for allow / stop
        low = t.lower()
        if NO.search(low):
            BRAIN.answer(False, "voice: " + t)
            return
        if YES.search(low):
            BRAIN.answer(True, "voice: " + t)
            return
        # anything else is a new command: fall through (run() interrupts the waiting task)
    after = wake_split(t)
    awake = time.time() <= AWAKE_UNTIL[0]
    if after is None and not awake:
        return  # not for us
    rest = (after if after is not None else t).strip(" ,.!?:;-").strip()
    if direct and not rest:
        direct = False  # behave like a bare "Max": wait 8 s for the command, music stays down
    if after is None and not direct and len(rest.split()) < 2 and not STOP_WORDS.match(rest):
        return  # a stray sound while waiting (e.g. the chime), not a command
    if rest and STOP_WORDS.match(rest) and BRAIN.busy() and \
            not re.search(r"\b(trailer|video|youtube|music|song|avengers|playing)\b", rest, re.I):
        BRAIN.stop()
        BRAIN.voice.stop()
        chime("Pop")
        return
    if not rest and not direct:
        AWAKE_UNTIL[0] = time.time() + 8
        BRAIN.voice.stop()
        duck()
        chime("Tink")
        UIX.set(state="awake", status="Listening…", main="Go ahead", mainStyle="dim")

        def sleep_again(until=AWAKE_UNTIL[0]):
            time.sleep(8.2)
            if AWAKE_UNTIL[0] == until:
                unduck()
            if AWAKE_UNTIL[0] == until and not BRAIN.busy():
                UIX.set(state="idle", status="Max", main="Ask Max", mainStyle="dim")
        threading.Thread(target=sleep_again, daemon=True).start()
        return
    AWAKE_UNTIL[0] = 0
    unduck()
    if not direct:
        chime("Tink")
    BRAIN.run(rest[0].upper() + rest[1:])


# ---------------------------------------------------------------- Esc twice = stop

def install_esc_monitor():
    import AppKit
    import Quartz as Q
    last = [0.0]

    def handler(ev):
        try:
            if ev.keyCode() != 53:
                return
            cg = ev.CGEvent()
            if cg is not None and Q.CGEventGetIntegerValueField(cg, Q.kCGEventSourceUserData) == 0x46524545:
                return  # Claude's own Esc
            now = time.time()
            if now - last[0] < 0.8 and (BRAIN.busy() or BRAIN.confirm_evt):
                threading.Thread(target=lambda: (BRAIN.stop(), chime("Pop")), daemon=True).start()
            last[0] = now
        except Exception as e:  # noqa: BLE001
            log("esc", e)
    UIX._esc = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(AppKit.NSEventMaskKeyDown, handler)

    def ptt_press(src):
        if PTT["on"]:
            return
        PTT["on"], PTT["src"], PTT["sid"] = True, src, PTT.get("sid", 0) + 1

        def pressed():
            BRAIN.voice.stop()
            chime("Tink")
            UIX.set(state="awake", status="Listening…", main="Speak, then let go", mainStyle="dim")
            duck()
        threading.Thread(target=pressed, daemon=True).start()

    def ptt_release(src):
        if not PTT["on"] or PTT.get("src") != src:
            return
        PTT["on"] = False
        threading.Thread(target=lambda: UIX.set(state="thinking", status="Got it…", main="Working on it",
                                                mainStyle="dim"), daemon=True).start()

    def flags(ev):  # hold the RIGHT Option key to talk; letting go of Control ends a ⌃Space talk
        try:
            if ev.keyCode() == 61:
                if ev.modifierFlags() & AppKit.NSEventModifierFlagOption:
                    ptt_press("ropt")
                else:
                    ptt_release("ropt")
            elif PTT.get("src") == "ctrlspace" and not (ev.modifierFlags() & AppKit.NSEventModifierFlagControl):
                ptt_release("ctrlspace")
        except Exception as e:  # noqa: BLE001
            log("ptt", e)

    def keys(ev):  # hold ⌃Space (Control+Space) to talk, like Freefall
        try:
            if ev.keyCode() != 49:
                return
            ctrl = bool(ev.modifierFlags() & AppKit.NSEventModifierFlagControl)
            if ev.type() == AppKit.NSEventTypeKeyDown and ctrl and not ev.isARepeat():
                ptt_press("ctrlspace")
            elif ev.type() == AppKit.NSEventTypeKeyUp:
                ptt_release("ctrlspace")
        except Exception as e:  # noqa: BLE001
            log("ptt keys", e)
    UIX._ptt2 = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
        AppKit.NSEventMaskKeyDown | AppKit.NSEventMaskKeyUp, keys)
    UIX._ptt = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(AppKit.NSEventMaskFlagsChanged, flags)


class Api:
    def stop(self):
        threading.Thread(target=lambda: (BRAIN.stop(), BRAIN.voice.stop()), daemon=True).start()

    def answer(self, ok):
        BRAIN.answer(ok, "panel button")


# ---------------------------------------------------------------- main

def start_final_whisper(model="medium"):
    """The accurate model for the final push-to-talk command (like Freefall's on-device final pass)."""
    path = WHISPER_DIR / f"ggml-{model}.bin"
    if not path.exists():
        return None
    p = subprocess.Popen(["whisper-server", "-m", str(path), "--host", "127.0.0.1", "--port", str(WHISPER_FINAL_PORT),
                          "-l", "auto", "-tr", "-t", "8"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait_ready():
        for _ in range(300):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{WHISPER_FINAL_PORT}/", timeout=0.5)
                FINAL_MODEL[0] = True
                log("accurate speech model ready:", model)
                return
            except Exception:
                time.sleep(0.2)
    threading.Thread(target=wait_ready, daemon=True).start()
    return p


def start_whisper(model):
    p = subprocess.Popen(["whisper-server", "-m", str(WHISPER_DIR / f"ggml-{model}.bin"), "--host", "127.0.0.1",
                          "--port", str(WHISPER_PORT), "-l", "auto", "-tr", "-t", "8"],
                         stdout=subprocess.DEVNULL, stderr=open(HERE / "whisper.log", "w"))
    for _ in range(150):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{WHISPER_PORT}/", timeout=0.5)
            return p
        except Exception:
            time.sleep(0.1)
    return p


def main():
    global BRAIN, PREV_APP
    ap = argparse.ArgumentParser(description="Always-listening Max. Say “Max, …”.")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--effort", default="low", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--display", default="auto")
    ap.add_argument("--voice", default="af_heart", help="Kokoro voice: af_heart, af_bella, am_michael, bf_emma, bm_george…")
    ap.add_argument("--speed", type=float, default=1.1)
    ap.add_argument("--stt", default="parakeet", choices=["parakeet", "whisper"], help="speech-to-text engine")
    ap.add_argument("--final-whisper", default="medium", help="accurate model for the final push-to-talk command")
    ap.add_argument("--ptt-only", action="store_true", help="only listen while ⌃Space or right ⌥ is held (no wake word)")
    ap.add_argument("--confirm", action="store_true", help="ask Allow/Stop before sending, deleting, buying")
    ap.add_argument("--music-mode", action="store_true", help="experimental: Apple echo-cancelled mic (unstable on some Macs)")
    ap.add_argument("--speak", action="store_true", help="read answers aloud (off by default; it just does the task)")
    ap.add_argument("--whisper", default="small", help="whisper model: small (fast) or medium (better)")
    ap.add_argument("--fresh-after", type=float, default=300, help="start a fresh conversation after N idle seconds")
    args = ap.parse_args()

    MUSIC_MODE[0] = args.music_mode
    PTT_ONLY[0] = args.ptt_only
    import AppKit
    PREV_APP = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    STOP.unlink(missing_ok=True)
    LOG.write_text("")
    tok = HERE / ".token"
    tok.write_text(TOKEN)
    tok.chmod(0o600)

    STT[0] = args.stt
    whisper_proc = start_whisper(args.whisper)  # fallback / non-English
    final_proc = None
    if args.stt == "parakeet":
        threading.Thread(target=load_parakeet, daemon=True).start()

    def warm_vision():
        try:
            import gestures
            import Quartz as Q
            ctx = Q.CGBitmapContextCreate(None, 64, 64, 8, 256, Q.CGColorSpaceCreateDeviceRGB(), Q.kCGImageAlphaPremultipliedLast)
            gestures.hand_points(Q.CGBitmapContextCreateImage(ctx))
            log("hand-pose model ready")
        except Exception as e:  # noqa: BLE001
            log("vision warmup", e)
    threading.Thread(target=warm_vision, daemon=True).start()
    if args.stt != "parakeet":
        final_proc = start_final_whisper(args.final_whisper)
    global VOICE
    voice = VOICE = Voice(args.voice, args.speed, args.speak)
    BRAIN = Brain(args, voice)
    try:
        server = Server(("127.0.0.1", UI_PORT), Handler)
    except OSError:
        print("Max is already running (look for the panel at the top of your screen).")
        whisper_proc.terminate()
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()

    ui = HERE / "ui"
    UIX.panel = webview.create_window("Max", str(ui / "panel.html"), js_api=Api(), width=168, height=48,
                                      frameless=True, easy_drag=True, on_top=True, transparent=True, focus=False,
                                      resizable=False, shadow=False, vibrancy=True)
    for i, (x, y, w, h) in enumerate(UIX.disp):
        UIX.glows.append(webview.create_window(f"Max glow {i + 1}", str(ui / "glow.html"), width=w, height=h,
                                               frameless=True, easy_drag=False, on_top=True, transparent=True,
                                               focus=False, resizable=False, shadow=False))

    def boot():
        for w in [UIX.panel, *UIX.glows]:
            w.events.loaded.wait(15)
        UIX.ready.set()
        UIX.setup_native()
        install_esc_monitor_main()
        UIX.set(state="idle", status="Max · listening", main="Ask Max", mainStyle="dim")
        Ears(on_text, voice).start()
        log("ready")

    def install_esc_monitor_main():
        from PyObjCTools import AppHelper
        AppHelper.callAfter(install_esc_monitor)

    try:
        webview.start(boot)
    finally:
        BRAIN.stop(quiet=True)
        BRAIN._kill()
        voice.stop()
        whisper_proc.terminate()
        if final_proc:
            final_proc.terminate()
        STOP.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
