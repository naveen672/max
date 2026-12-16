"""Instant commands for Max: a small English grammar matched before any model call (no model, no network).

Adapted for Max (macOS only) from Freefall's src/freefall/instant.py and src/freefall/open_links.py:
https://github.com/walidboulanouar/freefall

    MIT License — Copyright (c) 2026 Freefall contributors
    Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
    documentation files (the "Software"), to deal in the Software without restriction, including without limitation
    the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
    permit persons to whom the Software is furnished to do so, subject to the following conditions: The above copyright
    notice and this permission notice shall be included in all copies or substantial portions of the Software.
    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED. (Full text: vendor/ff-ref/LICENSE)

    open <app, folder or website>   scroll up|down [N] / a bit / a lot     page up|down, scroll down 2 pages, half a page
    next tab | previous tab         zoom in | zoom out                     find | go back | go forward | reload | new tab
    undo                            press <key chord>                      click | double click | right click (at pointer)
    type <text>                     again | a little more | another page   (repeat the last scroll within 15 s)

Anything else, including a phrase that only looks like one of these ("open the settings and turn on dark mode",
"type a reply to Anna"), returns None and goes to Claude as before.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120          # one scroll notch: 3 lines of 40 px
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60
MAX_TYPE_CHARS = 2000
PAGE_FRACTION = 0.85    # a page: 85% of the screen height, so a little context stays
MAX_PAGES = 10

_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(r"^(?:please\s+|hey\s+max[,\s]+|max[,\s]+|can you\s+|could you\s+)+", re.I)
_PLEASE_SUFFIX = re.compile(r"\splease[.!]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?"
    r"|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$", re.I)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$", re.I)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$", re.I)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I)
_SHORTCUT_PHRASES = {
    "find": r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
            r"|search\s+(?:on\s+)?(?:this|the)\s+page",
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page",
    "forward": r"go\s+forward",
    "reload": r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?",
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab",
    "undo": r"undo(?:\s+(?:that|it|this))?",
}
_SHORTCUT = re.compile("^(?:" + "|".join(f"(?P<{n}>{rx})" for n, rx in _SHORTCUT_PHRASES.items()) + ")$", re.I)
# cmd+r is Run in Xcode and Reply in Mail, cmd+t opens Fonts in Mail…: these only run instantly in a browser.
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab"})
_SHORTCUT_KEYS = {"find": "cmd+f", "back": "cmd+[", "forward": "cmd+]", "reload": "cmd+r", "new_tab": "cmd+t",
                  "undo": "cmd+z"}
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera"
    r"|arc|orion|zen|vivaldi|dia|comet|duckduckgo)(?:\s.*)?$")
_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$", re.I)
_KEY_WORDS = {"command": "cmd", "cmd": "cmd", "control": "ctrl", "ctrl": "ctrl", "option": "alt", "alt": "alt",
              "shift": "shift", "enter": "return", "return": "return", "escape": "escape", "esc": "escape",
              "tab": "tab", "space": "space", "delete": "backspace", "backspace": "backspace", "up": "up",
              "down": "down", "left": "left", "right": "right", "home": "home", "end": "end",
              "pageup": "page_up", "pagedown": "page_down"}
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.I | re.ASCII)
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def is_browser(app):
    return isinstance(app, str) and bool(_BROWSER_FAMILY.match(app.strip().lower()))


def instant_link(name):
    """example.com -> https://example.com; an explicit http(s)/mailto link as is; else None (an app/folder name)."""
    host = re.split(r"[/#?]", name, maxsplit=1)[0]
    domain, _, port = host.partition(":")
    local = domain.lower().endswith((".app", ".txt", ".md", ".pdf", ".docx", ".xlsx")) or \
        (domain.lower().startswith(("com.", "org.", "net.", "io.")) and domain.count(".") >= 2)
    if not local and _DOMAIN.fullmatch(domain) and (not port or port.isdecimal()):
        return "https://" + name
    if _SCHEME.match(name) and name.split(":", 1)[0].lower() in ("http", "https", "mailto"):
        return name
    return None


def parse_combo(chord):
    keys = []
    for w in chord.lower().replace("+", " ").split():
        k = _KEY_WORDS.get(w, w)
        if len(k) != 1 and k not in _KEY_WORDS.values() and not re.fullmatch(r"f\d{1,2}", k):
            return None
        keys.append(k)
    return "+".join(keys) if keys else None


