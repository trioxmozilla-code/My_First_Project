"""Client-facing Vehicle Inspection Report (PDF).

    from components import report
    pdf_bytes = report.build_report("<loan_number>::<reg_no>", vehicle)

Everything is read from the saved case in the database (components/db.py), so
the report can be built from any page. Only APPROVED cases get a report. The
report never shows internal information (executives, managers, assignment or
QC history).

Optional settings
  * Logo:  put a PNG at  assets/logo.png  (next to app.py) - it replaces the
           brand text in the cover header.
  * QR:    set the environment variable REPORT_VERIFY_URL to your
           verification page (for example https://example.com/verify). The QR
           then opens  <REPORT_VERIFY_URL>/<certificate no>.  Without it the
           QR contains the certificate details as plain text.

Needs:  pip install reportlab Pillow
"""

import hashlib
import io
import os
import re
import zipfile
from datetime import date, datetime
from pathlib import Path

from PIL import Image
from reportlab.graphics import renderPDF
from reportlab.graphics.barcode import qr
from reportlab.graphics.shapes import Drawing
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    BaseDocTemplate, Frame, Image as RLImage, KeepTogether, NextPageTemplate,
    PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle,
)

from components import db

try:
    import pymupdf
except ImportError:  # only used to count PDF pages
    pymupdf = None

BRAND = "CARDEKHO"
LOGO_PATH = Path(__file__).resolve().parent.parent / "assets" / "logo.png"
VERIFY_URL = os.environ.get("REPORT_VERIFY_URL", "").rstrip("/")

# Images / videos are copied to  static/reports/<token>/  (served by Streamlit
# at  <base>/app/static/reports/<token>/...  because enableStaticServing is
# on) and linked from the report. Set REPORT_DOWNLOAD_BASE_URL to the address
# clients can reach the portal on, e.g. https://qc.yourcompany.com
DOWNLOAD_BASE_URL = os.environ.get("REPORT_DOWNLOAD_BASE_URL", "http://localhost:8501").rstrip("/")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "reports"

W, H = A4
NAVY = colors.HexColor("#0b1f3a")
NAVY2 = colors.HexColor("#14325c")
GOLD = colors.HexColor("#c9a227")
INK = colors.HexColor("#1e293b")
MUTED = colors.HexColor("#64748b")
LINE = colors.HexColor("#e2e8f0")
SOFT = colors.HexColor("#f6f8fb")
GREEN = colors.HexColor("#16a34a")
AMBER = colors.HexColor("#d97706")
RED = colors.HexColor("#dc2626")
BLUE_LINK = colors.HexColor("#1765b3")


# =========================================================
# SCORING (how a saved answer becomes a condition score)
# =========================================================

# 1.0 = fine ... 0 = poor. Answers not listed (Yes / No, "Not Applicable",
# free text) are not scored.
POINTS = {
    "good": 1, "ok": 1, "available": 1, "satisfactory": 1, "original": 1,
    "80+%": 1, "60-80%": 0.75, "40-60%": 0.5, "20-40%": 0.3, "0-20%": 0.1,
    "average": 0.6, "spotted": 0.7, "foggy": 0.6, "scratch": 0.6,
    "scratched": 0.6, "repainted": 0.5, "replaced": 0.5, "dent": 0.4,
    "weak": 0.4, "not available": 0.3, "bad": 0.1, "broken": 0.1,
    "cracked": 0.1, "missing": 0.1,
}

# Answers shown in amber / red in the detailed findings.
MINOR = {"average", "spotted", "foggy", "scratch", "scratched", "repainted",
         "replaced", "dent", "weak", "40-60%", "20-40%", "not available"}
MAJOR = {"bad", "broken", "cracked", "missing", "0-20%"}

AREAS = [  # (name shown, categories it is built from)
    ("Exterior - Front", ["Exterior- Front"]),
    ("Exterior - Right", ["Exterior- Right"]),
    ("Exterior - Back", ["Exterior- Back"]),
    ("Exterior - Left", ["Exterior- Left"]),
    ("Exterior - Other", ["Exterior- Other"]),
    ("Interior & Features", ["Interior AC", "Interiors Non-Electricals", "Road Test"]),
]
TYRE_FIELDS = [
    ("Exterior- Right", "Front right tyre tread"),
    ("Exterior- Left", "Front left tyre tread"),
    ("Exterior- Right", "Rear right tyre tread"),
    ("Exterior- Left", "Rear left tyre tread"),
]
FINDING_CATEGORIES = [
    "Exterior- Front", "Exterior- Right", "Exterior- Back", "Exterior- Left",
    "Exterior- Other", "Interior AC", "Interiors Non-Electricals", "Road Test",
]


VAHAN_FIELDS = [  # same list as the workspace "Vahan Details" box
    "Owner Name", "Owner Permanent Address", "Registered RTO",
    "RC Blacklist Status", "Fitness Upto", "Insurer", "Policy Number",
    "Insurance Valid Upto", "PUCC Number", "PUCC Valid Upto",
    "Name of Financier", "Vehicle Category", "Vehicle Class", "Fuel Norms",
    "Engine Capacity", "Body Type", "Car Colour", "RC Tax Upto",
    "Permit Type", "Permit Valid Upto",
]


# =========================================================
# READING THE SAVED CASE
# =========================================================

class Case:
    def __init__(self, case_key, saved, vehicle):
        self.case_key = case_key
        self.saved = saved
        self.form = saved["form"]
        self.vehicle = vehicle or {}

    def get(self, category, field):
        value = self.form.get(f"{category}_{field}")
        if value is None or value is False:
            return ""
        if isinstance(value, bool):
            return "Yes"
        if isinstance(value, (datetime, date)):
            return value.strftime("%d-%m-%Y")
        text = str(value).strip()
        if text in ("Select", "Select Type", "Select Part", "0") and field not in (
            "No. of Alloy wheels",
        ):
            return ""
        return text

    def category_items(self, category):
        """[(field, value)] for every answered field of a category."""
        prefix = f"{category}_"
        items = []
        for key, value in self.form.items():
            if key.startswith(prefix):
                text = self.get(category, key[len(prefix):])
                if text:
                    items.append((key[len(prefix):], text))
        return items


