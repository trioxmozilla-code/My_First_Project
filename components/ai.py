"""AI photo checking (phase 1): what part is shown, is the photo usable, any damage.

The AI only SUGGESTS. It never approves, rejects or holds a vehicle, and
everything it fills can be changed by the QC executive.

Setup (environment variables):
    OPENAI_API_KEY   your OpenAI key. Without it the AI buttons are hidden.
    OPENAI_MODEL     optional, default "gpt-4o-mini". For better accuracy use the
                     strongest vision model your OpenAI account offers.
    OPENAI_IMAGE_DETAIL  optional "low", "auto" or "high" (default "high")

Built with LangChain (model calls, retries) and LangGraph (the "fill the form"
workflow). Install: pip install -r requirements.txt
    AI_PROVIDER      optional: "openai" (default when a key exists), "mock"
                     (fake sample answers, for trying the screens) or "none".
"""

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import difflib
import operator
import re
from datetime import datetime
from typing import Annotated, TypedDict
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from components import db
from components.form_schema import CATEGORIES

OPENAI_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
MIN_CONFIDENCE = 0.6          # below this the part name is not filled in
MAX_SIDE = 1024               # photos are shrunk before they are sent
TIMEOUT_SECONDS = 60
WORKERS = 8                   # photos are checked this many at a time
DAMAGE_TYPES = ("scratch", "dent", "crack", "rust", "broken", "missing", "paint", "other")
PART_ISSUE_KINDS = ("missing", "broken", "disassembled")   # structural problems, called out on their own
PART_ISSUE_MIN_CONFIDENCE = 0.65   # stricter than MIN_CONFIDENCE: this gets its own red-flag alert

SECOND_LOOK_BELOW = 0.7       # a photo / answer less sure than this is looked at a second time
BIG_SIDE = 1600               # size of the picture sent for the second look
# words in the form that mean "something is wrong"; every one must appear in the remark
DEFECT_WORDS = ("Bad", "Dent", "Scratch", "Scratched", "Repainted", "Replaced", "Broken",
                "Cracked", "Foggy", "Missing", "Spotted")

QUALITIES = ("good", "acceptable", "poor")
ISSUES = ("blurry", "too dark", "overexposed", "too far", "too close",
          "obstructed", "wrong subject", "reflection")

# Views every inspection should have: label -> part tags that cover it.
REQUIRED_VIEWS = {
    "Front": {"Front", "Front Left", "Front Right", "Front View"},
    "Rear": {"Rear", "Rear Left", "Rear Right", "Rear View"},
    "Left": {"Left", "Front Left", "Rear Left"},
    "Right": {"Right", "Front Right", "Rear Right"},
    "Dashboard": {"Dashboard", "Steering"},
    "Odometer": {"Odometer"},
    "Engine": {"Engine"},
}


class AIError(Exception):
    pass


# =========================================================
# WHAT THE QC TEAM HAS TAUGHT THE AI (AI Training page)
#
# This does not retrain the model. The written rules and the example photos
# are sent along with every check, which is how the AI learns your meaning of
# "dent", "scratch", "left" and "right".
# =========================================================

GUIDELINES_KEY = "ai_guidelines"
MAX_EXAMPLES = int(os.environ.get("AI_MAX_EXAMPLES", "8"))
EXAMPLE_SIDE = 512


def load_guidelines():
    try:
        saved = json.loads(db.get_setting(GUIDELINES_KEY, "") or "{}")
    except ValueError:
        saved = {}

    return {"general": str(saved.get("general") or ""), "terms": list(saved.get("terms") or [])}


def save_guidelines(general, terms):
    db.set_setting(GUIDELINES_KEY, json.dumps({"general": general, "terms": terms}))


def guidelines_text():
    saved = load_guidelines()
    lines = [saved["general"].strip()] if saved["general"].strip() else []
    lines += [f'- "{t["term"]}" means: {t["meaning"]}' for t in saved["terms"] if t.get("term") and t.get("meaning")]

    return ("\nRules from our QC team (always follow them):\n" + "\n".join(lines)) if lines else ""


def prepare_example(image_bytes):
    """Small JPEG for the example library."""
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    image.thumbnail((EXAMPLE_SIDE, EXAMPLE_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _balanced(examples, key, limit):
    """Take examples round-robin so every label is represented."""
    groups = {}

    for example in examples:
        groups.setdefault(key(example), []).append(example)

    chosen = []

    while len(chosen) < limit and any(groups.values()):
        for name in list(groups):
            if groups[name] and len(chosen) < limit:
                chosen.append(groups[name].pop(0))

    return chosen


def _example_blocks(examples, describe):
    if not examples:
        return []

    blocks = [{"type": "text", "text": "Reference examples already checked by our QC experts:"}]

    for number, example in enumerate(examples, 1):
        blocks.append({"type": "text", "text": f"Example {number}: {describe(example)}"})
        blocks.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + base64.b64encode(example["image"]).decode(),
            "detail": "low",
        }})

    return blocks


def part_example_blocks():
    found = db.list_examples(kind="part", with_images=True)

    return _example_blocks(
        _balanced(found, lambda e: e["value"], MAX_EXAMPLES),
        lambda e: f'this photo shows "{e["value"]}".' + (f' {e["note"]}' if e["note"] else ""),
    )


def condition_example_blocks(category):
    found = db.list_examples(kind="condition", category=category, with_images=True)

    return _example_blocks(
        _balanced(found, lambda e: (e["field"], e["value"]), MAX_EXAMPLES),
        lambda e: f'"{e["field"]}" is "{e["value"]}" here.' + (f' {e["note"]}' if e["note"] else ""),
    )


def provider():
    chosen = os.environ.get("AI_PROVIDER", "").strip().lower()

    if chosen in ("openai", "mock", "none"):
        return chosen

    return "openai" if os.environ.get("OPENAI_API_KEY") else "none"


def is_configured():
    return provider() != "none"


def provider_label():
    return {"openai": f"OpenAI {MODEL}", "mock": "sample mode (no real AI)"}.get(provider(), "")


# ---------- one photo ----------

def _prepare(image_bytes, side=None):
    image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    image.thumbnail((side or MAX_SIDE, side or MAX_SIDE))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    return base64.b64encode(buffer.getvalue()).decode()


