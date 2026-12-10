"""Workspace rules: what is mandatory, pre-filled or locked in the QC form.

Managers and Admins set the rules on the portal's "Workspace Rules" page.
The workspace reads them with load(). Nothing is stored for a field until
someone changes it, so the defaults are:

    every field required, no default value, nobody locked out.
"""

import json
from datetime import date, datetime

from components import db
from components.form_schema import CATEGORIES

SETTING_KEY = "workspace_rules"

DEFAULT_RULES = {
    "fields": {},        # "<category>::<label>": {"required": bool, "default": str, "locked": bool}
    "categories": {},    # "<category>": {"remarks_required": bool}
    "min_photos": 1,
    "min_videos": 0,
    "min_documents": 0,
    "approve_remarks_required": False,
    "profile_photo_required": True,   # a photo tagged Profile Photo (the report cover) is needed to approve
    "required_images": ["Front", "Rear", "Left", "Right", "Dashboard", "Odometer", "Engine"],   # warning only
    "custom_photo_tags": [],        # extra image names that belong in the Photos tab
    "custom_doc_tags": [],          # extra image names that belong in the Documents tab
    "max_open_per_executive": 0,    # workload limit: open vehicles one executive may hold (0 = no limit)
    "executive_limits": {},         # per executive: {name: limit}, replaces the default above (0 = no limit)
    "idle_logout_minutes": 15,      # signed out after this many minutes of inactivity (0 = never)
    "tpa_vehicle_type": "Car",      # pre-selected on the TPA upload page
    "tpa_product_type": "",         # pre-filled product type
    "tpa_min_photos": 1,            # photos a TPA must upload
    "ai_fallback": "auto",          # default for fields the photos cannot decide ("" = leave empty)
    "ai_min_confidence": 70,        # % an AI suggestion needs before it fills a field
}

SKIP_TYPES = ("checkbox",)   # a tick box is always "filled"


def field_key(category, label):
    return f"{category}_{label}"


def load():
    rules = json.loads(json.dumps(DEFAULT_RULES))

    try:
        saved = json.loads(db.get_setting(SETTING_KEY, "") or "{}")
    except ValueError:
        saved = {}

    rules.update({k: v for k, v in saved.items() if k in rules})
    return rules


def save(rules):
    db.set_setting(SETTING_KEY, json.dumps(rules))


def field_rule(rules, category, label):
    saved = rules["fields"].get(f"{category}::{label}", {})
    return {
        "required": bool(saved.get("required", True)),
        "default": str(saved.get("default", "") or ""),
        "locked": bool(saved.get("locked", False)),
    }


def remarks_required(rules, category):
    return bool(rules["categories"].get(category, {}).get("remarks_required", False))


# ---------- default values ----------

def default_problem(field_type, options, text):
    """Why a default value is not valid for the field (empty text = no default)."""
    text = text.strip()

    if not text:
        return ""

    if field_type in ("select", "radio"):
        if text == "Select" or text not in options:
            return "must be one of the dropdown values"
    elif field_type == "number":
        if not text.isdigit():
            return "must be a whole number"
    elif field_type == "date":
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return "must be a date like 2026-12-31"
    elif field_type == "checkbox":
        if text.lower() not in ("yes", "no"):
            return "must be Yes or No"

    return ""


def default_value(field_type, text):
    """The widget value for a saved default (None when there is none)."""
    text = (text or "").strip()

    if not text:
        return None

    if field_type == "number":
        return int(text)
    if field_type == "date":
        return datetime.strptime(text, "%Y-%m-%d").date()
    if field_type == "checkbox":
        return text.lower() == "yes"

    return text


# ---------- completeness check (used when approving) ----------

def is_filled(field_type, value):
    if field_type in SKIP_TYPES:
        return True
    if value is None:
        return False
    if field_type == "number":
        return value > 0
    if field_type in ("select", "radio"):
        return str(value) not in ("", "Select")
    if field_type == "date":
        return isinstance(value, (date, datetime))

    return bool(str(value).strip())


def missing_fields(rules, values):
    """{category: [labels]} of required fields that are still empty."""
    missing = {}

    for category, fields in CATEGORIES.items():
        for label, field_type, _options in fields:
            if field_rule(rules, category, label)["required"] and not is_filled(
                field_type, values.get(field_key(category, label))
            ):
                missing.setdefault(category, []).append(label)

        if remarks_required(rules, category) and not str(
            values.get(f"remarks_{category}") or ""
        ).strip():
            missing.setdefault(category, []).append("QC Remarks")

    return missing


def missing_count(rules, values, category):
    return len(missing_fields(rules, values).get(category, []))