def score_of(values):
    points = [POINTS[v.lower()] for v in values if v.lower() in POINTS]
    return (10 * sum(points) / len(points), len(points)) if points else (None, 0)


def half(x):
    return round(x * 2) / 2


def compute_scores(case):
    areas = []
    all_points = 0
    for name, cats in AREAS:
        values = [v for c in cats for _, v in case.category_items(c)]
        score, count = score_of(values)
        if score is not None:
            areas.append((name, half(score)))
            all_points += count

    tyre_values = [case.get(c, f) for c, f in TYRE_FIELDS]
    score, count = score_of([v for v in tyre_values if v])
    if score is not None:
        areas.append(("Tyres", half(score)))
        all_points += count

    overall = half(sum(s for _, s in areas) / len(areas)) if areas else None
    return areas, overall, all_points


def concerns(case):
    """[(category, field, value)] answers that need attention, worst first."""
    found = []
    for category in FINDING_CATEGORIES:
        for field, value in case.category_items(category):
            low = value.lower()
            if low in MAJOR:
                found.append((0, field, value))
            elif low in MINOR:
                found.append((1, field, value))
    found.sort(key=lambda x: x[0])
    return [(f, v) for _, f, v in found]


def compliance_rows(case):
    """[(label, value, state)] state: 'ok' | 'action' | 'note'."""
    rows = []

    def add(field, bad=(), note=()):
        value = case.get("Documentation", field)
        if not value:
            return
        low = value.lower()
        state = "action" if low in bad else "note" if low in note else "ok"
        rows.append((field, value, state))

    add("RC Available", bad=("photocopy", "not available"))
    add("Is the car under Hypothecation", note=("yes",))
    add("Road tax paid", bad=("no",))
    add("Road tax validity")
    add("Type of Insurance", bad=("expired", "not available"))
    add("Key Available", bad=("no",))
    add("Immobilizer")
    add("CNG LPG Category")
    add("CNG LPG Fitment")
    add("CNG LPG Fitment Endorsement RC", bad=("not endorsed in rc",))
    add("CNG LPG Removal")
    add("CNG Fitness plate", bad=("not valid", "not available"))
    return rows


# =========================================================
# IMAGES
# =========================================================

def _open(raw):
    image = Image.open(io.BytesIO(raw))
    return image.convert("RGB")


def fit_image(raw, ratio=4 / 3, width=900, crop=False):
    """JPEG of exactly `ratio` shape; the photo is padded (or cropped)."""
    image = _open(raw)
    height = int(width / ratio)

    if crop:
        scale = max(width / image.width, height / image.height)
    else:
        scale = min(width / image.width, height / image.height)

    image = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
    )
    canvas = Image.new("RGB", (width, height), (238, 242, 247))
    canvas.paste(image, ((width - image.width) // 2, (height - image.height) // 2))

    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=82)
    out.seek(0)
    return out


def pick_cover(photos):
    """The cover photo of the report: the photo tagged Profile Photo (mandatory before
    approval). The other names only serve older cases that have no profile photo."""
    for wanted in ("Profile Photo", "Profile Picture", "Front Right", "Front Left", "Front"):
        for photo in photos:
            if photo.get("tag") == wanted:
                return photo
    return photos[0] if photos else None


def _media_token(case_key, updated_at):
    return hashlib.sha256(f"{case_key}|media|{updated_at}".encode()).hexdigest()[:24]


PDFJS_BASE = os.environ.get(
    "REPORT_PDFJS_BASE", "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174"
).rstrip("/")

VIEWER_HTML = """<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Inspection Report - @REG@</title>
<link rel="stylesheet" href="@BASE@/web/pdf_viewer.css">
<style>
 html,body{height:100%;margin:0;background:#525659;font-family:Arial,sans-serif}
 #bar{position:fixed;top:0;left:0;right:0;height:46px;background:#0b1f3a;color:#fff;
      display:flex;align-items:center;gap:10px;padding:0 16px;z-index:10;box-shadow:0 2px 6px rgba(0,0,0,.35)}
 #bar b{font-size:14px;letter-spacing:.5px;margin-right:auto}
 #bar a,#bar button{background:#c9a227;color:#0b1f3a;border:0;border-radius:6px;padding:7px 14px;
      font-weight:bold;font-size:13px;text-decoration:none;cursor:pointer}
 #wrap{position:absolute;top:46px;bottom:0;left:0;right:0;overflow:auto}
 .pdfViewer .page{margin:12px auto;box-shadow:0 2px 10px rgba(0,0,0,.4)}
 #msg{color:#fff;padding:30px;text-align:center}
</style></head><body>
<div id="bar"><b>VEHICLE INSPECTION REPORT &nbsp;|&nbsp; @REG@</b>
 <button id="print">Print</button><a href="@PDF@" download>Download PDF</a></div>
<div id="wrap"><div id="viewer" class="pdfViewer"></div><div id="msg">Loading report...</div></div>
<script src="@BASE@/build/pdf.min.js"></script>
<script src="@BASE@/web/pdf_viewer.js"></script>
<script>
 pdfjsLib.GlobalWorkerOptions.workerSrc = "@BASE@/build/pdf.worker.min.js";
 var bus = new pdfjsViewer.EventBus();
 // every link inside the report opens in a NEW tab
 var links = new pdfjsViewer.PDFLinkService({eventBus: bus,
   externalLinkTarget: pdfjsViewer.LinkTarget.BLANK, externalLinkRel: "noopener noreferrer"});
 var viewer = new pdfjsViewer.PDFViewer({container: document.getElementById("wrap"),
   viewer: document.getElementById("viewer"), eventBus: bus, linkService: links});
 links.setViewer(viewer);
 bus.on("pagesinit", function(){ viewer.currentScaleValue = "page-width"; document.getElementById("msg").remove(); });
 window.addEventListener("resize", function(){ viewer.currentScaleValue = "page-width"; });
 pdfjsLib.getDocument("@PDF@").promise.then(function(doc){ viewer.setDocument(doc); links.setDocument(doc); })
   .catch(function(){ document.getElementById("msg").innerHTML =
      'The viewer could not load. <a style="color:#c9a227" href="@PDF@">Open the PDF directly</a>'; });
 document.getElementById("print").onclick = function(){
   var f = document.createElement("iframe"); f.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0";
   f.src = "@PDF@"; f.onload = function(){ try { f.contentWindow.focus(); f.contentWindow.print(); } catch(e) { window.open("@PDF@"); } };
   document.body.appendChild(f); };
</script></body></html>"""


def ensure_report_file(case_key, vehicle=None):
    """Make sure the PDF exists in the static folder and return its web path.

    The path changes whenever the case is saved again, so an old report is
    never shown after a re-approval. Open it with a normal link (new tab):
    the browser's own viewer then offers Print and Download.
    """
    updated_at = db.get_updated_at(case_key)
    if updated_at is None:
        raise ValueError("This case has not been saved yet.")

    reg = case_key.split("::")[-1]
    name = report_filename(reg)
    token = _media_token(case_key, updated_at)
    target = STATIC_DIR / token / name
    page = target.with_name("report.html")

    if not target.is_file() or not page.is_file():
        pdf = build_report(case_key, vehicle)  # also (re)creates the media folder
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf)
        page.write_text(
            VIEWER_HTML.replace("@BASE@", PDFJS_BASE).replace("@PDF@", name).replace("@REG@", esc(reg)),
            encoding="utf-8",
        )

    # report.html shows the PDF; its links (videos, images) open in a new tab
    return f"/app/static/reports/{token}/report.html"