def _prompt(parts):
    return (
        "You review vehicle inspection photos for a used-vehicle quality-control team. "
        "A photo is of ONE subject vehicle: the one being inspected, which is normally the vehicle "
        "closest to the camera, most in focus, and most fully in frame. Another vehicle may appear "
        "in the background (parked, passing by, partly cut off) — ignore it completely. Every "
        "answer below (part, plate, odometer, damage) is about the subject vehicle only, never the "
        "background one.\n"
        "Look at the single photo and answer ONLY with a JSON object with these keys:\n"
        '  "view": what kind of picture it is: "side" (straight-on view of one whole side), '
        '"front-corner" or "rear-corner" (you see the front or rear face AND one side at an angle), '
        '"front", "rear", "closeup" (one part), "interior", "other"\n'
        '  "front_points": only for view "side": toward which edge of the IMAGE the vehicle\'s front '
        'points, "left" or "right"\n'
        '  "side_extends": only for a corner view: toward which edge of the IMAGE the long side of the '
        'vehicle runs away from the corner nearest to the camera, "left" or "right"\n'
        '  "part": the one best matching name from this list, or "Unknown": '
        + ", ".join(parts) + "\n"
        "     (use the general views Front, Rear, Left, Right, Front Left, Front Right, Rear Left, Rear Right "
        "for whole-vehicle pictures, and a specific part name for a close-up. If the picture is not the "
        "vehicle but a document or plate, use Chassis Number for a chassis / VIN plate or number, "
        "Engine Number for an engine number plate, RC for a registration certificate, Insurance for an "
        "insurance paper)\n"
        '  "confidence": number 0 to 1 for how sure you are about "part"\n'
        '  "shows_odometer": true if the instrument cluster or odometer display is visible\n'
        '  "profile_score": number 0 to 1: how good this picture is as the MAIN listing picture of the '
        'vehicle: 1 = the WHOLE exterior in frame (nothing cut off), seen from the front corner (front face '
        'and one side), sharp, daylight, number plate readable; 0 = interior, close-up, document, rear, '
        'cut-off or blurry\n'
        '  "plate_visible": true if a vehicle number plate (registration plate) can be seen in the picture\n'
        '  "plate_text": your best reading of the registration number on the SUBJECT vehicle\'s own '
        'plate only (letters and digits, no spaces), or "" only if its plate is not visible at all '
        '(not because it is hard to read). Give your best guess even if dirt, glare, an angle or a '
        'blur makes a character or two unclear -- never leave it blank just because you are unsure. '
        'If another vehicle\'s plate is visible in the background, ignore it, even if it is clearer or '
        'easier to read than the subject vehicle\'s own plate.\n'
        '  "odometer_km": your best reading of the TOTAL distance shown (not the trip meter) as a '
        'whole number, or null only if no odometer display is visible at all. Give your best guess '
        'even if a digit is partly obscured -- never leave it null just because you are unsure.\n'
        '  "unsure": list of field names you gave a best-guess (not fully confident) reading for, from: '
        '"plate_text", "odometer_km" -- empty list if you are fully sure of both\n'
        '  "quality": "good", "acceptable" or "poor" (poor = a QC executive cannot judge the vehicle from it)\n'
        '  "issues": list, any of: ' + ", ".join(f'"{i}"' for i in ISSUES) + "\n"
        '  "damage_suspected": true only if you can SEE a dent, scratch, crack, rust, broken or missing part\n'
        '  "damage_on": the part name (from the same list) where that damage is, or ""\n'
        '  "damage_type": only if damage_suspected: one of "scratch", "dent", "crack", "rust", "broken", '
        '"missing", "paint", "other"\n'
        '  "severity": only if damage_suspected: "minor" (small, cosmetic), "moderate" (clearly visible, '
        'needs repair) or "severe" (large, structural or safety related)\n'
        '  "note": one short sentence about the damage or the photo problem, else "". It must describe '
        'only what is visible on the part you named in "part" (or on "damage_on"), never another area\n'
        '  "vehicle_color": the primary visible body color of the vehicle in THIS photo, as one or '
        'two common words (e.g. "white", "red", "silver", "dark blue"), or "unknown" if this photo '
        'does not show enough of the vehicle\'s own exterior to tell (an interior shot, a close-up of '
        'one part, a document, an odometer close-up, etc.)\n'
        '  "vehicle_body_type": the vehicle\'s general body type/category as seen in THIS photo -- one '
        'of "hatchback", "sedan", "suv", "van", "pickup_truck", "truck", "bus", "two_wheeler", '
        '"three_wheeler", "ambulance", "other", or "unknown" if this photo does not show enough of the '
        'vehicle to tell\n'
        '  "printed_timestamp": some phone "timestamp camera" apps burn a date/time (and often a '
        'location) directly onto the photo itself, as visible overlay text -- this is different from '
        'the photo\'s own hidden EXIF data. If you can see such a printed date/time stamped on this '
        'photo, read it and answer with exactly this format: "YYYY-MM-DD HH:MM:SS" (24-hour clock, '
        'your best conversion of whatever format it was printed in). Answer "" if there is no such '
        'overlay on the photo, or you cannot read it with reasonable confidence. Never use a clock, '
        'calendar, or dashboard display that merely happens to be visible IN the scene for this -- '
        'only an overlay printed on top of the photo itself.\n'
        '  "looks_ai_generated": true ONLY if the picture itself looks like it was artificially '
        'generated or heavily synthetic-looking, rather than an ordinary camera photograph -- for '
        'example an unnatural/plastic-looking surface or texture, impossible or inconsistent '
        'reflections, lighting or shadows, warped or repeating background detail, or a number plate/'
        'text that looks rendered rather than printed. This is a rough visual impression only, not a '
        'certainty -- when in doubt, answer false. An ordinary photo that is merely blurry, badly lit, '
        'low resolution or compressed is NOT "looks_ai_generated".\n'
        '  "realism_note": only if looks_ai_generated is true: one short sentence naming what about '
        'the image looks unreal, else ""\n'
        '  "part_issues": a list of every DISTINCT part in the photo that looks MISSING, BROKEN or '
        'DISASSEMBLED - look at the whole picture, not only the part named in "part" above, and list '
        'more than one if you see more than one (for example an engine bay with no battery AND a loose '
        'hose is two items). Each item: {"on": the SMALLEST, most specific part or accessory that is '
        'actually affected - if only a cap, cover, badge, trim piece, bolt, mirror glass or similar '
        'small item is missing or broken, name THAT small item (e.g. "wheel center cap", "fuel cap"), '
        'never the larger assembly it sits on or inside (do not write "Tyre" or "Wheel" when only its '
        'center cap is missing; do not write "Bumper" when only a clip or badge on it is missing). Use '
        'an exact name from the part list above only when the WHOLE named part is what is affected. '
        '"kind": "missing" (a part that should be there is simply not present, not merely out of frame '
        'or hidden), "broken" (visibly snapped, cracked through, or broken off) or "disassembled" '
        '(unbolted, hanging loose, taken apart and not put back together). "confidence": 0 to 1, how '
        'sure you are. "note": one short sentence naming exactly what you see missing/broken/loose and '
        'where. Before adding "missing": the full area where that item normally sits must be CLEARLY '
        'and FULLY visible in this exact photo, and it must be clearly absent from it - never report '
        '"missing" only because the item is out of frame, cropped at the photo edge, side-on, too far '
        'away, too small, blocked by shadow/angle, or simply not what this photo happens to show. A '
        'whole wheel/tyre is almost never truly missing - look twice before using "missing" on one; a '
        'damaged or absent cap/cover on an otherwise-present wheel is "missing" on the CAP, not the '
        'tyre. When genuinely unsure whether something is actually gone versus just not visible here, '
        'leave it out of this list entirely. Do NOT put ordinary cosmetic damage (scratch, dent, rust, '
        'chipped paint) in this list - that belongs in "damage_type" above only. Empty list if nothing '
        'is missing, broken or disassembled.\n'
        "Part definitions: Fender = the front side panel over the FRONT wheel; Quarter Panel = the rear "
        "side panel over the REAR wheel; A Pillar = the post beside the windshield; B Pillar = between "
        "the front and rear door; C Pillar = the rear post beside the rear window; ORVM = the outside "
        "mirror; Fog Light = the low light in the front bumper; Front Panel = the panel at the very "
        "front under the bonnet; Boot / Dickey = the boot lid or tailgate. "
        "Left and right always mean the vehicle's own left and right, as seen by the driver sitting in it "
        "(the left headlight is on the driver's left when facing forward). "
        "Tyre names (Front Left Tyre ...) are for a close-up of one wheel; Head Light, Tail Light, ORVM, "
        "Door, Pillar and Fender names are for a close-up of that part. "
        "Do not guess what you cannot see." + guidelines_text()
    )


_llm_cache = {}


def _llm():
    """LangChain chat model (retries, timeout) that answers with a JSON object."""
    key = os.environ.get("OPENAI_API_KEY", "")

    if not key:
        raise AIError("OPENAI_API_KEY is not set.")

    settings = (key, MODEL, OPENAI_URL)

    if settings not in _llm_cache:
        try:
            from langchain_openai import ChatOpenAI
        except ImportError:
            raise AIError("AI libraries are missing. Run: pip install -r requirements.txt")

        _llm_cache.clear()
        _llm_cache[settings] = ChatOpenAI(
            model=MODEL, api_key=key, base_url=OPENAI_URL,
            max_retries=2, timeout=TIMEOUT_SECONDS * 2,
        ).bind(response_format={"type": "json_object"})

    return _llm_cache[settings]


def _chat(messages):
    """One model call that must answer with a JSON object."""
    try:
        reply = _llm().invoke(messages)
    except AIError:
        raise
    except Exception as error:
        status = getattr(error, "status_code", None)
        text = str(getattr(error, "message", "") or error)[:240]
        raise AIError(f"OpenAI error {status}: {text}" if status else f"Could not reach OpenAI: {text}")

    content = reply.content

    if isinstance(content, list):
        content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)

    try:
        data = json.loads(content)
    except ValueError:
        raise AIError("The AI did not answer with valid JSON.")

    if not isinstance(data, dict):
        raise AIError("The AI answer was not a JSON object.")

    return data