@dataclass(frozen=True)
class Intent:
    kind: str            # open | scroll | press | click | type | repeat
    text: str = ""       # open: name or link; type: the text; press: the chord ("cmd+t")
    dy: int = 0          # scroll: pixels, down > 0
    pages: float = 0.0   # scroll: signed pages
    button: str = "left"
    count: int = 1
    scale: float = 1.0   # repeat: 1 = again, 0.5 = a little more


def _quoted(s):
    s = s.strip()
    if len(s) >= 2 and ((s[0] == s[-1] and s[0] in "\"'") or (s[0] == "“" and s[-1] == "”")):
        return s[1:-1]
    return None


def match(text, *, last_scroll=None, now=None, app=None):
    """The instant command `text` asks for, or None (send it to Claude).
    last_scroll = (time, dy) of the last scroll; app = the frontmost app's name."""
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    request = _POLITE.sub("", text.strip())
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")
    if m := re.fullmatch(r"open\s+(.+?)[.!]?", request, re.I):
        rest = m[1]
        quoted = _quoted(rest)
        if quoted is not None or not any(c.isspace() for c in rest):
            if link := instant_link(quoted or rest):
                return Intent("open", text=link)
    s = request.replace("’", "'").rstrip(" .!").strip()
    if not s:
        return None
    low = s.lower()
    vm = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if vm is None:
        return None
    verb, rest = vm.group(1).lower(), (vm.group(2) or "").strip()

    if not any(q in s for q in "\"'“”‘«»"):
        m = _SHORTCUT.match(low)
        if m and m.lastgroup:
            if m.lastgroup in BROWSER_ONLY and not is_browser(app):
                return None
            return Intent("press", text=_SHORTCUT_KEYS[m.lastgroup])

    if verb == "type" and rest:
        q = _quoted(rest)
        body = q if q is not None else rest
        if q is None and (_ARTICLE.match(body) or _TASKY.search(body)):
            return None  # "type a reply to Anna" is a task for Claude
        if not body or len(body) > MAX_TYPE_CHARS or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb == "open" and rest:
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s(app|application|folder)$", "", name, flags=re.I).strip()
        if (not name or len(name) > MAX_OPEN_CHARS or len(name.split()) > 4 or not _OPEN_NAME.match(name)
                or _ARTICLE.match(name) or _TASKY.search(name)
                or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}):
            return None
        return Intent("open", text=name)

    if m := _SCROLL.match(low):
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            w = m.group(3)
            notches = 8 if "lot" in w else DEFAULT_NOTCHES if w == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)
    if m := _PAGE_SCROLL.match(low):
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        n = _NUM.get(m.group(3)) or int(m.group(3))
        return Intent("scroll", pages=float(sign * n)) if 1 <= n <= MAX_PAGES else None
    if m := _PAGE_KEY.match(low):
        return Intent("scroll", pages=1.0 if m.group(1) == "down" else -1.0)
    if _ANOTHER_PAGE.match(low):
        if last_scroll and now is not None and 0 <= now - last_scroll[0] <= REPEAT_WINDOW_S and last_scroll[1]:
            return Intent("repeat", dy=last_scroll[1])
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None
        return Intent("scroll", pages=1.0)
    if m := _TAB.match(low):
        return Intent("press", text="ctrl+tab" if m.group(1) == "next" else "ctrl+shift+tab")
    if m := _ZOOM.match(low):
        return Intent("press", text="cmd+=" if m.group(1) == "in" else "cmd+-")
    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s(key|keys)$", "", chord, flags=re.I).strip()
        if len(chord.replace("+", " ").split()) > 5:
            return None
        combo = parse_combo(chord)
        return Intent("press", text=combo) if combo else None
    if m := _CLICK.match(low):
        if m.group(1) == "double":
            return Intent("click", count=2)
        return Intent("click", button="right" if m.group(1) == "right" else "left")
    if (m := _REPEAT.match(low)) and last_scroll and now is not None:
        if 0 <= now - last_scroll[0] <= REPEAT_WINDOW_S and last_scroll[1]:
            return Intent("repeat", dy=last_scroll[1], scale=0.5 if m.group(2) else 1.0)
    return None


def scaled(v, k):
    """v times k, at least one 40 px line, same direction."""
    return int(math.copysign(max(40, round(abs(v) * k)), v)) if v else 0