def publish_media(case_key, saved, reg):
    """Copy the images / videos to the static folder; return their links.

    -> {"images": url or None, "videos": url or None, "video_count": n}
    The folder name is a long hash, so only people holding the report (the
    link) can open the files.
    """
    token = _media_token(case_key, saved.get("updated_at"))
    folder = STATIC_DIR / token
    folder.mkdir(parents=True, exist_ok=True)

    for old in folder.iterdir():  # refresh the media, keep a finished report PDF
        if old.suffix.lower() not in (".pdf",) and old.name != "report.html":
            old.unlink()

    base = f"{DOWNLOAD_BASE_URL}/app/static/reports/{token}"
    links = {"images": None, "videos": None, "video_count": len(saved["videos"])}

    if saved["photos"] or any(d.get("is_image") for d in saved["documents"]):
        name = zip_filename(reg, "images")
        (folder / name).write_bytes(_zip_photos(saved["photos"], saved["documents"]))
        links["images"] = f"{base}/{name}"

    videos = saved["videos"]

    if len(videos) == 1:  # one video: the link opens the video file itself
        name = _safe(videos[0]["name"])
        (folder / name).write_bytes(videos[0]["bytes"])
        links["videos"] = f"{base}/{name}"

    elif videos:  # several videos: a small page that plays them one below another
        blocks = []
        for i, v in enumerate(videos, 1):
            name = f"{i:02d}_{_safe(v['name'])}"
            (folder / name).write_bytes(v["bytes"])
            blocks.append(
                f'<h3>{esc(v["name"])}</h3>'
                f'<video controls preload="metadata" src="{name}"></video>'
                f'<p><a href="{name}" download>Download this video</a></p>'
            )
        page = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Inspection videos - {esc(reg)}</title>"
            "<style>body{font-family:Arial,sans-serif;max-width:900px;margin:24px auto;"
            "padding:0 16px;color:#1e293b}video{width:100%;background:#000;border-radius:8px}"
            "h3{margin:24px 0 8px}</style></head><body>"
            f"<h2>Inspection Videos - {esc(reg)}</h2>" + "".join(blocks) + "</body></html>"
        )
        (folder / "videos.html").write_text(page, encoding="utf-8")
        links["videos"] = f"{base}/videos.html"

    return links


def document_tiles(documents, limit=12):
    """[(jpeg, width_mm, height_mm, label)] for document images and PDF pages."""
    tiles = []
    for d in documents:
        kind = d.get("doc_type") if d.get("doc_type") not in (None, "", "Select Type") else "Document"
        try:
            if d.get("is_image"):
                tiles.append((fit_image(d["bytes"]), 56, 42, kind))
            elif pymupdf and str(d["name"]).lower().endswith(".pdf"):
                with pymupdf.open(stream=d["bytes"], filetype="pdf") as pdf:
                    for number, page in enumerate(pdf, 1):
                        if number > 3:
                            break
                        pix = page.get_pixmap(dpi=100)
                        tiles.append((
                            fit_image(pix.tobytes("png"), ratio=3 / 4, width=600),
                            42, 56, f"{kind} - page {number}",
                        ))
        except Exception:
            continue
        if len(tiles) >= limit:
            break
    return tiles[:limit]


# =========================================================
# SMALL LAYOUT HELPERS
# =========================================================

def S(name, **k):
    return ParagraphStyle(
        name, fontName=k.pop("f", "Helvetica"), textColor=k.pop("c", INK), **k
    )


TX = S("tx", fontSize=8.6, leading=11.5)
LBL = S("lbl", fontSize=7, leading=9, c=MUTED)
VAL = S("val", fontSize=9, leading=11.5, f="Helvetica-Bold")
SEC = S("sec", fontSize=13, leading=16, f="Helvetica-Bold", c=NAVY)
NUM = S("num", fontSize=9, leading=16, f="Helvetica-Bold", c=GOLD)
SMALL = S("small", fontSize=7.4, leading=10, c=MUTED)


def esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def hexc(c):
    return "#%02x%02x%02x" % tuple(int(x * 255) for x in c.rgb())


def score_color(s):
    return GREEN if s >= 8 else AMBER if s >= 5 else RED