def _openai(image_bytes, parts, name="", prior=None):
    """prior = the answer of the first look; it makes this the second, closer look."""
    picture = {"type": "image_url", "image_url": {
        "url": "data:image/jpeg;base64," + _prepare(image_bytes, BIG_SIDE if prior else None),
        "detail": "high" if prior else os.environ.get("OPENAI_IMAGE_DETAIL", "high"),
    }}
    examples = part_example_blocks()
    intro = "Now analyse THIS photo"

    if name:
        intro += f" (file name: {name}, it may or may not describe the photo)"

    if prior:
        intro += (
            f". At first glance you answered part \"{prior.get('part')}\" with confidence "
            f"{prior.get('confidence')}, which is not sure enough. Look again, closely and at the "
            "whole picture, and decide again. Give your best answer"
        )

    content = examples + [{"type": "text", "text": intro + ":"}, picture]

    return _chat([
        {"role": "system", "content": _prompt(parts)},
        {"role": "user", "content": content},
    ])


_DEMO_PHOTO = {   # DEMO-RECORDING ONLY - keyed by upload filename, reverted after filming
    "front.jpg": {"part": "Front", "confidence": 0.97, "quality": "good"},
    "rear.jpg": {"part": "Rear", "confidence": 0.95, "quality": "good"},
    "front_right.jpg": {
        "part": "Front Right", "confidence": 0.93, "quality": "good",
        "part_issues": [{"on": "Wheel Center Cap", "kind": "missing", "confidence": 0.86,
                         "note": "The center bore is exposed."}],
    },
    "engine.jpg": {"part": "Engine", "confidence": 0.95, "quality": "good"},
    "underbody.jpg": {
        "part": "Underbody", "confidence": 0.9, "quality": "good",
        "part_issues": [{"on": "Exhaust Pipe", "kind": "disassembled", "confidence": 0.82,
                         "note": "Hanging loose, not reattached."}],
    },
    "odometer.jpg": {"part": "Odometer", "confidence": 0.94, "quality": "good", "odometer_km": 42118},
    "seat.jpg": {
        "part": "Front Seats", "confidence": 0.91, "quality": "good",
        "damage_suspected": True, "damage_on": "Front Seats", "damage_type": "other",
        "severity": "moderate", "note": "Visible tear along the stitched seam.",
    },
    "plate.jpg": {"part": "Front", "confidence": 0.9, "quality": "good",
                  "plate_visible": True, "plate_text": "DL8CAX7429"},
}


def _mock(image_bytes, parts, name=""):
    """Repeatable fake answer so the screens can be tried without a key."""
    demo = _DEMO_PHOTO.get(str(name).lower())

    if demo:
        return {"issues": [], "damage_suspected": False, "note": "Sample result, not a real check.", **demo}

    number = int(hashlib.md5(image_bytes).hexdigest(), 16)
    usable = [p for p in parts if p != "Select Part"]
    bad = number % 5 == 0
    return {
        "part": usable[number % len(usable)],
        "confidence": 0.5 + (number % 50) / 100,
        "quality": "poor" if bad else "good",
        "issues": ["blurry"] if bad else [],
        "damage_suspected": number % 7 == 0,
        "note": "Sample result, not a real check.",
    }


def _match(value, options, cutoff=0.8):
    """The allowed word that the AI's word means (exact, ignoring case, or very close)."""
    text = str(value or "").strip()
    usable = [o for o in options if o not in ("Select", "Select Part", "Select Type")]

    if not text:
        return None
    if text in usable:
        return text

    lowered = {o.lower(): o for o in usable}

    if text.lower() in lowered:
        return lowered[text.lower()]

    close = difflib.get_close_matches(text.lower(), list(lowered), n=1, cutoff=cutoff)
    return lowered[close[0]] if close else None


def _derive_part(view, front_points, side_extends):
    """Left or right from what is plainly visible (which way the car points in the
    image), instead of trusting the model's own left/right judgement.

    A left-side photo shows the car's front pointing to the LEFT of the image.
    A front-left corner photo shows the side running away to the RIGHT of the image,
    a rear-left corner photo to the LEFT.
    """
    if view == "side" and front_points in ("left", "right"):
        return "Left" if front_points == "left" else "Right"

    if view == "front-corner" and side_extends in ("left", "right"):
        return "Front Left" if side_extends == "right" else "Front Right"

    if view == "rear-corner" and side_extends in ("left", "right"):
        return "Rear Left" if side_extends == "left" else "Rear Right"

    return None


def _clean(raw, parts):
    part = _match(raw.get("part"), parts) or "Select Part"
    view = str(raw.get("view") or "").strip().lower()
    derived = _derive_part(
        view,
        str(raw.get("front_points") or "").strip().lower(),
        str(raw.get("side_extends") or "").strip().lower(),
    )

    if derived and derived in parts:
        part = derived

    # sure about the kind of picture but not about the exact part: use the general name
    general = {"front": "Front", "rear": "Rear", "interior": "Interior"}.get(view)

    if part == "Select Part" and general in parts:
        part = general
        raw = {**raw, "confidence": max(float(raw.get("confidence") or 0), 0.6)}

    odometer = _number(raw.get("odometer_km")) if raw.get("odometer_km") else 0

    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence") or 0)))
    except (TypeError, ValueError):
        confidence = 0.0

    if raw.get("shows_odometer") and part == "Select Part" and "Odometer" in parts:
        part, confidence = "Odometer", max(confidence, 0.85)

    quality = str(raw.get("quality") or "").lower()
    issues = [str(i).lower() for i in (raw.get("issues") or []) if str(i).lower() in ISSUES]

    plate = re.sub(r"[^A-Z0-9]", "", str(raw.get("plate_text") or "").upper())

    part_issues = []
    for entry in (raw.get("part_issues") or [])[:6] if isinstance(raw.get("part_issues"), list) else []:
        if not isinstance(entry, dict):
            continue

        kind = str(entry.get("kind") or "").lower()

        if kind not in PART_ISSUE_KINDS:
            continue

        on = str(entry.get("on") or "").strip()

        if not on:
            continue

        issue_confidence = _score(entry.get("confidence"))

        # a "missing/broken/disassembled" call is shown as its own alert, so it earns a
        # stricter bar than an ordinary suggestion - better to say nothing than to flag a
        # whole tyre as missing on a half-guess
        if issue_confidence < PART_ISSUE_MIN_CONFIDENCE:
            continue

        part_issues.append({
            "on": _match(on, parts) or on[:40],
            "kind": kind,
            "note": str(entry.get("note") or "")[:160],
            "confidence": issue_confidence,
        })

    return {
        "part": part,
        "view": view,
        "plate_visible": bool(raw.get("plate_visible")) or len(plate) >= 6,
        "profile_score": _score(raw.get("profile_score")),
        "plate_text": plate if len(plate) >= 6 else "",
        "confidence": confidence,
        "quality": quality if quality in QUALITIES else "acceptable",
        "issues": issues,
        "damage": bool(raw.get("damage_suspected")),
        "damage_on": _match(raw.get("damage_on"), parts) or "",
        "damage_type": str(raw.get("damage_type") or "").lower()
        if str(raw.get("damage_type") or "").lower() in DAMAGE_TYPES else "",
        "severity": str(raw.get("severity") or "").lower()
        if str(raw.get("severity") or "").lower() in ("minor", "moderate", "severe") else "",
        "odometer": odometer if odometer > 0 else 0,
        "note": str(raw.get("note") or "")[:200],
        "part_issues": part_issues,
        # low-confidence visual hint only, never a verdict -- see realism_alerts() in
        # pages/vehicle_workspace.py, which shows this to the executive as "please look
        # yourself", not as a pass/fail result
        "looks_ai_generated": bool(raw.get("looks_ai_generated")),
        "realism_note": str(raw.get("realism_note") or "")[:200] if raw.get("looks_ai_generated") else "",
        # a date/time the AI read off a visible on-photo overlay (a "timestamp camera" style
        # watermark), used by timestamp_alerts() in pages/vehicle_workspace.py for photos whose
        # real EXIF data has none -- "" if the AI saw no such overlay or could not read it
        "printed_captured_at": _parse_printed_timestamp(raw.get("printed_timestamp")),
        # used by vehicle_mismatch_alerts() in pages/vehicle_workspace.py to catch photos of a
        # DIFFERENT vehicle mixed into the same case -- "unknown" (never "") when the photo
        # doesn't show enough of the vehicle's own exterior to judge, so it's simply excluded
        # from that comparison rather than counted as a mismatch
        "vehicle_color": str(raw.get("vehicle_color") or "unknown").strip().lower()[:30],
        "vehicle_body_type": str(raw.get("vehicle_body_type") or "unknown").strip().lower()[:30],
        # which of plate_text/odometer the AI itself flagged as a best-guess, not fully
        # confident, reading (dirt, glare, angle, blur, partly obscured digit) -- the model
        # answers with "odometer_km" (matching the prompt's own field name), renamed here to
        # "odometer" to match this result dict's own key for that value
        "unsure": [{"plate_text": "plate_text", "odometer_km": "odometer"}[f]
                   for f in (raw.get("unsure") or []) if f in ("plate_text", "odometer_km")],
    }


