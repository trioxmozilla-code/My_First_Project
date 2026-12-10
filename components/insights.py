"""AI Insights: a condition score, a damage register and a suggested next step, worked out from the
photo checks that already exist (no extra AI call, so it costs no waiting time).

Everything here is a suggestion for the QC executive, who always makes the final decision.
"""

SEVERITY_ORDER = {"minor": 1, "moderate": 2, "severe": 3}
SEVERITY_POINTS = {"minor": 3, "moderate": 8, "severe": 15}

LEVELS = (
    (80, "good", "Looks good", "Nothing serious found. A quick review should be enough."),
    (60, "review", "Needs review", "Some issues found. Look at the damage list before deciding."),
    (0, "attention", "Needs attention", "Serious or many issues. A careful check, or Hold, is worth considering."),
)


def build(photos, results, gaps=(), plate_problem=False):
    """photos: the photo items, results: {photo_id: AI result}, gaps: required images still missing."""
    checked = [(i, p, results[p["id"]]) for i, p in enumerate(photos, 1) if p["id"] in results]

    if not checked:
        return None

    damages = {}
    unclear = 0

    for number, photo, found in checked:
        if found.get("quality") == "poor":
            unclear += 1

        if not found.get("damage"):
            continue

        part = found.get("damage_on") or (found.get("part") if found.get("part") != "Select Part" else "") \
            or photo.get("tag", "")
        kind = found.get("damage_type") or "damage"
        severity = found.get("severity") if found.get("severity") in SEVERITY_ORDER else "minor"
        key = (part, kind)
        row = damages.get(key)

        if not row or SEVERITY_ORDER[severity] > SEVERITY_ORDER[row["Severity"]]:
            damages[key] = {
                "Part": part or "Not clear", "Damage": kind.title(), "Severity": severity,
                "Photo": f"#{number} {photo.get('name', '')}".strip(), "Note": found.get("note", ""),
            }

    for number, photo, found in checked:
        # a part the AI thinks is missing, broken or taken apart - always worth at least a
        # "moderate" flag, even on a photo that is otherwise fine quality-wise
        for issue in found.get("part_issues", ()):
            key = (issue["on"], issue["kind"])
            row = damages.get(key)

            if not row or SEVERITY_ORDER["moderate"] > SEVERITY_ORDER[row["Severity"]]:
                damages[key] = {
                    "Part": issue["on"] or "Not clear", "Damage": issue["kind"].title(), "Severity": "moderate",
                    "Photo": f"#{number} {photo.get('name', '')}".strip(), "Note": issue.get("note", ""),
                }

    register = sorted(damages.values(), key=lambda r: -SEVERITY_ORDER[r["Severity"]])
    points = min(sum(SEVERITY_POINTS[r["Severity"]] for r in register), 50)
    points += min(unclear * 2, 10) + min(len(gaps) * 4, 20) + (10 if plate_problem else 0)
    score = max(100 - points, 0)
    level = next(item for item in LEVELS if score >= item[0])

    return {
        "score": score, "tone": level[1], "headline": level[2], "advice": level[3],
        "damages": register,
        "severe": sum(1 for r in register if r["Severity"] == "severe"),
        "unclear": unclear, "gaps": list(gaps), "plate_problem": plate_problem,
        "checked": len(checked), "total": len(photos),
    }