def section(num, title):
    t = Table([[Paragraph(f"{num:02d}", NUM), Paragraph(title, SEC)]],
              colWidths=[9 * mm, 171 * mm])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, NAVY),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
    ]))
    return [t, Spacer(1, 3 * mm)]


def kv_grid(rows, cols=3):
    cells, row = [], []
    for k, v in rows:
        row.append([Paragraph(esc(k).upper(), LBL), Paragraph(esc(v), VAL)])
        if len(row) == cols:
            cells.append(row)
            row = []
    if row:
        cells.append(row + [""] * (cols - len(row)))
    t = Table(cells, colWidths=[180 * mm / cols] * cols)
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, LINE),
    ]))
    return t


def finding_block(title, items, score):
    col = score_color(score) if score is not None else NAVY
    right = (
        f'<font color="{hexc(col)}"><b>{score:g}</b></font>'
        f'<font color="#64748b"> / 10</font>' if score is not None else ""
    )
    head = Table([[
        Paragraph(esc(title), S("h", fontSize=10.5, leading=13, f="Helvetica-Bold", c=NAVY)),
        Paragraph(right, S("sc", fontSize=11, leading=13, alignment=2)),
    ]], colWidths=[140 * mm, 40 * mm])
    head.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), SOFT),
        ("LINEBEFORE", (0, 0), (0, 0), 3, col),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (0, 0), 8), ("RIGHTPADDING", (-1, 0), (-1, 0), 8),
    ]))

    cells, row = [], []
    for field, value in items:
        low = value.lower()
        dot = RED if low in MAJOR else AMBER if low in MINOR else GREEN
        row.append(Paragraph(
            f'<font color="{hexc(dot)}">&bull;</font>&nbsp;'
            f'<font color="#64748b">{esc(field)}</font><br/><b>{esc(value)}</b>',
            S("c", fontSize=8.2, leading=10.5),
        ))
        if len(row) == 3:
            cells.append(row)
            row = []
    if row:
        cells.append(row + [""] * (3 - len(row)))

    body = Table(cells, colWidths=[60 * mm] * 3)
    body.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE),
    ]))
    return [head, body, Spacer(1, 5 * mm)]


# =========================================================
# BUILDING THE REPORT
# =========================================================

def _parse_time(text):
    try:
        return datetime.strptime(text, "%d-%m-%Y %I:%M %p")
    except (TypeError, ValueError):
        return None