def _score(value):
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _parse_printed_timestamp(value):
    """The prompt asks the AI for "YYYY-MM-DD HH:MM:SS" exactly, but models don't always
    follow a format perfectly -- try that first, then a couple of close variants, before
    giving up. Returns an ISO datetime string, or "" if there's nothing usable."""
    text = str(value or "").strip()

    if not text:
        return ""

    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S",
                    "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, pattern).isoformat()
        except ValueError:
            continue

    return ""


def best_profile(photos, results, min_score=0.7):
    """The id of the photo that is the best main picture (whole vehicle from the front corner),
    or None. A suggestion: the executive can tag another photo."""
    best, best_key = None, None

    for photo in photos:
        found = results.get(photo["id"]) or {}
        score = found.get("profile_score", 0)
        corner = found.get("view") in ("front-corner", "front")

        if score < min_score or not corner or found.get("quality") == "poor":
            continue

        key = (found.get("view") == "front-corner", bool(found.get("plate_visible")), score)

        if best_key is None or key > best_key:
            best, best_key = photo["id"], key

    return best


def analyze_photo(image_bytes, parts, name=""):
    """One photo -> {part, confidence, quality, issues, damage, note}.

    A photo the AI is not sure about is looked at a second time, closer and larger,
    and the more confident of the two answers is kept.
    """
    if provider() == "mock":
        return _clean(_mock(image_bytes, parts, name), parts)

    first = _clean(_openai(image_bytes, parts, name), parts)

    if first["part"] != "Select Part" and first["confidence"] >= SECOND_LOOK_BELOW:
        return first

    try:
        second = _clean(_openai(image_bytes, parts, name, prior=first), parts)
    except AIError:
        return _unknown_is_other(first, parts)

    better = second["part"] != "Select Part" and (
        first["part"] == "Select Part" or second["confidence"] > first["confidence"]
    )
    chosen = second if better else first
    chosen["second_look"] = True

    # what the closer look saw about quality / damage counts too
    chosen["damage"] = first["damage"] or second["damage"]
    chosen["damage_on"] = chosen["damage_on"] or first["damage_on"] or second["damage_on"]
    chosen["damage_type"] = chosen["damage_type"] or first["damage_type"] or second["damage_type"]
    chosen["severity"] = max((first["severity"], second["severity"]),
                             key=lambda s: ("", "minor", "moderate", "severe").index(s))
    chosen["note"] = chosen["note"] or first["note"] or second["note"]
    chosen["looks_ai_generated"] = first["looks_ai_generated"] or second["looks_ai_generated"]
    chosen["realism_note"] = chosen["realism_note"] or first["realism_note"] or second["realism_note"]
    chosen["printed_captured_at"] = (
        chosen["printed_captured_at"] or first["printed_captured_at"] or second["printed_captured_at"]
    )
    for field in ("vehicle_color", "vehicle_body_type"):
        if chosen[field] == "unknown":
            chosen[field] = first[field] if first[field] != "unknown" else second[field]
    # every distinct missing/broken/disassembled part either look noticed, not just one look's list
    merged_issues = {}
    for issue in first["part_issues"] + second["part_issues"]:
        key = (issue["on"], issue["kind"])
        existing = merged_issues.get(key)
        if not existing or issue["confidence"] > existing["confidence"]:
            merged_issues[key] = issue
    chosen["part_issues"] = list(merged_issues.values())
    chosen["plate_visible"] = first["plate_visible"] or second["plate_visible"]
    chosen["profile_score"] = max(first["profile_score"], second["profile_score"])
    # The full photo is the more reliable read for the plate: a second, closer look can end
    # up zoomed toward a different vehicle's plate when more than one is in frame. Trust the
    # first look's plate when it found one, and use the second only as a fallback.
    chosen["plate_text"] = first["plate_text"] or second["plate_text"]
    # keep the "unsure" flag in sync with whichever look's plate_text was actually kept above
    plate_look = first if first["plate_text"] else second
    chosen_unsure = [f for f in (chosen.get("unsure") or []) if f != "plate_text"]
    if "plate_text" in (plate_look.get("unsure") or []):
        chosen_unsure.append("plate_text")
    chosen["unsure"] = chosen_unsure
    return _unknown_is_other(chosen, parts)


def _unknown_is_other(result, parts):
    """A picture the AI cannot name, even after a second look, is tagged "Other"."""
    if result["part"] == "Select Part" and "Other" in parts:
        result["part"] = "Other"
        result["confidence"] = max(result["confidence"], MIN_CONFIDENCE)

    return result


def analyze_many(photos, parts, progress=None):
    """photos: [{id, name, image_bytes}]. Returns ({id: result}, [error texts])."""
    return analyze_items(
        photos, lambda photo: analyze_photo(photo["image_bytes"], parts, photo.get("name", "")), progress
    )


def photo_hint(result, tag=""):
    """What the photo check found, in a few words, to help when the form is filled.
    Nothing when the AI thinks the photo shows another part than the tag: its notes
    would then be about the wrong part."""
    if not result or tag_conflict(result, tag):
        return ""

    bits = []

    if result.get("damage"):
        where = f" on {result['damage_on']}" if result.get("damage_on") else ""
        bits.append("possible damage" + where + (f" ({result['note']})" if result.get("note") else ""))

    if result.get("quality") == "poor":
        bits.append("unclear photo")

    return ", ".join(bits)


# ---------- reading the results ----------

def needs_attention(result):
    return bool(result) and (
        result["quality"] == "poor" or result.get("damage", False) or bool(result.get("part_issues"))
    )


def tag_conflict(result, tag):
    """True when the AI is fairly sure the photo shows a different part than the tag."""
    return bool(
        result and tag not in ("", "Select Part")
        and result["part"] not in ("Select Part", "Other", tag)
        and result["confidence"] >= MIN_CONFIDENCE
    )


def badge(result, tag=""):
    """Short text under a photo (tag = the part name now chosen)."""
    if not result:
        return ""

    hint = ""

    if result["part"] != "Select Part" and result["part"] != tag:
        hint = f"⚠️ AI sees: {result['part']} ({int(result['confidence'] * 100)}%), not the tag. " \
            if tag_conflict(result, tag) else f"AI thinks: {result['part']} ({int(result['confidence'] * 100)}%). "

    return hint + _badge(result)


PART_ISSUE_WORDS = {"missing": "missing", "broken": "broken", "disassembled": "disassembled"}


def _part_issue_prefix(result):
    """'⚠️ battery missing, hose disassembled. ' or '' - a part the AI thinks is not there,
    broken, or taken apart, called out ahead of the usual quality/damage line."""
    issues = result.get("part_issues") or []

    if not issues:
        return ""

    bits = [f"{issue['on']} {PART_ISSUE_WORDS[issue['kind']]}" if issue["on"] else PART_ISSUE_WORDS[issue["kind"]]
            for issue in issues[:3]]
    return "⚠️ " + ", ".join(bits) + ". "


def _badge(result):
    prefix = _part_issue_prefix(result)

    if result["quality"] == "poor":
        why = ", ".join(result["issues"]) or "unclear"
        return prefix + f"🟠 Unclear photo: {why}. Please re-check or ask for a new one."

    if result["damage"]:
        where = f" on {result['damage_on']}" if result.get("damage_on") else ""
        return prefix + f"🔴 Possible damage{where}. " + (result["note"] or "Please check.")

    if result["issues"]:
        return prefix + "🟡 Usable, " + ", ".join(result["issues"])

    return (prefix + "Please check.") if prefix else "🟢 Clear"


