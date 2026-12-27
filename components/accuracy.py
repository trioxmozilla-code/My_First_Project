"""How often the AI's own suggestions matched what the vehicle ended up recorded as.

This is measured only from decided cases (Approved / Hold / Rejected): once a case is
decided, its photo tags and form answers are taken to be settled. "Kept" means the final
answer still matches what the AI first suggested; "changed" means the executive (or a
manager) ended up with something different. This is an internal reading of the AI, never
shown to a client or in the PDF report.

A limitation worth keeping in mind: "kept" is not proof the AI was right, only that nobody
changed it. A field nobody looked at closely counts as kept either way.
"""

from collections import Counter

from components import ai, db

# The documents / numbers worth tracking separately, because a wrong one matters most.
TRACKED_FIELDS = ["Basic Vehicle Detail_Reg. No", "Documentation_Chassis Number", "Documentation_Engine Number"]
FIELD_LABELS = {
    "Basic Vehicle Detail_Reg. No": "Registration number",
    "Documentation_Chassis Number": "Chassis number",
    "Documentation_Engine Number": "Engine number",
}


def _norm(value):
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def compute():
    """One pass over every decided case. Returns a dict ready for the AI Accuracy page."""
    case_keys = list(db.get_status_overrides().keys())

    part_total = 0
    part_kept = 0
    confusions = Counter()          # (ai said this part, exec kept this tag instead) -> count

    field_total = {key: 0 for key in TRACKED_FIELDS}
    field_kept = {key: 0 for key in TRACKED_FIELDS}

    other_field_total = 0
    other_field_kept = 0

    cases_with_data = 0

    for case_key in case_keys:
        tags = db.get_photo_tags(case_key)
        photo_ai = db.get_photo_ai(case_key)
        form = db.get_form(case_key)
        form_ai = db.get_form_ai(case_key)

        if not photo_ai and not form_ai:
            continue

        cases_with_data += 1

        for photo_id, result in photo_ai.items():
            part = result.get("part")
            confidence = result.get("confidence") or 0

            if not part or part in ("Select Part", "Other") or confidence < ai.MIN_CONFIDENCE:
                continue

            part_total += 1
            final_tag = tags.get(photo_id) or "Select Part"

            if final_tag == part:
                part_kept += 1
            else:
                confusions[(part, final_tag)] += 1

        for field_key, item in form_ai.items():
            value = item.get("value")

            if value in (None, ""):
                continue

            final_value = form.get(field_key)
            matched = _norm(value) == _norm(final_value) if final_value not in (None, "") else False

            if field_key in field_total:
                field_total[field_key] += 1
                field_kept[field_key] += int(matched)
            else:
                other_field_total += 1
                other_field_kept += int(matched)

    def pct(kept, total):
        return round(100 * kept / total) if total else None

    fields = []

    for key in TRACKED_FIELDS:
        total = field_total[key]

        if total:
            fields.append({
                "Field": FIELD_LABELS[key], "Checked": total,
                "Matched final answer": field_kept[key],
                "Accuracy": f"{pct(field_kept[key], total)}%",
            })

    top_confusions = [
        {"AI said": a, "Exec kept instead": b, "Times": n}
        for (a, b), n in confusions.most_common(8)
    ]

    return {
        "cases_with_data": cases_with_data,
        "cases_total": len(case_keys),
        "part_total": part_total, "part_kept": part_kept, "part_pct": pct(part_kept, part_total),
        "other_field_total": other_field_total, "other_field_kept": other_field_kept,
        "other_field_pct": pct(other_field_kept, other_field_total),
        "fields": fields,
        "top_confusions": top_confusions,
    }