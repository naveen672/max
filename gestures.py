"""Hand gestures from an app window (e.g. Photo Booth's live preview), with Apple's on-device Vision hand-pose model.

thumbs_up(window_owner="Photo Booth") -> True/False/None (None: window not found)
"""
import math

import Quartz as Q
import Vision


def window_image(owner):
    """CGImage of the largest on-screen window of app `owner`, or None."""
    best = None
    for w in Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionOnScreenOnly, Q.kCGNullWindowID) or []:
        if w.get("kCGWindowOwnerName") != owner or w.get("kCGWindowLayer") != 0:
            continue
        b = w.get("kCGWindowBounds", {})
        area = b.get("Width", 0) * b.get("Height", 0)
        if best is None or area > best[0]:
            best = (area, w["kCGWindowNumber"])
    if best is None:
        return None
    return Q.CGWindowListCreateImage(Q.CGRectNull, Q.kCGWindowListOptionIncludingWindow, best[1],
                                     Q.kCGWindowImageBoundsIgnoreFraming | Q.kCGWindowImageNominalResolution)


def hand_points(cgimage):
    """List of {joint_name: (x, y, confidence)} for each hand found (x, y normalised, y up)."""
    req = Vision.VNDetectHumanHandPoseRequest.alloc().init()
    req.setMaximumHandCount_(2)
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cgimage, None)
    ok, err = handler.performRequests_error_([req], None)
    if not ok:
        return []
    hands = []
    for obs in req.results() or []:
        pts, err = obs.recognizedPointsForGroupKey_error_(Vision.VNHumanHandPoseObservationJointsGroupNameAll, None)
        if not pts:
            continue
        hands.append({str(k): (p.location().x, p.location().y, p.confidence()) for k, p in pts.items()})
    return hands


def _d(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def is_thumbs_up(h):
    """Thumb extended and pointing up, the other four fingers folded into a fist."""
    need = ["VNHLKTTIP", "VNHLKTIP", "VNHLKTMP", "VNHLKWRI", "VNHLKIMCP", "VNHLKITIP", "VNHLKMMCP", "VNHLKMTIP",
            "VNHLKRMCP", "VNHLKRTIP", "VNHLKPMCP", "VNHLKPTIP"]
    if any(k not in h or h[k][2] < 0.3 for k in need):
        return False
    tt, ti, tm, wr = h["VNHLKTTIP"], h["VNHLKTIP"], h["VNHLKTMP"], h["VNHLKWRI"]
    size = _d(wr, h["VNHLKMMCP"]) or 1e-6  # palm length as the hand's scale
    # thumb points up: tip above its joints, and clearly above every other fingertip
    if not (tt[1] > ti[1] > tm[1]):
        return False
    tips = [h[k] for k in ("VNHLKITIP", "VNHLKMTIP", "VNHLKRTIP", "VNHLKPTIP")]
    if any(tt[1] - t[1] < 0.35 * size for t in tips):
        return False
    # thumb is extended
    if _d(tt, tm) < 0.45 * size:
        return False
    # the four fingers are folded: each tip stays close to its knuckle (not stretched out)
    folded = 0
    for tip, mcp in (("VNHLKITIP", "VNHLKIMCP"), ("VNHLKMTIP", "VNHLKMMCP"), ("VNHLKRTIP", "VNHLKRMCP"),
                     ("VNHLKPTIP", "VNHLKPMCP")):
        if _d(h[tip], h[mcp]) < 0.75 * size:
            folded += 1
    return folded >= 3


def thumbs_up(owner="Photo Booth"):
    img = window_image(owner)
    if img is None:
        return None
    return any(is_thumbs_up(h) for h in hand_points(img))