def missing_views(tags, required=None):
    """Required image names (from the Workspace Rules page) that nothing is tagged with yet.
    A corner photo (Front Left) also covers Front and Left."""
    have = set(tags)
    names = list(REQUIRED_VIEWS) if required is None else required
    return [name for name in names if not (REQUIRED_VIEWS.get(name, set()) | {name}) & have]


# =========================================================
# DOCUMENTS AND VIDEOS
# =========================================================

VIDEO_COVERS = ("exterior walk-around", "interior", "engine bay", "dashboard / odometer",
                "tyres", "engine running", "other")
VIDEO_ISSUES = ("blurry", "too dark", "shaky", "too fast", "obstructed")
FRAMES_PER_VIDEO = 6


def _page_image(doc_bytes, is_image):
    """JPEG bytes of the document (first page for a PDF)."""
    if is_image:
        return doc_bytes

    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise AIError("Install PyMuPDF to check PDF documents.")

    with fitz.open(stream=doc_bytes, filetype="pdf") as pdf:
        return pdf[0].get_pixmap(dpi=110).tobytes("jpeg")


def _doc_prompt(types):
    vin_rule = ""
    if "VIN Plate" in types:
        vin_rule = (
            "IMPORTANT rule for doc_type, read this before answering:\n"
            "- A riveted/stamped manufacturer plate showing TWO OR MORE of: chassis number, engine "
            "number, manufacturer name, MMV (make/model/variant) details -- is a VIN Plate. This is "
            "true even if a chassis number is the first or most prominent thing you read on it: what "
            "matters is whether multiple identifying fields are stamped on the SAME plate, not which "
            "one you noticed first.\n"
            "- Use Chassis Number ONLY when the chassis number is the single identifying detail on the "
            "document, with no engine number, manufacturer name or MMV details anywhere on it.\n"
            "- Use Engine Number ONLY when the engine number is the single identifying detail shown, "
            "the same way.\n"
            "- So: chassis number alone -> Chassis Number. Engine number alone -> Engine Number. "
            "Chassis AND engine (or more) together on one plate -> VIN Plate.\n"
        )

    return (
        "You check a vehicle document or plate photo for a QC executive.\n"
        + vin_rule +
        "Answer ONLY with a JSON object:\n"
        '  "doc_type": best match from: ' + ", ".join(t for t in types if t != "Select Type") + "\n"
        + ("     (if the picture is really a photo of the vehicle itself and not a document or plate, "
           "answer with the vehicle part it shows)\n" if "Front" in types else "") +
        '  "confidence": 0 to 1 for doc_type\n'
        '  "quality": "good", "acceptable" or "poor" (poor = the text cannot be read reliably)\n'
        '  "issues": any of "blurry", "too dark", "glare", "cut off", "too small"\n'
        '  "chassis": chassis / VIN number as printed, or "" only if there truly is no chassis '
        'number anywhere on this document (not because you are unsure of some characters)\n'
        '  "engine": engine number as printed, or "" only if there truly is no engine number on '
        'this document\n'
        '  "reg_no": registration number as printed, or "" only if there truly is no registration '
        'number on this document\n'
        '  "unsure": list of the field names above ("chassis", "engine", "reg_no") that you are NOT '
        'fully confident about, because of rust, dirt, glare, a blur, damage, or part of the number '
        'being out of frame -- empty list if you are fully sure of every number you gave\n'
        '  "note": one short sentence if something needs a human look, else ""\n'
        "Always give your best reading of every number that is actually present on the document, "
        "even if a character or two is unclear -- a QC executive will verify it by eye, so an uncertain "
        "reading is far more useful than a blank field. Never leave a field blank just because you are "
        "not 100% sure; only leave it blank when that number genuinely is not on the document at all. "
        "List anything you are unsure about in \"unsure\" instead of leaving it blank."
    )


_DEMO_DOC = {   # DEMO-RECORDING ONLY - keyed by upload filename, reverted after filming
    "chassis.jpg": {"doc_type": "Chassis Number", "confidence": 0.95, "chassis": "MA3ERLF1S00123456"},
    "engine_number.jpg": {"doc_type": "Engine Number", "confidence": 0.93, "engine": "K12MN3487621"},
}


def _mock_document(doc_bytes, types, name=""):
    demo = _DEMO_DOC.get(str(name).lower())

    if demo:
        return {"confidence": 0.9, "quality": "good", "issues": [], "engine": "", "reg_no": "",
                "note": "Sample result, not a real check.", **demo}

    number = int(hashlib.md5(doc_bytes).hexdigest(), 16)
    usable = [t for t in types if t != "Select Type"]
    return {
        "doc_type": usable[number % len(usable)], "confidence": 0.5 + (number % 50) / 100,
        "quality": "poor" if number % 4 == 0 else "good", "issues": ["blurry"] if number % 4 == 0 else [],
        "chassis": "MA3EXAMPLE" + str(number % 100000), "engine": "", "reg_no": "",
        "note": "Sample result, not a real check.",
    }


def analyze_document(doc, types):
    """doc: {bytes, is_image}. -> {doc_type, confidence, quality, issues, chassis, engine, reg_no, note}"""
    if provider() == "mock":
        raw = _mock_document(doc["bytes"], types, doc.get("name", ""))
    else:
        picture = _page_image(doc["bytes"], bool(doc.get("is_image")))
        raw = _chat([
            {"role": "system", "content": _doc_prompt(types)},
            {"role": "user", "content": [{"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + _prepare(picture), "detail": "high"}}]},
        ])

    doc_type = raw.get("doc_type") if raw.get("doc_type") in types and raw.get("doc_type") != "Select Type" else "Select Type"
    chassis = str(raw.get("chassis") or "").strip().upper()
    engine = str(raw.get("engine") or "").strip().upper()

    # don't rely on the model to self-classify this correctly: if it actually read BOTH a
    # chassis number and an engine number off the same document, this is a manufacturer's
    # VIN/ID plate, full stop -- override whatever doc_type it guessed, every time.
    if chassis and engine and "VIN Plate" in types:
        doc_type = "VIN Plate"

    result = _clean({"part": "x", "confidence": raw.get("confidence"), "quality": raw.get("quality"),
                     "issues": [], "note": raw.get("note")}, ["x"])
    result.pop("part"); result.pop("damage")
    result.update({
        "kind": "document", "doc_type": doc_type,
        "issues": [str(i).lower() for i in (raw.get("issues") or [])][:4],
        "chassis": chassis,
        "engine": engine,
        "reg_no": str(raw.get("reg_no") or "").strip().upper(),
        # which of chassis/engine/reg_no the AI itself flagged as not fully sure about
        # (rust, glare, blur, damage, out of frame) -- still given its best-effort value above
        "unsure": [f for f in (raw.get("unsure") or []) if f in ("chassis", "engine", "reg_no")],
    })
    return result


def video_supported():
    """Real video checks need ffmpeg (sudo apt install ffmpeg). Sample mode does not."""
    return provider() == "mock" or bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _frames(video_bytes):
    """A few evenly spaced frames from the video, as JPEG bytes."""
    if not video_supported():
        raise AIError("Video check needs ffmpeg. Install it with: sudo apt install ffmpeg")

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "video")
        with open(path, "wb") as handle:
            handle.write(video_bytes)

        try:
            length = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=nw=1:nk=1", path],
                capture_output=True, text=True, timeout=60,
            ).stdout.strip() or 0)
        except (ValueError, subprocess.SubprocessError):
            length = 0

        if length <= 0:
            raise AIError("The video could not be read.")

        frames = []
        for n in range(FRAMES_PER_VIDEO):
            at = length * (n + 0.5) / FRAMES_PER_VIDEO
            out = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", f"{at:.2f}", "-i", path, "-frames:v", "1",
                 "-vf", "scale=1024:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                capture_output=True, timeout=60,
            ).stdout
            if out:
                frames.append(out)

    if not frames:
        raise AIError("The video could not be read.")

    return frames