def build_report(case_key, vehicle=None):
    """Return the finished report as PDF bytes. Only for Approved cases."""

    saved = db.load_case(case_key)

    if saved is None or saved["status"] != "Approved":
        raise ValueError("A report is available only after the vehicle is approved.")

    case = Case(case_key, saved, vehicle)
    g = case.get

    approved_at = _parse_time(saved.get("updated_at")) or datetime.now()
    cert = hashlib.sha1(
        f"{case_key}|{saved.get('updated_at')}".encode()
    ).hexdigest()[:10]

    reg = g("Basic Vehicle Detail", "Reg. No") or case_key.split("::")[-1]
    make = g("Basic Vehicle Detail", "Make")
    model = g("Basic Vehicle Detail", "Model")
    version = g("Basic Vehicle Detail", "Version")
    fuel = g("Basic Vehicle Detail", "Fuel Type")
    title = " ".join(x for x in (make, model) if x) or "Vehicle Inspection"
    subtitle = " ".join(x for x in (version, fuel) if x)

    areas, overall, n_points = compute_scores(case)
    issues = concerns(case)

    stated = g("Recommendation", "Overall Condition")
    if overall is None:
        verdict, vcol = (stated.upper() + " CONDITION" if stated else "INSPECTED"), NAVY
    else:
        word = stated or ("Good" if overall >= 8 else "Average" if overall >= 6 else "Poor")
        verdict = f"{word.upper()} CONDITION"
        vcol = GREEN if word == "Good" else AMBER if word == "Average" else RED
    headline = {
        "GOOD CONDITION": "Overall condition is rated Good.",
        "AVERAGE CONDITION": "Overall condition is rated Average.",
    }.get(verdict, "Inspection completed.")

    # ---- summary text ----
    parts = [f"This vehicle was physically inspected across {len(areas)} areas "
             f"and {n_points} scored checkpoints."] if areas else []
    if areas:
        low = min(areas, key=lambda a: a[1])
        high = max(areas, key=lambda a: a[1])
        if low[1] < 7:
            parts.append(f"{low[0]} needs attention ({low[1]:g}/10).")
        parts.append(f"Strongest area: {high[0]} ({high[1]:g}/10).")
    summary = " ".join(parts) or "Please see the detailed findings in this report."

    # ---- strengths / attention ----
    strengths = []
    if g("Documentation", "RC Available") == "Original":
        strengths.append("Original RC available")
    if g("Basic Vehicle Detail", "No of Owners") == "First":
        strengths.append("Single (first) owner")
    if stated == "Good":
        strengths.append("Inspector rates the overall condition as Good")
    if "Recommendation_Accidental/Structural damage" in case.form and not case.form.get(
        "Recommendation_Accidental/Structural damage"
    ):
        strengths.append("No accidental or structural damage reported")
    scored = [v for c in FINDING_CATEGORIES for _, v in case.category_items(c)
              if v.lower() in POINTS]
    if scored:
        good = sum(1 for v in scored if POINTS[v.lower()] >= 0.99)
        strengths.append(f"{good} of {len(scored)} inspected points are in good order")
    strengths = strengths[:4] or ["Inspection completed and approved"]

    attention = [f"{f}: {v}" for f, v in issues[:5]]
    if len(issues) > 5:
        attention.append(f"+ {len(issues) - 5} more points listed in the findings")
    if g("Recommendation", "Accidental/Structural damage") == "Yes":
        attention.insert(0, "Accidental / structural damage reported")
    for label, value, state in compliance_rows(case):
        if state == "action" and len(attention) < 6:
            attention.append(f"{label}: {value}")
    attention = attention[:6] or ["No major concerns were recorded"]

    # ---- facts strip ----
    mfg = g("Basic Vehicle Detail", "Manufacturing Date")
    try:
        mfg = datetime.strptime(mfg, "%d-%m-%Y").strftime("%b %Y")
    except ValueError:
        pass
    odo = g("Basic Vehicle Detail", "Odometer Reading")
    facts = [
        ("MANUFACTURED", mfg or "—"),
        ("OWNERS", g("Basic Vehicle Detail", "No of Owners") or "—"),
        ("ODOMETER", f"{int(odo):,} km" if odo.isdigit() else "—"),
        ("FUEL", fuel or "—"),
        ("TRANSMISSION", g("Basic Vehicle Detail", "Transmission") or "—"),
    ]

    # ---- photos ----
    photos = saved["photos"][:24]
    cover_photo = pick_cover(saved["photos"])   # not cut to 24: the profile photo is always found
    links = publish_media(case_key, saved, reg)

    site = g("Recommendation", "Yard Location/Inspection Site") or case.vehicle.get("city", "")
    verify_text = (
        f"{VERIFY_URL}/{cert}" if VERIFY_URL
        else f"Inspection Certificate {cert} | {reg} | Approved {approved_at:%d-%m-%Y}"
    )

    # ---------------- cover page painter ----------------
    def cover(c, doc):
        c.saveState()
        T = lambda y: H - y * mm

        c.setFillColor(NAVY); c.rect(0, T(78), W, 78 * mm, fill=1, stroke=0)
        c.setFillColor(NAVY2); c.circle(W - 20 * mm, T(10), 60 * mm, fill=1, stroke=0)
        c.setFillColor(NAVY); c.rect(0, T(78), W, 0.1, fill=1, stroke=0)
        c.setFillColor(GOLD); c.rect(0, T(78), W, 1.4 * mm, fill=1, stroke=0)

        if LOGO_PATH.is_file():
            c.drawImage(ImageReader(str(LOGO_PATH)), 15 * mm, T(24), height=11 * mm,
                        width=40 * mm, preserveAspectRatio=True, mask="auto", anchor="sw")
        else:
            c.setFillColor(GOLD); c.setFont("Helvetica-Bold", 8.5)
            c.drawString(15 * mm, T(16), f"{BRAND}   |   I N S P E C T I O N   C E R T I F I C A T E")

        c.setFillColor(colors.white)
        size = 18 if len(title) <= 28 else 14
        c.setFont("Helvetica-Bold", size); c.drawString(15 * mm, T(36), title[:44])
        c.setFont("Helvetica", 11.5); c.setFillColor(colors.HexColor("#b8c7de"))
        c.drawString(15 * mm, T(43.5), subtitle[:60])

        c.setFillColor(colors.white); c.roundRect(15 * mm, T(61), 52 * mm, 11 * mm, 2.2 * mm, fill=1, stroke=0)
        c.setStrokeColor(NAVY); c.setLineWidth(0.8); c.roundRect(16 * mm, T(60), 50 * mm, 9 * mm, 1.6 * mm, fill=0, stroke=1)
        c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 14); c.drawCentredString(41 * mm, T(57.2), reg[:16])

        c.setFillColor(colors.HexColor("#b8c7de")); c.setFont("Helvetica", 8.5)
        line = f"Approved on {approved_at:%d %b %Y}" + (f"  |  {site}" if site else "")
        c.drawString(15 * mm, T(67), line[:80])
        c.drawString(15 * mm, T(73), f"Certificate No. {cert}")

        if cover_photo:
            px, pw, ph = W - 15 * mm - 62 * mm, 62 * mm, 41 * mm
            c.setFillColor(GOLD); c.roundRect(px - 1.2 * mm, T(18 + 41) - 1.2 * mm, pw + 2.4 * mm, ph + 2.4 * mm, 3.2 * mm, fill=1, stroke=0)
            c.saveState(); p = c.beginPath(); p.roundRect(px, T(18 + 41), pw, ph, 2.4 * mm)
            c.clipPath(p, stroke=0, fill=0)
            c.drawImage(ImageReader(fit_image(cover_photo["image_bytes"], 62 / 41, 900, crop=True)),
                        px, T(18 + 41), pw, ph)
            c.restoreState()

        # score card
        c.setFillColor(colors.HexColor("#d9e0ea")); c.roundRect(15 * mm + 0.6, T(128) - 0.6, 180 * mm, 52 * mm, 4 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white); c.setStrokeColor(LINE); c.roundRect(15 * mm, T(128), 180 * mm, 52 * mm, 4 * mm, fill=1, stroke=1)
        cx, cy, r = 45 * mm, T(102), 17 * mm
        c.setLineWidth(4 * mm); c.setLineCap(1)
        c.setStrokeColor(colors.HexColor("#e8edf4")); c.circle(cx, cy, r, stroke=1, fill=0)
        if overall is not None:
            c.setStrokeColor(score_color(overall))
            c.arc(cx - r, cy - r, cx + r, cy + r, 90, -359.9 * overall / 10)
            c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 28); c.drawCentredString(cx, cy - 3 * mm, f"{overall:.1f}")
            c.setFillColor(MUTED); c.setFont("Helvetica", 8.5); c.drawCentredString(cx, cy - 9 * mm, "out of 10")
        else:
            c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 18); c.drawCentredString(cx, cy - 2 * mm, "N/A")

        c.setFillColor(vcol); c.roundRect(75 * mm, T(88), 42 * mm, 8 * mm, 4 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white); c.setFont("Helvetica-Bold", 9.5); c.drawCentredString(96 * mm, T(85.3), verdict)
        c.setFillColor(INK); c.setFont("Helvetica-Bold", 12.5); c.drawString(75 * mm, T(99), headline)
        txt = Paragraph(esc(summary), S("cv", fontSize=8.8, leading=12.3, c=MUTED))
        _, h = txt.wrap(84 * mm, 30 * mm); txt.drawOn(c, 75 * mm, T(103) - h)

        q = qr.QrCodeWidget(verify_text); bb = q.getBounds()
        w_, h_ = bb[2] - bb[0], bb[3] - bb[1]
        d = Drawing(24 * mm, 24 * mm, transform=[24 * mm / w_, 0, 0, 24 * mm / h_, 0, 0]); d.add(q)
        renderPDF.draw(d, c, 166 * mm, T(113))
        c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 6.6); c.drawCentredString(178 * mm, T(116.5), "SCAN TO VERIFY")

        # small icon buttons under the QR: images (ZIP) and videos (opens in a new tab)
        def icon_button(x, link, draw_glyph):
            top, bw, bh = T(118.6), 11 * mm, 7 * mm
            c.setFillColor(NAVY); c.roundRect(x, top - bh, bw, bh, 1.6 * mm, fill=1, stroke=0)
            c.setFillColor(colors.white); c.setStrokeColor(colors.white)
            draw_glyph(x + bw / 2, top - bh / 2)
            c.linkURL(link, (x, top - bh, x + bw, top), relative=0)

        def camera(cx, cy):
            c.roundRect(cx - 2.6 * mm, cy - 1.6 * mm, 5.2 * mm, 3.4 * mm, 0.6 * mm, fill=1, stroke=0)
            c.rect(cx - 1.1 * mm, cy + 1.5 * mm, 2.2 * mm, 0.8 * mm, fill=1, stroke=0)
            c.setFillColor(NAVY); c.circle(cx, cy + 0.1 * mm, 1.05 * mm, fill=1, stroke=0)
            c.setFillColor(colors.white); c.circle(cx, cy + 0.1 * mm, 0.5 * mm, fill=1, stroke=0)

        def play(cx, cy):
            p = c.beginPath()
            p.moveTo(cx - 1.5 * mm, cy - 2 * mm); p.lineTo(cx - 1.5 * mm, cy + 2 * mm); p.lineTo(cx + 2.2 * mm, cy)
            p.close(); c.drawPath(p, fill=1, stroke=0)

        if links.get("images"):
            icon_button(166 * mm, links["images"], camera)
        if links.get("videos"):
            icon_button(179 * mm, links["videos"], play)

        tw = 180 * mm / 5
        for i, (k, v) in enumerate(facts):
            x = 15 * mm + i * tw
            c.setFillColor(SOFT); c.roundRect(x + 1 * mm, T(150), tw - 2 * mm, 16 * mm, 2 * mm, fill=1, stroke=0)
            c.setFillColor(MUTED); c.setFont("Helvetica", 6.5); c.drawCentredString(x + tw / 2, T(139.2), k)
            c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 10.5); c.drawCentredString(x + tw / 2, T(145.6), v[:16])

        c.setFillColor(GOLD); c.setFont("Helvetica-Bold", 9); c.drawString(15 * mm, T(160), "01")
        c.setFillColor(NAVY); c.setFont("Helvetica-Bold", 13); c.drawString(24 * mm, T(160), "Condition at a Glance")
        c.setStrokeColor(NAVY); c.setLineWidth(1.2); c.line(15 * mm, T(163), 195 * mm, T(163))
        for i, (name, s) in enumerate(areas[:8]):
            x = 15 * mm + (i % 2) * 92 * mm
            y = T(172 + (i // 2) * 11)
            c.setFillColor(INK); c.setFont("Helvetica", 8.8); c.drawString(x, y + 1.4 * mm, name)
            c.setFillColor(score_color(s)); c.setFont("Helvetica-Bold", 9.5); c.drawRightString(x + 88 * mm, y + 1.4 * mm, f"{s:g}/10")
            c.setFillColor(colors.HexColor("#e8edf4")); c.roundRect(x, y - 1.6 * mm, 88 * mm, 2 * mm, 1 * mm, fill=1, stroke=0)
            c.setFillColor(score_color(s)); c.roundRect(x, y - 1.6 * mm, max(88 * mm * s / 10, 1.5 * mm), 2 * mm, 1 * mm, fill=1, stroke=0)

        def box(x, heading, items, col):
            y0, h = T(270), 50 * mm
            c.setFillColor(SOFT); c.roundRect(x, y0, 88 * mm, h, 3 * mm, fill=1, stroke=0)
            c.setFillColor(col); c.roundRect(x, y0 + h - 1.4 * mm, 88 * mm, 1.4 * mm, 0.7 * mm, fill=1, stroke=0)
            c.setFont("Helvetica-Bold", 10); c.drawString(x + 5 * mm, y0 + h - 8 * mm, heading)
            yy = y0 + h - 15 * mm
            for it in items:
                if yy < y0 + 3 * mm:
                    break
                c.setFillColor(col); c.circle(x + 6 * mm, yy + 1 * mm, 1.1 * mm, fill=1, stroke=0)
                p = Paragraph(esc(it), S("b", fontSize=8.5, leading=11.2))
                _, hh = p.wrap(76 * mm, 20 * mm); p.drawOn(c, x + 10 * mm, yy + 3.2 * mm - hh)
                yy -= hh + 3.1 * mm

        box(15 * mm, "Key Strengths", strengths, GREEN)
        box(107 * mm, "Needs Attention", attention, AMBER)

        c.setFillColor(MUTED); c.setFont("Helvetica", 7)
        c.drawString(15 * mm, 11 * mm, f"Vehicle Inspection Report  |  {reg}  |  Certificate {cert}")
        c.drawRightString(195 * mm, 11 * mm, "Page 1")
        c.restoreState()

    def later(c, doc):
        c.saveState()
        c.setFillColor(NAVY); c.rect(0, H - 14 * mm, W, 14 * mm, fill=1, stroke=0)
        c.setFillColor(GOLD); c.rect(0, H - 14 * mm, W, 0.8 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white); c.setFont("Helvetica-Bold", 9); c.drawString(15 * mm, H - 9 * mm, "VEHICLE INSPECTION REPORT")
        c.setFont("Helvetica", 8.5); c.drawRightString(195 * mm, H - 9 * mm, f"{title[:40]}  |  {reg}")
        c.setStrokeColor(LINE); c.line(15 * mm, 15 * mm, 195 * mm, 15 * mm)
        c.setFillColor(MUTED); c.setFont("Helvetica", 7)
        c.drawString(15 * mm, 10.5 * mm, f"Certificate No. {cert}  |  Approved {approved_at:%d %b %Y}")
        c.drawRightString(195 * mm, 10.5 * mm, f"Page {doc.page}")
        c.restoreState()

    # ---------------- story (pages 2+) ----------------
    story = [NextPageTemplate("body"), PageBreak()]
    n = 2

    # vehicle details
    skip = {"Reg. No"}
    rows = [(f, v) for f, v in case.category_items("Basic Vehicle Detail") if f not in skip]
    rows += [(f, v) for f, v in case.category_items("Documentation")
             if f in ("Chassis Number", "Engine Number")]
    rows.insert(0, ("Registration No.", reg))
    for key, label in (("dealer", "Dealer"), ("city", "City")):
        if case.vehicle.get(key):
            rows.append((label, case.vehicle[key]))
    client = g("Recommendation", "Client Name")
    customer = g("Recommendation", "Customer Name")
    if client:
        rows.append(("Client", client))
    if customer:
        rows.append(("Customer", customer))
    story += section(n, "Vehicle & Registration Details") + [kv_grid(rows), Spacer(1, 7 * mm)]
    n += 1

    # documents & compliance
    comp = compliance_rows(case)
    if comp:
        data = []
        for label, value, state in comp:
            col = GREEN if state == "ok" else RED if state == "action" else NAVY
            tag = {"ok": "OK", "action": "ACTION", "note": "NOTE"}[state]
            data.append([
                Paragraph(esc(label), TX),
                Paragraph(f'<font color="{hexc(col)}"><b>{esc(value)}</b></font>', TX),
                Paragraph(f'<font color="{hexc(col)}"><b>{tag}</b></font>', S("r", fontSize=7.5, alignment=2)),
            ])
        t = Table(data, colWidths=[70 * mm, 92 * mm, 18 * mm])
        t.setStyle(TableStyle([
            ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.white, SOFT]),
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (0, -1), 8), ("RIGHTPADDING", (-1, 0), (-1, -1), 8),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE),
        ]))
        story += section(n, "Documents & Compliance") + [t, Spacer(1, 7 * mm)]
        n += 1

    # inspector's remarks
    remark_text = " ".join(
        x for x in (g("Recommendation", "Comments"), g("Recommendation", "Other Details")) if x
    )
    if remark_text:
        rem = Table(
            [[Paragraph("<b>INSPECTOR'S REMARKS</b>", S("rh", fontSize=7.5, c=GOLD))],
             [Paragraph(esc(remark_text), S("rt", fontSize=10, leading=14.5, c=colors.white))]],
            colWidths=[180 * mm],
        )
        rem.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), NAVY),
            ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
            ("TOPPADDING", (0, 0), (-1, 0), 10), ("BOTTOMPADDING", (0, -1), (-1, -1), 12),
        ]))
        story += [rem, Spacer(1, 8 * mm)]

    # detailed findings
    area_score = {}
    for name, cats in AREAS:
        for c_ in cats:
            area_score[c_] = dict(areas).get(name)
    first = True
    head = section(n, "Detailed Inspection Findings") + [
        Paragraph('<font color="#16a34a">&bull;</font> Satisfactory &nbsp;&nbsp; '
                  '<font color="#d97706">&bull;</font> Minor concern &nbsp;&nbsp; '
                  '<font color="#dc2626">&bull;</font> Needs attention', SMALL),
        Spacer(1, 3 * mm)]
    wrote_findings = False
    for category in FINDING_CATEGORIES:
        items = case.category_items(category)
        if not items:
            continue
        label = category.replace("- ", " - ").replace("Interiors Non-Electricals", "Interior - Non-Electricals")
        block = finding_block(label, items, area_score.get(category))
        story += [KeepTogether((head if first else []) + block)]
        first = False
        wrote_findings = True
    if wrote_findings:
        n += 1

    # document images (RC, insurance ... photos and the pages of PDF files)
    doc_tiles = document_tiles(saved["documents"])

    # photo gallery
    if photos or doc_tiles:
        story += [PageBreak()] + section(n, "Photo Gallery")
        n += 1
        cap = lambda s_: Paragraph(esc(s_), S("cap", fontSize=7.8, leading=10, c=MUTED, alignment=1))

        def tile_grid(tiles):
            rows_ = [tiles[i:i + 3] for i in range(0, len(tiles), 3)]
            rows_[-1] += [""] * (3 - len(rows_[-1]))
            grid = Table(rows_, colWidths=[60 * mm] * 3)
            grid.setStyle(TableStyle([
                ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (-1, -1), 2), ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]))
            return grid

        if photos:
            cells = []
            for p in photos:
                tag = p.get("tag") if p.get("tag") not in (None, "", "Select Part") else "Photo"
                cells.append([RLImage(fit_image(p["image_bytes"]), width=56 * mm, height=42 * mm), cap(tag)])
            story += [tile_grid(cells), Spacer(1, 4 * mm)]

        if doc_tiles:
            cells = [[RLImage(img, width=w_ * mm, height=h_ * mm), cap(label)]
                     for img, w_, h_, label in doc_tiles]
            story += [Paragraph("<b>Documents</b>", S("dh", fontSize=11, leading=14, c=NAVY)),
                      Spacer(1, 2 * mm), tile_grid(cells), Spacer(1, 4 * mm)]

    # Vahan details (own page, only when filled in)
    vahan = [(f, str(case.form.get(f"vahan_{f}") or "").strip()) for f in VAHAN_FIELDS]
    vahan = [(f, v) for f, v in vahan if v]
    if vahan:
        story += [PageBreak()] + section(n, "Vahan Details") + [kv_grid(vahan, cols=2), Spacer(1, 4 * mm),
            Paragraph("Registration details as available from the Vahan (Government of India) records"
                      + (f", fetched on {esc(case.form.get('vahan__fetched_at'))}." if case.form.get("vahan__fetched_at") else " at the time of inspection."), SMALL)]
        n += 1

    # Refurbishment cost (own page, only when applicable)
    def money(x):
        try:
            return int(float(x or 0))
        except (TypeError, ValueError):
            return 0

    items = [i for i in (case.form.get("refurb_items") or []) if str(i.get("Particular", "")).strip()]
    key_cost = money(case.form.get("refurb_key_cost"))
    rc_cost = money(case.form.get("refurb_rc_cost"))
    other = sum(money(i.get("Estimated Cost")) for i in items)
    total = key_cost + rc_cost + other

    if total > 0 or items:
        story += [PageBreak()] + section(n, "Estimated Refurbishment Cost")
        n += 1
        tiles = Table(
            [[Paragraph(x, LBL) for x in ("NEW DUPLICATE KEY", "NEW DUPLICATE RC", "OTHER REFURB", "OVERALL TOTAL")],
             [Paragraph(f"Rs. {v:,}", S("e", fontSize=14, leading=17, f="Helvetica-Bold", c=NAVY))
              for v in (key_cost, rc_cost, other, total)]],
            colWidths=[45 * mm] * 4)
        tiles.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), SOFT),
            ("BACKGROUND", (3, 0), (3, -1), colors.HexColor("#fff7e0")),
            ("TOPPADDING", (0, 0), (-1, 0), 8), ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("LINEAFTER", (0, 0), (-2, -1), 0.5, LINE),
        ]))
        story += [tiles, Spacer(1, 6 * mm)]

        rows_ = [[Paragraph("<b>#</b>", TX), Paragraph("<b>Particular</b>", TX),
                  Paragraph("<b>Estimated Cost</b>", S("rh2", fontSize=8.6, alignment=2))]]
        for i, it in enumerate(items, 1):
            rows_.append([Paragraph(str(i), TX), Paragraph(esc(it["Particular"]), TX),
                          Paragraph(f"Rs. {money(it.get('Estimated Cost')):,}", S("rc", fontSize=8.6, alignment=2))])
        if key_cost:
            rows_.append(["", Paragraph("New Duplicate Key", TX), Paragraph(f"Rs. {key_cost:,}", S("rc2", fontSize=8.6, alignment=2))])
        if rc_cost:
            rows_.append(["", Paragraph("New Duplicate RC", TX), Paragraph(f"Rs. {rc_cost:,}", S("rc3", fontSize=8.6, alignment=2))])
        rows_.append(["", Paragraph("<b>Grand Total</b>", TX), Paragraph(f"<b>Rs. {total:,}</b>", S("rc4", fontSize=9.5, alignment=2))])
        tbl = Table(rows_, colWidths=[12 * mm, 128 * mm, 40 * mm])
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), SOFT), ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE),
            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#fff7e0")),
            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (0, -1), 8), ("RIGHTPADDING", (-1, 0), (-1, -1), 8),
        ]))
        story += [tbl, Spacer(1, 3 * mm),
                  Paragraph("* Based on average market cost. Actual cost may vary by workshop and location.", SMALL)]
        comment = str(case.form.get("refurb_comment") or "").strip()
        if comment:
            story += [Spacer(1, 5 * mm), Paragraph(f"<b>Evaluator Comment:</b> {esc(comment)}", TX)]

    # disclaimer
    story += [KeepTogether([Table([[Paragraph(
        "<b>Disclaimer.</b> This report is compiled from the information provided, including title "
        "documents, make/model/variant, year, condition, odometer reading and an external examination "
        "of the vehicle and its components. It does not cover hidden defects or problems that cannot be "
        "identified by visual inspection. It reflects the observed condition of the vehicle on the date "
        f"of inspection; {BRAND.title()} neither guarantees nor accepts liability for its correctness or "
        "completeness. The odometer reading is as at the time of inspection and the actual reading may "
        "vary. To check the genuineness of this report, scan the QR code on the first page.",
        S("d", fontSize=7.4, leading=10.3, c=MUTED))]], colWidths=[180 * mm],
        style=TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.5, LINE), ("BACKGROUND", (0, 0), (-1, -1), SOFT),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ]))])]

    out = io.BytesIO()
    doc = BaseDocTemplate(out, pagesize=A4, title=f"Vehicle Inspection Report - {reg}", author=BRAND.title())
    doc.addPageTemplates([
        PageTemplate("cover", frames=[Frame(15 * mm, 15 * mm, 180 * mm, 1 * mm, id="f1")], onPage=cover),
        PageTemplate("body", frames=[Frame(15 * mm, 20 * mm, 180 * mm, H - 40 * mm, id="f2",
                                           leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
                     onPage=later),
    ])
    doc.build(story)
    return out.getvalue()


def report_filename(reg_no):
    safe = "".join(ch if ch.isalnum() else "_" for ch in str(reg_no))
    return f"Inspection_Report_{safe}.pdf"


# =========================================================
# ZIP DOWNLOADS (all images / all videos of a case)
# =========================================================

def _safe(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text)).strip("_") or "file"


def zip_filename(reg_no, kind):
    return f"{_safe(reg_no)}_{kind}.zip"


def _zip_photos(photos, documents=()):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for i, p in enumerate(photos, 1):
            tag = p.get("tag") if p.get("tag") not in (None, "", "Select Part") else "Photo"
            z.writestr(f"{i:02d}_{_safe(tag)}.jpg", p["image_bytes"])
        for i, d in enumerate(documents, 1):
            if d.get("is_image"):
                kind = d.get("doc_type") if d.get("doc_type") not in (None, "", "Select Type") else "Document"
                z.writestr(f"Documents/{i:02d}_{_safe(kind)}_{_safe(d['name'])}", d["bytes"])
    return out.getvalue()


def _zip_videos(videos):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for i, v in enumerate(videos, 1):
            z.writestr(f"{i:02d}_{_safe(v['name'])}", v["bytes"])
    return out.getvalue()