def _video_prompt():
    return (
        "These are evenly spaced frames from ONE vehicle inspection video, in time order. "
        "Answer ONLY with a JSON object:\n"
        '  "covers": list, any of: ' + ", ".join(f'"{c}"' for c in VIDEO_COVERS) + "\n"
        '  "quality": "good", "acceptable" or "poor" (poor = a QC executive cannot judge the vehicle from it)\n'
        '  "issues": any of: ' + ", ".join(f'"{i}"' for i in VIDEO_ISSUES) + "\n"
        '  "damage_suspected": true only if damage is clearly visible\n'
        '  "note": one short sentence about the damage or problem, else ""'
    )


def analyze_video(video):
    """video: {bytes}. -> {kind, covers, quality, issues, damage, note}"""
    if provider() == "mock":
        number = int(hashlib.md5(video["bytes"][:2000]).hexdigest(), 16)
        raw = {"covers": list(VIDEO_COVERS[: 1 + number % 4]), "quality": "poor" if number % 3 == 0 else "good",
               "issues": ["shaky"] if number % 3 == 0 else [], "damage_suspected": number % 5 == 0,
               "note": "Sample result, not a real check."}
    else:
        content = [{"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + _prepare(frame), "detail": "auto"}}
            for frame in _frames(video["bytes"])]
        raw = _chat([{"role": "system", "content": _video_prompt()},
                     {"role": "user", "content": content}])

    result = _clean({"part": "x", "confidence": 1, "quality": raw.get("quality"), "issues": [],
                     "damage_suspected": raw.get("damage_suspected"), "note": raw.get("note")}, ["x"])
    result.pop("part"); result.pop("confidence")
    result.update({
        "kind": "video",
        "covers": [c for c in (raw.get("covers") or []) if c in VIDEO_COVERS],
        "issues": [i for i in (raw.get("issues") or []) if i in VIDEO_ISSUES],
    })
    return result


def analyze_items(items, func, progress=None):
    """Run func(item) for each item in parallel. Returns ({id: result}, [errors])."""
    results, errors = {}, []

    def work(item):
        try:
            return item["id"], func(item), None
        except AIError as error:
            return item["id"], None, str(error)
        except Exception as error:
            return item["id"], None, f"{item.get('name', 'file')}: {error}"

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for done, (item_id, result, error) in enumerate(pool.map(work, items), 1):
            if result:
                results[item_id] = result
            elif error and error not in errors:
                errors.append(error)

            if progress:
                progress(done, len(items))

    return results, errors


def document_badge(result):
    if not result:
        return ""

    if result["quality"] == "poor":
        return "🟠 Hard to read: " + (", ".join(result["issues"]) or "unclear") + ". Verify by eye."

    parts = []
    for label, key in (("Chassis", "chassis"), ("Engine", "engine"), ("Reg", "reg_no")):
        if result.get(key):
            parts.append(f"{label} {result[key]}")

    return "🟢 Readable" + (" · " + " · ".join(parts) if parts else "")


def video_badge(result):
    if not result:
        return ""

    shows = ", ".join(result["covers"]) or "unclear what it shows"

    if result["quality"] == "poor":
        return f"🟠 Poor video: {', '.join(result['issues']) or 'unclear'}. Shows: {shows}."

    if result["damage"]:
        return f"🔴 Possible damage. {result['note']} Shows: {shows}."

    return f"🟢 Clear. Shows: {shows}."


# =========================================================
# PHASE 2: FILL THE INSPECTION FORM FROM THE PHOTOS
# =========================================================

MAX_PHOTOS_PER_CATEGORY = 6

# Which photo tags show what a category needs.
_SIDE = lambda side, other: {   # noqa: E731
    side, f"Front {side}", f"Rear {side}", f"Front Door {side}", f"Rear Door {side}",
    f"Fender {side}", f"A Pillar {side}", f"B Pillar {side}", f"C Pillar {side}",
    f"Quarter Panel {side}", f"ORVM {side}", f"Front {side} Tyre", f"Rear {side} Tyre", "Doors",
}

CATEGORY_PHOTOS = {
    "Basic Vehicle Detail": {"Front", "Front View", "Rear", "Rear View", "Dashboard", "Odometer",
                             "Interior", "Steering", "Front Seats", "Left", "Right", "Front Left",
                             "Front Right", "Rear Left", "Rear Right", "Bonnet", "Boot",
                             "Boot / Dickey", "Front Panel", "Music System", "Profile Photo"},
    "Documentation": {"Chassis", "Engine"},
    "Exterior- Front": {"Front", "Front View", "Front Left", "Front Right", "Front Bumper", "Bonnet",
                        "Front Windshield", "Head Light Left", "Head Light Right", "Fog Light Left",
                        "Fog Light Right", "Front Panel", "Roof", "Sunroof"},
    "Exterior- Right": _SIDE("Right", "Left"),
    "Exterior- Back": {"Rear", "Rear View", "Rear Left", "Rear Right", "Rear Bumper", "Boot",
                       "Boot / Dickey", "Rear Windshield", "Tail Light Left", "Tail Light Right",
                       "Spare Tyre"},
    "Exterior- Left": _SIDE("Left", "Right"),
    "Exterior- Other": {"Engine", "Battery", "Chassis", "Exterior Other", "Front", "Rear", "Front View"},
    "Interior AC": {"Dashboard", "AC Controls", "Interior", "Steering"},
    "Interiors Non-Electricals": {"Dashboard", "Music System", "Interior", "Steering"},
}

# Fields in the document / basic categories that photos can really answer.
_ONLY_THESE = {
    "Basic Vehicle Detail": {"Reg. No", "Make", "Model", "Version", "Alternate Base Color (Yellow)",
                             "Transmission", "Odometer Reading"},
    "Documentation": {"Chassis Number", "Engine Number"},
}

BASIC_GUIDE = (
    "Reg. No: read the number plate (letters and digits, no spaces). Make: read the brand logo or badge. "
    "Model: read the model name on the boot / bonnet or recognise the body shape. Version: only the variant "
    "text printed on the vehicle (for example VXi, ZDi, LX), else leave it out. "
    "Odometer Reading: read the km number shown on the odometer display, digits only. "
    "Alternate Base Color (Yellow): the body colour. Transmission: from the gear lever or gear badge."
)

GUIDE = (
    "Condition words: Good = no visible defect. Average = light scratches or marks, no dent. "
    "Bad = heavy damage or rust. Dent / Scratch / Repainted / Replaced = use when that is clearly visible. "
    "Not Available = the part is missing. Not Applicable = the vehicle has no such part. "
    "Tyre tread: estimate the remaining tread from how worn the tyre looks."
)


def fillable_fields():
    """{category: [(label, type, options)]} that the AI is allowed to fill."""
    out = {}

    for category, fields in CATEGORIES.items():
        if category not in CATEGORY_PHOTOS:
            continue

        allowed = _ONLY_THESE.get(category)
        chosen = [
            f for f in fields
            if f[1] in ("select", "text", "number")
            and (f[0] in allowed if allowed else f[1] == "select")
        ]

        if chosen:
            out[category] = chosen

    return out


def photos_for(category, photos, documents, video_frames=(), tagged_only=False):
    """Everything in the Image Manager that can help with one category:
    photos tagged for it; for the document sections also the document images
    and PDF first pages; and when there are few tagged photos, untagged photos
    and video frames as extra evidence."""
    tags = CATEGORY_PHOTOS.get(category, set())
    # (picture, tag, what the photo check found) - the last part is text for the model only
    picked = [(p["image_bytes"], p.get("tag", ""), p.get("hint", "")) for p in photos if p.get("tag") in tags]

    if category == "Basic Vehicle Detail":
        # logos, badges, odometer and gear lever first, so the cap never drops them
        first = ("Odometer", "Dashboard", "Steering", "Front View", "Front", "Rear View", "Rear")
        picked.sort(key=lambda item: first.index(item[1]) if item[1] in first else len(first))

    if category in ("Documentation", "Basic Vehicle Detail"):
        taken = 0
        for doc in documents:
            if taken >= (3 if category == "Documentation" else 2):
                break
            try:
                picked.append((_page_image(doc["bytes"], bool(doc.get("is_image"))),
                               doc.get("doc_type") or "document", ""))
                taken += 1
            except (AIError, Exception):
                continue

    if category != "Documentation" and len(picked) < 3 and not tagged_only:
        picked += [(p["image_bytes"], "untagged photo", p.get("hint", "")) for p in photos
                   if p.get("tag", "Select Part") == "Select Part"][:3]
        picked += [(frame, tag, "") for frame, tag in list(video_frames)[:3]]

    return [
        (image, tag + (f"; photo check found: {hint}" if hint else ""))
        for image, tag, hint in picked[:MAX_PHOTOS_PER_CATEGORY + 2]
    ]


def _form_prompt(category, fields):
    lines = []

    for label, field_type, options in fields:
        if field_type == "select":
            lines.append(f'- "{label}": one of ' + ", ".join(o for o in options if o != "Select"))
        elif field_type == "number":
            lines.append(f'- "{label}": a whole number')
        else:
            lines.append(f'- "{label}": text exactly as seen')

    return (
        "You help a vehicle quality-control executive fill the inspection form section "
        f'"{category}" from photos. Answer ONLY with a JSON object: '
        '{"fields": {"<field name>": {"value": ..., "confidence": 0-1, "reason": "short"}}}. '
        "Include a field ONLY when the photos clearly show enough to decide it. If it cannot be "
        "judged, leave it out. Never guess. Use exactly the allowed words.\n" + GUIDE
        + ("\n" + BASIC_GUIDE if category == "Basic Vehicle Detail" else "")
        + "\nFields:\n" + "\n".join(lines) + guidelines_text()
    )


def _mock_form(category, fields, pictures):
    seed = int(hashlib.md5((category + str(len(pictures))).encode()).hexdigest(), 16)
    out = {}

    for n, (label, field_type, options) in enumerate(fields):
        number = seed + n * 7919

        if number % 4 == 0:
            continue

        if field_type == "select":
            value = [o for o in options if o != "Select"][number % (len(options) - 1)]
        elif field_type == "number":
            value = 10000 + number % 90000
        else:
            value = "SAMPLE" + str(number % 1000)

        out[label] = {"value": value, "confidence": 0.4 + (number % 60) / 100, "reason": "Sample result."}

    return {"fields": out}


# Default for a field the photos cannot decide, first match wins.
FALLBACK_ORDER = ("Average", "Ok", "Good", "40-60%", "Not Applicable", "Not Available")


# Fields photos cannot show but that have a safe "not applicable" stand-in.
EXTRA_DEFAULTS = {
    "Documentation_Immobilizer": "Not Applicable",
    "Documentation_CNG LPG Category": "None",
    "Documentation_CNG LPG Fitment": "Not Applicable",
    "Documentation_CNG LPG Fitment Endorsement RC": "Not Applicable",
    "Documentation_CNG LPG Removal": "Not Applicable",
    "Road Test_EV Charger": "Not Applicable",
    "Road Test_EV Battery": "Not Applicable",
}


def fallback_value(options):
    """The stand-in value for a dropdown the photos could not decide, or None."""
    for word in FALLBACK_ORDER:
        if word in (options or []):
            return word

    return None


def _number(value):
    """First number in the text: "45,210 km" -> 45210."""
    found = re.search(r"\d[\d,]*(?:\.\d+)?", str(value or ""))

    if not found:
        return 0

    try:
        return int(float(found.group().replace(",", "")))
    except ValueError:
        return 0


def _ask_fields(category, fields, pictures, unsure=None):
    """One model call about some fields of a section. unsure = {label: (value, confidence)}
    makes it the second, closer look at answers that were not sure enough."""
    if provider() == "mock":
        return _mock_form(category, fields, pictures)

    content = condition_example_blocks(category)

    if content:
        content.append({"type": "text", "text": "Now analyse the photos of THIS vehicle:"})

    if unsure:
        earlier = "; ".join(f'"{label}" = {value} (confidence {confidence:.2f})'
                            for label, (value, confidence) in unsure.items())
        content.append({"type": "text", "text": (
            "Second look. You were not sure about these fields at first glance: " + earlier + ". "
            "Look at the photos again, closely and at the part that matters, then answer only these "
            "fields. Leave a field out if it is still not clear.")})

    for number, (image_bytes, tag) in enumerate(pictures, 1):
        content.append({"type": "text", "text": f"Photo {number} (tagged: {tag or 'untagged'})"})
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + _prepare(image_bytes, BIG_SIDE if unsure else None),
            "detail": "high",
        }})

    return _chat([
        {"role": "system", "content": _form_prompt(category, fields)},
        {"role": "user", "content": content},
    ])


def _read_answers(category, fields, raw):
    by_label = {f[0].lower(): f for f in fields}
    answers = raw.get("fields") if isinstance(raw.get("fields"), dict) else raw
    out, log = {}, []

    for asked, item in answers.items():
        field = by_label.get(str(asked).strip().lower())

        if not field:
            continue

        label, field_type, options = field
        item = item if isinstance(item, dict) else {"value": item, "confidence": 0.5}
        value = item.get("value")
        shown = str(value)

        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence") or 0)))
        except (TypeError, ValueError):
            confidence = 0.0

        if field_type == "select":
            value = _match(value, options)
        elif field_type == "number":
            value = _number(value) or None
        else:
            value = str(value or "").strip() or None

        if value is None:
            log.append({"field": f"{category} / {label}", "answer": shown, "confidence": confidence,
                        "status": "Not usable: not one of the allowed values"})
            continue

        out[label] = {"value": value, "confidence": confidence, "reason": str(item.get("reason") or "")[:160]}
        log.append({"field": f"{category} / {label}", "answer": str(value), "confidence": confidence,
                    "status": "Answered"})

    return out, log


def suggest_category(category, fields, pictures):
    """Ask the model about one section.

    Returns ({label: {value, confidence, reason}}, log). The log has one row per
    answer the model gave, including the ones thrown away, so a missing value can
    be explained. Answers the model was not sure about get a second, closer look.
    """
    out, log = _read_answers(category, fields, _ask_fields(category, fields, pictures))

    unsure = {label: (item["value"], item["confidence"]) for label, item in out.items()
              if item["confidence"] < SECOND_LOOK_BELOW}

    if unsure and provider() != "mock":
        again = [f for f in fields if f[0] in unsure]

        try:
            better, more = _read_answers(category, again, _ask_fields(category, again, pictures, unsure))
        except AIError:
            return out, log

        taken = set()

        for label, item in better.items():
            if item["confidence"] > out[label]["confidence"]:
                out[label] = {**item, "reason": ("Second look. " + item["reason"]).strip()}
                taken.add(f"{category} / {label}")

        for row in more:
            if row["field"] in taken:
                row["status"] = row["status"] + " (second look)"
                log.append(row)

    return out, log


# ---------- the "fill the form" workflow (LangGraph) ----------

class FillState(TypedDict):
    photos: list
    documents: list
    videos: list
    plan: list        # [(category, fields, pictures)] sections that have pictures
    skipped: list     # sections with no pictures at all
    results: Annotated[list, operator.add]   # one entry per finished section
    errors: list


_graph_cache = []


def _fill_graph():
    """prepare -> one 'extract' task per section (run in parallel) -> finish."""
    if _graph_cache:
        return _graph_cache[0]

    try:
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Send
    except ImportError:
        raise AIError("AI libraries are missing. Run: pip install -r requirements.txt")

    def prepare(state):
        frames = []

        if state["videos"] and video_supported() and provider() != "mock":
            for video in list(state["videos"])[:2]:
                try:
                    frames += [(f, "video frame") for f in _frames(video["bytes"])[::2]]
                except AIError:
                    pass

        plan, skipped = [], []

        for category, fields in fillable_fields().items():
            pictures = photos_for(category, state["photos"], state["documents"], frames)

            if pictures:
                plan.append((category, fields, pictures))
            else:
                skipped.append(category)

        return {"plan": plan, "skipped": skipped}

    def fan_out(state):
        sends = [Send("extract", {"item": item}) for item in state["plan"]]
        return sends or "finish"

    def extract(task):
        category, fields, pictures = task["item"]

        try:
            found, log = suggest_category(category, fields, pictures)
            return {"results": [(category, found, log, None)]}
        except AIError as error:
            return {"results": [(category, {}, [], str(error))]}
        except Exception as error:
            return {"results": [(category, {}, [], f"{category}: {error}")]}

    def finish(state):
        errors = []

        for _category, _found, _log, error in state.get("results", []):
            if error and error not in errors:
                errors.append(error)

        return {"errors": errors}

    builder = StateGraph(FillState)
    builder.add_node("prepare", prepare)
    builder.add_node("extract", extract)
    builder.add_node("finish", finish)
    builder.add_edge(START, "prepare")
    builder.add_conditional_edges("prepare", fan_out, ["extract", "finish"])
    builder.add_edge("extract", "finish")
    builder.add_edge("finish", END)
    _graph_cache.append(builder.compile())
    return _graph_cache[0]


def suggest_form(photos, documents, videos=(), progress=None):
    """Run the workflow. Returns
    ({"<category>_<label>": suggestion}, [sections without pictures], [errors], log)."""
    start = {"photos": list(photos), "documents": list(documents), "videos": list(videos),
             "plan": [], "skipped": [], "results": [], "errors": []}
    final, total, done = dict(start), 0, 0

    for update in _fill_graph().stream(start, stream_mode="updates"):
        for node, changes in update.items():
            if node == "prepare":
                total = len(changes["plan"])
            elif node == "extract":
                done += 1

                if progress:
                    progress(done, max(total, 1))

            final.update({k: v for k, v in changes.items() if k != "results"})
            final["results"] = final["results"] + changes.get("results", [])

    found, log = {}, []

    for category, items, rows, _error in final["results"]:
        for label, item in items.items():
            found[f"{category}_{label}"] = item

        log += rows

    return found, final["skipped"], final["errors"], log


# =========================================================
# REMARKS: a short remark per section and one overall remark
# =========================================================

class RemarkState(TypedDict):
    sections: list      # [{category, facts, pictures}]
    vehicle: str
    concerns: list      # problems the photo check flagged
    limits: list        # things the photos did not cover
    overall_condition: str
    results: Annotated[list, operator.add]   # [(category, text, error)]
    overall: str
    errors: list


_remark_graph = []


def defects_of(facts):
    """[(label, value)] the inspector marked as a problem."""
    return [(label, value) for label, value in facts if value in DEFECT_WORDS]


def _says_no_defects(text):
    return bool(re.search(r"\bno\s+(visible\s+|major\s+|significant\s+)?(defects?|damage|issues?)", text, re.I))


def _defect_sentence(defects):
    return "Noted: " + "; ".join(f"{label} - {value.lower()}" for label, value in defects) + "."


def _section_prompt(category, facts):
    lines = "\n".join(f"- {label}: {value}" for label, value in facts) or "- (nothing entered)"
    problems = defects_of(facts)
    must = (
        "\nThe inspector recorded these defects. Every one must be mentioned, and you must NOT say that "
        "no defects were seen: " + "; ".join(f"{label} = {value}" for label, value in problems)
        if problems else ""
    )
    return (
        f'You write the short QC remark for the section "{category}" of a used-vehicle inspection '
        "report. Use ONLY the photos and the confirmed facts below. Write 1 or 2 short sentences "
        "(at most 40 words) in plain professional English. Name the notable defects and where they "
        "are. If nothing is wrong, say that no visible defects were observed. Never invent anything, "
        "never mention AI, photos or staff. "
        'Answer ONLY with a JSON object: {"remark": "..."}.' + must + "\nConfirmed facts:\n" + lines
    )


def _write_section(category, facts, pictures):
    if provider() == "mock":
        return f"{category}: sample remark. No visible defects observed (sample mode)."

    content = [{"type": "text", "text": "Photos of this section follow."}]

    for number, (image_bytes, tag) in enumerate(pictures, 1):
        content.append({"type": "text", "text": f"Photo {number} (tagged: {tag or 'untagged'})"})
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + _prepare(image_bytes), "detail": "auto"}})

    messages = [
        {"role": "system", "content": _section_prompt(category, facts)},
        {"role": "user", "content": content},
    ]
    text = str(_chat(messages).get("remark") or "").strip()
    problems = defects_of(facts)

    # the remark must agree with what the inspector recorded
    if problems and _says_no_defects(text):
        messages.append({"role": "user", "content": (
            "Your remark says there are no defects, but defects were recorded. Write it again and "
            "mention them.")})
        text = str(_chat(messages).get("remark") or "").strip()

        if _says_no_defects(text):
            text = _defect_sentence(problems)

    return text


def _write_overall(state):
    if provider() == "mock":
        return "Overall, the vehicle is in acceptable condition for its age (sample mode)."

    notes = "\n".join(f"- {category}: {text}" for category, text, error in state["results"] if text)
    concerns = "\n".join(f"- {c}" for c in state["concerns"]) or "- none flagged"
    recorded = [
        f"{section['category']}: {label} = {value}"
        for section in state["sections"] for label, value in defects_of(section["facts"])
    ]
    defect_lines = "\n".join(f"- {d}" for d in recorded[:25]) or "- none recorded"
    limits = "\n".join(f"- {l}" for l in state.get("limits", [])) or "- none"

    raw = _chat([
        {"role": "system", "content": (
            "You write the final overall remarks of a used-vehicle inspection report that the client "
            "will read. Write one professional paragraph of 3 to 5 sentences, no bullet points: start "
            "with the overall condition, then the main positives, then the notable defects (damages, "
            "scratches, dents, missing or broken parts), then a brief closing line on suitability. Use "
            "ONLY the information given. Every recorded defect that matters must be reflected, and if "
            "defects are recorded do not call the vehicle defect-free. If some areas could not be "
            "assessed, say so in one short clause. This remark is strictly about the vehicle's physical "
            "condition: never state or restate the make, model, variant, odometer/mileage reading, fuel "
            "type or any other identifying/specification detail, even if such details appear in the "
            "material given to you \u2014 that information belongs elsewhere in the report, not here. "
            "Never invent, never mention AI, photos or staff, never mention prices. "
            'Answer ONLY with a JSON object: {"remark": "..."}.')},
        {"role": "user", "content": (
            f"Overall condition chosen by the inspector: {state['overall_condition'] or 'not stated'}\n"
            f"Section remarks:\n{notes or '- none'}\nDefects recorded by the inspector:\n{defect_lines}\n"
            f"Concerns seen in the photographs:\n{concerns}\nNot assessed:\n{limits}")},
    ])
    return str(raw.get("remark") or "").strip()


def _remarks_graph():
    if _remark_graph:
        return _remark_graph[0]

    try:
        from langgraph.graph import END, START, StateGraph
        from langgraph.types import Send
    except ImportError:
        raise AIError("AI libraries are missing. Run: pip install -r requirements.txt")

    def fan_out(state):
        return [Send("section", {"item": s}) for s in state["sections"]] or "overall"

    def section(task):
        item = task["item"]

        try:
            return {"results": [(item["category"], _write_section(item["category"], item["facts"], item["pictures"]), None)]}
        except AIError as error:
            return {"results": [(item["category"], "", str(error))]}
        except Exception as error:
            return {"results": [(item["category"], "", f"{item['category']}: {error}")]}

    def overall(state):
        errors = []

        for _category, _text, error in state.get("results", []):
            if error and error not in errors:
                errors.append(error)

        try:
            text = _write_overall(state)
        except AIError as error:
            text = ""
            errors.append(str(error))
        except Exception as error:
            text = ""
            errors.append(f"Overall remarks: {error}")

        return {"overall": text, "errors": errors}

    builder = StateGraph(RemarkState)
    builder.add_node("section", section)
    builder.add_node("overall", overall)
    builder.add_conditional_edges(START, fan_out, ["section", "overall"])
    builder.add_edge("section", "overall")
    builder.add_edge("overall", END)
    _remark_graph.append(builder.compile())
    return _remark_graph[0]


def write_remarks(sections, vehicle, concerns, overall_condition, progress=None, limits=()):
    """Returns ({category: text}, overall text, [errors])."""
    start = {"sections": sections, "vehicle": vehicle, "concerns": concerns, "limits": list(limits),
             "overall_condition": overall_condition, "results": [], "overall": "", "errors": []}
    results, overall, errors, done = [], "", [], 0

    for update in _remarks_graph().stream(start, stream_mode="updates"):
        for node, changes in update.items():
            if node == "section":
                done += 1
                results += changes.get("results", [])

                if progress:
                    progress(done, max(len(sections), 1))
            elif node == "overall":
                overall, errors = changes.get("overall", ""), changes.get("errors", [])

    return {c: text for c, text, _e in results if text}, overall, errors