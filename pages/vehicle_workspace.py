import base64
import hashlib
import html
import io
import json
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from PIL import Image, ImageOps
from streamlit_cropper import st_cropper
from streamlit.errors import StreamlitAPIException

# Allow `import components` even if this page is started on its own.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from components import ai, auth, db, rules  # noqa: E402
from components import insights  # noqa: E402
from components.idle import idle_watch  # noqa: E402

try:
    from components import report  # client inspection report (needs reportlab)
    REPORT_ERROR = ""
except ImportError as error:  # the workspace still works without it
    report = None
    REPORT_ERROR = str(error)

try:
    from components import vahan  # RTO / Vahan lookup
except ImportError:
    vahan = None

try:
    import imagehash  # perceptual hashing, used for duplicate-photo detection
except ImportError:
    imagehash = None

try:
    import pymupdf  # PDF viewer / page tools (pip install PyMuPDF)
    HAS_PDF = True
except ImportError:  # the app still works, PDFs just become plain downloads
    pymupdf = None
    HAS_PDF = False


# =========================================================
# PAGE CONFIG
# =========================================================

st.set_page_config(
    page_title="Vehicle Inspection Workspace",
    page_icon="🚗",
    layout="wide",
    initial_sidebar_state="collapsed"
)

# All workspace styling lives in the shared style.css (rules are scoped to
# .st-key-ws_root so the portal is not affected).
CSS_FILE = Path(__file__).resolve().parent.parent / "style.css"

if CSS_FILE.is_file():
    st.markdown(
        f"<style>{CSS_FILE.read_text(encoding='utf-8')}</style>",
        unsafe_allow_html=True
    )
else:
    st.warning("style.css file not found.")


# =========================================================
# VEHICLE DETAILS FROM THE URL
#
# "Open QC" in the portal opens this page in a NEW browser tab and passes
# the selected vehicle as plain query parameters. A new tab is a new
# Streamlit session, so session state is NOT shared with the portal.
# =========================================================

def get_param(key, default=""):
    try:
        value = st.query_params.get(key, default)
        return value if value else default
    except Exception:
        return default


HAS_VEHICLE = bool(get_param("reg_no", ""))

reg_no = get_param("reg_no", "DL01AB1234")
vehicle_type = get_param("vehicle_type", "Car")
dealer = get_param("dealer", "ABC Motors")
ce_name = get_param("ce_name", "Rahul Sharma")
city = get_param("city", "Gurugram")
loan_no = get_param("loan_number", get_param("loan_no", "LN-2026-00125"))
product_type = get_param("product_type", "—")
request_date_text = get_param("request_date", "—")
business_type = get_param("business_type", "B2B-Repo")
qc_agent = get_param("qc_agent", "") or "Unassigned"
portal_status = get_param("qc_status", "")
CASE_KEY = f"{loan_no}::{reg_no}"
RULES = rules.load()   # set on the portal's Workspace Rules page

# ---- sign-in check: the link carries a signed token from the portal ----
_signed_in = auth.read_token(get_param("t", ""))

if not _signed_in:
    st.error(
        "Please sign in first. Open this page with the Open QC button in the "
        "QC Portal (your sign-in expires after 12 hours)."
    )
    st.stop()

current_user = _signed_in["name"]
current_role = _signed_in["role"]

_idle_minutes = int(RULES.get("idle_logout_minutes", 15))

if db.session_expired(_signed_in["username"], _idle_minutes):
    st.error("You were signed out because the portal was not used for a while. "
             "Close this tab and sign in again in the QC Portal.")
    st.stop()

db.touch_session(_signed_in["username"], current_user, create=False, idle_minutes=_idle_minutes)
idle_watch(_idle_minutes)   # keeps the sign-in alive (Monitoring page)

if current_role != "TPA" and st.session_state.get("opened_logged") != CASE_KEY:
    db.log_case_open(CASE_KEY, current_user)
    st.session_state["opened_logged"] = CASE_KEY

if current_role == "TPA":
    st.error("The QC workspace is not available for TPA accounts.")
    st.stop()

# An executive can open only a vehicle assigned to them (managers: any).
if not auth.is_manager(current_role) and HAS_VEHICLE:
    _owner = db.get_current_assignees().get(CASE_KEY)

    if _owner is None:
        _owner = qc_agent if qc_agent != "Unassigned" else ""

    if _owner != current_user:
        st.error(
            "This vehicle is not assigned to you. Go back to the QC Portal and "
            "use Assign to take it over first."
        )
        st.stop()


# =========================================================
# SESSION STATE
# =========================================================

INITIAL_STATUS = (
    portal_status if portal_status in ("Approved", "Hold", "Rejected")
    else "Not Started"
)

DEFAULT_STATE = {
    "qc_status": INITIAL_STATUS,
    "saved_at": "",
    "active_category": "Basic Vehicle Detail",
    "inspection_finished": False,
    "photo_items": [],
    "photo_uploader_nonce": 0,
    "videos": [],
    "video_uploader_nonce": 0,
    "documents": [],
    "document_uploader_nonce": 0,
    "form_store": {},
    "images_collapsed": False,
}

for key, value in DEFAULT_STATE.items():
    if key not in st.session_state:
        st.session_state[key] = value


# =========================================================
# VEHICLE PART TAGGING OPTIONS
# (existing detailed list kept; general views from the requirement added)
# =========================================================

from components.form_schema import (  # noqa: E402,F401
    DOCUMENT_TAGS, DOCUMENT_TYPES, LEGACY_TAGS, PHOTO_ONLY_TAGS, VEHICLE_PARTS,
)

AI_REPLACES_TAG_AT = 0.8      # the AI changes a tag that is already set only when this sure
# Extra image names added on the Workspace Rules page. A "photo" name keeps the image in
# Photos, a "document" name sends it to Documents, exactly like the built-in tags.
_BUILT_IN = set(VEHICLE_PARTS) | set(DOCUMENT_TYPES)
CUSTOM_PHOTO_TAGS = [t for t in RULES["custom_photo_tags"] if t not in _BUILT_IN]
CUSTOM_DOC_TAGS = [t for t in RULES["custom_doc_tags"] if t not in _BUILT_IN and t not in CUSTOM_PHOTO_TAGS]
BASE_DOCUMENT_TAGS = DOCUMENT_TAGS          # the AI only knows the built-in names
BASE_PHOTO_TAGS = PHOTO_ONLY_TAGS
DOCUMENT_TAGS = DOCUMENT_TAGS + CUSTOM_DOC_TAGS
PHOTO_ONLY_TAGS = PHOTO_ONLY_TAGS + CUSTOM_PHOTO_TAGS
PHOTO_CHOICES = VEHICLE_PARTS + DOCUMENT_TAGS + CUSTOM_PHOTO_TAGS   # photo dropdown (document names move it to Documents)
AI_PHOTO_TAGS = [p for p in BASE_PHOTO_TAGS if p != "Profile Photo"]   # the AI never picks Profile Photo


def mark_manual(photo_id):
    """The executive chose this tag himself: the AI will not change it."""
    st.session_state.setdefault("manual_tags", set()).add(photo_id)


def photo_choice_label(tag):
    return f"📄 {tag} (moves to Documents)" if tag in DOCUMENT_TAGS else tag


def doc_choice_label(tag):
    return f"📷 {tag} (moves to Photos)" if tag in PHOTO_ONLY_TAGS else tag


def missing_images():
    """Required image names (Workspace Rules) with no photo or document tagged for them."""
    ss = st.session_state
    tags = [ss.get(f"photo_tag_{p['id']}", p.get("tag", "Select Part")) for p in ss.photo_items]
    tags += [ss.get(f"doc_type_{d['id']}", "Select Type") for d in ss.documents]
    return ai.missing_views(tags, RULES["required_images"])


def doc_choices(document):
    """PDFs can only be document types; an image can also be given a vehicle part."""
    return DOCUMENT_TYPES + CUSTOM_DOC_TAGS + (PHOTO_ONLY_TAGS if document.get("is_image") else [])



# =========================================================
# IMAGE HELPERS
# =========================================================

def image_to_bytes(image):
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


def make_thumbnail(image):
    """Gallery thumbnail. Every thumbnail has the same 4:3 shape (the photo is
    centred on a light background) so all cards line up like a tidy grid."""
    thumb = image.convert("RGB").copy()
    thumb.thumbnail((300, 225))
    return ImageOps.pad(thumb, (300, 225), color="#f1f5f9")


# EXIF tag numbers for the few fields we care about (avoids depending on
# PIL.ExifTags.TAGS, which is a reverse lookup keyed by these same numbers).
_EXIF_DATETIME_ORIGINAL = 36867   # when the shutter was pressed
_EXIF_DATETIME          = 306    # file's own "last modified" tag
_EXIF_SOFTWARE          = 305    # editing/export tool, if any


def extract_photo_exif(raw_bytes):
    """Read capture time + editing-software hints from a photo's RAW upload
    bytes, before image_to_bytes() re-encodes (and strips EXIF from) it.

    Returns a JSON string like '{"captured_at": "2026-12-30T10:15:00",
    "software": "Adobe Photoshop 25.0"}', or None if the photo carries no
    EXIF at all (plain screenshots, WhatsApp-recompressed photos, PNGs...).
    A photo with no EXIF is never treated as suspicious on its own -- it's
    just excluded from the checks that need a timestamp or software tag.
    """
    try:
        exif = Image.open(io.BytesIO(raw_bytes)).getexif()
    except Exception:
        return None

    if not exif:
        return None

    # DateTimeOriginal lives in the "Exif" sub-IFD, not the main (0th) one that
    # getexif() reads by default -- it has to be fetched separately.
    try:
        from PIL import ExifTags
        exif_sub_ifd = exif.get_ifd(ExifTags.IFD.Exif)
    except Exception:
        exif_sub_ifd = {}

    raw_dt = exif_sub_ifd.get(_EXIF_DATETIME_ORIGINAL) or exif.get(_EXIF_DATETIME)
    captured_at = None
    if raw_dt:
        try:
            # EXIF datetimes look like "2026:12:30 10:15:00".
            captured_at = datetime.strptime(
                str(raw_dt).strip(), "%Y:%m:%d %H:%M:%S"
            ).isoformat()
        except ValueError:
            captured_at = None

    software = exif.get(_EXIF_SOFTWARE)
    software = str(software).strip() if software else None

    if not captured_at and not software:
        return None

    return json.dumps({"captured_at": captured_at, "software": software})


def ensure_image_fields(doc):
    """Give an image document the same fields a photo has (editor + thumbnail)."""
    if "image_bytes" not in doc:
        image = ImageOps.exif_transpose(
            Image.open(io.BytesIO(doc["bytes"]))
        ).convert("RGB")
        doc["image_bytes"] = image_to_bytes(image)
        doc["original_bytes"] = doc["image_bytes"]
        doc["thumb"] = make_thumbnail(image)
        doc.pop("thumb_uri", None)
        doc["bytes"] = doc["image_bytes"]
    return doc


def get_photo(photo_id):
    """Find the item the editor works on.

    Photos use their own id; image documents use "doc:<id>", so both kinds
    share the same editor popup, buttons and behaviour.
    """
    if str(photo_id).startswith("pdf:"):
        document_id = photo_id[4:]
        document = next(
            (d for d in st.session_state.documents
             if d["id"] == document_id and not d.get("is_image")),
            None
        )
        if document is None or not ensure_pdf_fields(document):
            return None
        return document

    if str(photo_id).startswith("doc:"):
        document_id = photo_id[4:]
        document = next(
            (d for d in st.session_state.documents
             if d["id"] == document_id and d.get("is_image")),
            None
        )
        return ensure_image_fields(document) if document else None

    return next(
        (photo for photo in st.session_state.photo_items
         if photo["id"] == photo_id),
        None
    )


def ai_document_readout(photo_id):
    """Every number the AI read off THIS exact photo/document -- chassis, engine,
    registration/VIN plate, odometer -- whatever applies to it, always shown with
    its best-effort reading. Flags it yellow if the AI itself wasn't fully sure
    (rust/glare/blur/angle) or if the form currently shows something different --
    so it can all be verified right inside the zoom popup, with no need to close
    it and open the form to check."""
    ai_results = st.session_state.get("ai_results", {})
    raw_id = photo_id[4:] if str(photo_id).startswith(("pdf:", "doc:")) else photo_id

    # a photo/document can move between the Photos and Documents tabs (sort_media()),
    # which changes which key form its AI result is stored under -- try every
    # reasonable form instead of assuming exactly one, so this never silently
    # goes blank just because of a prefix mismatch.
    result = None
    for key in (f"doc:{raw_id}", raw_id, photo_id):
        if key in ai_results:
            result = ai_results[key]
            break

    if not result:
        return None  # this photo/document hasn't been AI-checked at all -- show nothing

    is_document = "doc_type" in result
    unsure = set(result.get("unsure") or [])

    # a document (chassis/engine/VIN plate/RC...) reads these; a vehicle photo instead
    # reads its own number plate and, if visible, the odometer
    fields = (
        ("Chassis Number", "chassis", "Documentation_Chassis Number"),
        ("Engine Number", "engine", "Documentation_Engine Number"),
        ("Registration Number", "reg_no", "Basic Vehicle Detail_Reg. No"),
    ) if is_document else (
        ("Registration Number", "plate_text", "Basic Vehicle Detail_Reg. No"),
        ("Odometer Reading", "odometer", "Basic Vehicle Detail_Odometer Reading"),
    )

    normalize = lambda s: "".join(str(s).split()).upper()
    rows = []
    for label, result_key, field_key in fields:
        value = str(result.get(result_key) or "").strip()
        if not value or value == "0":
            continue
        current = st.session_state.get(field_key)
        # compare ignoring spaces/case -- different documents' OCR can format the
        # same number with or without a space and still be identical
        rows.append({
            "label": label,
            "value": value,
            "uncertain": result_key in unsure,
            "mismatch": bool(current) and normalize(current) != normalize(value),
            "current": current,
        })

    if rows:
        return {"rows": rows}

    # it WAS checked, but came back with no readable number of its own -- only worth
    # saying so for a document where we'd expect one (not every RC/Insurance/photo
    # that never had a chassis or engine number to read in the first place)
    if is_document and result.get("doc_type") in ("Chassis Number", "Engine Number", "VIN Plate"):
        return {"unreadable": True}

    return None


def render_ai_readout(photo_id):
    """Small banner above the image: every number the AI read off this photo/document."""
    info = ai_document_readout(photo_id)
    if not info:
        return

    if info.get("unreadable"):
        st.markdown(
            '<div class="editor-readout">'
            '<span class="editor-readout-warn">'
            "⚠ The AI could not read a number off this photo"
            "</span></div>",
            unsafe_allow_html=True
        )
        return

    parts = []
    for row in info["rows"]:
        parts.append(
            '<span class="editor-readout-item">'
            f'<span class="editor-readout-label">{html.escape(row["label"])}</span>'
            f'<span class="editor-readout-value">{html.escape(row["value"])}</span>'
            '</span>'
        )
        # a mismatch against the form takes priority to show over a plain "not fully
        # sure" note -- both are real, but showing one yellow line at a time reads cleaner
        if row["mismatch"]:
            parts.append(
                '<span class="editor-readout-warn">⚠ Form currently shows "'
                f'{html.escape(str(row["current"]))}"</span>'
            )
        elif row["uncertain"]:
            parts.append(
                '<span class="editor-readout-warn">⚠ AI is not fully sure -- verify by eye</span>'
            )

    st.markdown(
        '<div class="editor-readout">' + "".join(parts) + '</div>',
        unsafe_allow_html=True
    )


def update_photo_image(photo, image):
    photo["image_bytes"] = image_to_bytes(image)
    photo["thumb"] = make_thumbnail(image)
    photo.pop("thumb_uri", None)

    if "bytes" in photo:          # image documents: keep the saved copy in sync
        photo["bytes"] = photo["image_bytes"]


def thumb_css(kind, item):
    """CSS rule that paints the thumbnail onto its (button) card.

    The picture is a CSS background, so it always scales with the card:
    narrow the panel and it shrinks, widen it and it returns to full size.
    """
    if "thumb_uri" not in item:
        buffer = io.BytesIO()
        item["thumb"].save(buffer, format="JPEG", quality=72)
        item["thumb_uri"] = (
            "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
        )

    return (
        f'.st-key-thumb_{kind}_{item["id"]} button'
        f'{{background-image:url("{item["thumb_uri"]}") !important;}}'
    )


def thumb_button(kind, item, editor_id):
    """Clickable thumbnail card -> opens the editor popup."""
    st.button(
        "\u200b",
        key=f"thumb_{kind}_{item['id']}",
        on_click=open_editor,
        args=(editor_id,),
        width="stretch"
    )


def rerun_panel():
    """Rerun only the editor panel; fall back to a full rerun if needed."""
    try:
        st.rerun(scope="fragment")
    except StreamlitAPIException:
        st.rerun()


def open_editor(editor_id):
    st.session_state["editor_photo_id"] = editor_id


def reset_editor_view(editor_id):
    """Forget zoom / crop mode / page so the item reopens in its default view.
    Real edits (rotate, crop, deleted pages) are already stored in the file."""
    ss = st.session_state

    for prefix in ("zoom_", "crop_mode_", "pdf_page_", "pdf_msg_", "pdf_del_", "pdf_box_"):
        ss.pop(f"{prefix}{editor_id}", None)


def close_editor():
    ss = st.session_state

    if ss.get("editor_photo_id"):
        reset_editor_view(ss["editor_photo_id"])

    ss["editor_photo_id"] = None
    persist_media()


# =========================================================
# IMAGE EDITOR (centred panel over a dark backdrop, see style.css)
#
# Layout: a narrow icon toolbar on the left corner, and ALL the remaining
# space is the image. Clicking the backdrop, the X icon or the tick icon
# closes it. Icon buttons rerun only this fragment, so the panel stays open.
# =========================================================

def image_to_data_uri(image, max_side=1800):
    preview = image.convert("RGB").copy()
    preview.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    preview.save(buffer, format="JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


# =========================================================
# PDF HELPERS (PyMuPDF)
# =========================================================

def pdf_page_image(data, page_index, max_side=1600, fit_width=None):
    """Render one PDF page as a PIL image (fit_width = target width in pixels)."""
    document = pymupdf.open(stream=data, filetype="pdf")

    try:
        page = document[page_index]

        if fit_width:
            scale = min(4.0, fit_width / page.rect.width)
        else:
            scale = min(3.0, max_side / max(page.rect.width, page.rect.height))

        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        return Image.open(io.BytesIO(pixmap.tobytes("jpeg", jpg_quality=88))).convert("RGB")
    finally:
        document.close()


def refresh_pdf(doc):
    """Recompute page count and the first-page thumbnail after any change."""
    document = pymupdf.open(stream=doc["bytes"], filetype="pdf")
    doc["page_count"] = document.page_count
    document.close()
    doc["thumb"] = make_thumbnail(pdf_page_image(doc["bytes"], 0, 600))
    doc.pop("thumb_uri", None)


def ensure_pdf_fields(doc):
    """True when the PDF can be viewed; adds thumbnail / page count once."""
    if not HAS_PDF:
        return False

    if doc.get("pdf_ok") is False:
        return False

    if "thumb" not in doc:
        try:
            doc["original_bytes"] = doc["bytes"]
            refresh_pdf(doc)
            doc["pdf_ok"] = True
        except Exception:
            doc["pdf_ok"] = False
            return False

    return True


def pdf_modify(doc, change):
    """Apply change(pymupdf_document) and store the new PDF bytes."""
    document = pymupdf.open(stream=doc["bytes"], filetype="pdf")

    try:
        change(document)
        doc["bytes"] = document.tobytes(garbage=3, deflate=True)
    finally:
        document.close()

    refresh_pdf(doc)


def parse_page_numbers(text, page_count):
    """'1,3-4' -> ([0, 2, 3], '').  Returns (zero-based pages, error)."""
    pages = set()

    for part in re.split(r"[,\s]+", str(text).strip()):

        if not part:
            continue

        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)

        if not match:
            return [], f"'{part}' is not a valid page number or range."

        first = int(match.group(1))
        last = int(match.group(2) or first)

        if first < 1 or last < first or last > page_count:
            return [], f"Pages must be between 1 and {page_count} (you typed {part})."

        pages.update(range(first - 1, last))

    return sorted(pages), ""


def delete_pdf_pages(photo_id):
    """Button callback: delete the pages typed in the box."""
    ss = st.session_state
    doc = get_photo(photo_id)
    message_key = f"pdf_msg_{photo_id}"

    if doc is None:
        return

    pages, error = parse_page_numbers(
        ss.get(f"pdf_del_{photo_id}", ""), doc["page_count"]
    )

    if not error and not pages:
        error = "Type the page numbers to delete, for example 1,3-4."

    if not error and len(pages) >= doc["page_count"]:
        error = (
            "That would delete every page. Use the red X on the document "
            "card to delete the whole PDF."
        )

    if error:
        ss[message_key] = ("error", error)
        return

    pdf_modify(doc, lambda d: d.delete_pages(pages))

    ss[f"pdf_page_{photo_id}"] = min(
        ss.get(f"pdf_page_{photo_id}", 0), doc["page_count"] - 1
    )
    ss[f"pdf_del_{photo_id}"] = ""
    ss[message_key] = (
        "success",
        "Deleted page(s) " + ", ".join(str(n + 1) for n in pages) + "."
    )
    persist_media()


def edit_pdf_panel(photo_id, doc):
    """PDF viewer / editor with the same layout as the image editor."""

    ss = st.session_state

    crop_key = f"crop_mode_{photo_id}"
    zoom_key = f"zoom_{photo_id}"
    page_key = f"pdf_page_{photo_id}"
    message_key = f"pdf_msg_{photo_id}"

    cropping = ss.get(crop_key, False)
    zoom = ss.get(zoom_key, 100)
    page_count = doc["page_count"]
    page = min(max(ss.get(page_key, 0), 0), page_count - 1)
    ss[page_key] = page

    tool_col, image_col = st.columns([1, 14], gap="small")

    # ---------------- left corner: icon toolbar ----------------

    with tool_col:

        with st.container(key="editor_tools"):

            if st.button("✕", key=f"close_editor_{photo_id}"):
                close_editor()
                st.rerun()

            if cropping:

                if st.button("✔", key=f"apply_crop_{photo_id}", type="primary"):

                    saved = ss.get(f"pdf_box_{photo_id}")

                    if saved:
                        box, image_size = saved

                        def crop_page(document):
                            target = document[page]
                            sx = target.rect.width / image_size[0]
                            sy = target.rect.height / image_size[1]
                            area = pymupdf.Rect(
                                box["left"] * sx,
                                box["top"] * sy,
                                (box["left"] + box["width"]) * sx,
                                (box["top"] + box["height"]) * sy,
                            ) * target.derotation_matrix
                            position = target.cropbox_position
                            area = pymupdf.Rect(
                                area.x0 + position.x, area.y0 + position.y,
                                area.x1 + position.x, area.y1 + position.y,
                            )
                            target.set_cropbox(area)

                        pdf_modify(doc, crop_page)

                    ss[crop_key] = False
                    rerun_panel()

                if st.button("✖", key=f"cancel_crop_{photo_id}"):
                    ss[crop_key] = False
                    rerun_panel()

            else:

                if st.button("＋", key=f"zoom_in_{photo_id}"):
                    ss[zoom_key] = min(300, zoom + 20)
                    rerun_panel()

                if st.button("－", key=f"zoom_out_{photo_id}"):
                    ss[zoom_key] = max(40, zoom - 20)
                    rerun_panel()

                if st.button("↶", key=f"rotate_left_{photo_id}"):
                    pdf_modify(
                        doc,
                        lambda d: d[page].set_rotation((d[page].rotation - 90) % 360)
                    )
                    rerun_panel()

                if st.button("↷", key=f"rotate_right_{photo_id}"):
                    pdf_modify(
                        doc,
                        lambda d: d[page].set_rotation((d[page].rotation + 90) % 360)
                    )
                    rerun_panel()

                if st.button("✂", key=f"toggle_crop_{photo_id}"):
                    ss[crop_key] = True
                    rerun_panel()

                if st.button("↺", key=f"reset_photo_{photo_id}"):
                    doc["bytes"] = doc["original_bytes"]
                    refresh_pdf(doc)
                    ss[page_key] = 0
                    ss[zoom_key] = 100
                    rerun_panel()

                if st.button("✔", key=f"save_editor_{photo_id}", type="primary"):
                    close_editor()
                    st.rerun()

            st.caption(f"{zoom}%")

    # ---------------- rest of the space: the page ----------------

    with image_col:

        if cropping:

            page_image = pdf_page_image(doc["bytes"], page)

            st.caption("Drag the box over the area to keep on this page, then click ✔.")

            box = st_cropper(
                page_image,
                realtime_update=True,
                box_color="#1765b3",
                aspect_ratio=None,
                return_type="box",
                key=f"pdfcrop_{photo_id}_{page}_{len(doc['bytes'])}"
            )

            if box:
                ss[f"pdf_box_{photo_id}"] = (box, page_image.size)

        else:

            # Full-width page (scroll down inside the area for long pages).
            page_image = pdf_page_image(doc["bytes"], page, fit_width=1500)

            render_ai_readout(photo_id)

            st.markdown(
                f"""
                <div class="editor-image-area pdf-area">
                    <div class="editor-image-box pdf-box" style="width:{zoom}%;">
                        <img src="{image_to_data_uri(page_image, max_side=3000)}"
                             alt="PDF page {page + 1}">
                    </div>
                </div>
                """,
                unsafe_allow_html=True
            )

            # ---- bottom bar: arrows + page number + delete pages ----

            kind, text = ss.get(message_key, ("", ""))

            if kind:
                st.toast(text, icon="✅" if kind == "success" else "⚠️")
                ss[message_key] = ("", "")

            prev_col, label_col, next_col, delete_col, button_col = st.columns(
                [1, 2, 1, 5, 3], vertical_alignment="center"
            )

            with prev_col:
                if st.button("◀", key=f"pdf_prev_{photo_id}", disabled=(page == 0)):
                    ss[page_key] = page - 1
                    rerun_panel()

            with label_col:
                st.markdown(
                    f"<div style='text-align:center;font-weight:800;color:#17365d'>"
                    f"Page {page + 1} / {page_count}</div>",
                    unsafe_allow_html=True
                )

            with next_col:
                if st.button(
                    "▶", key=f"pdf_next_{photo_id}", disabled=(page >= page_count - 1)
                ):
                    ss[page_key] = page + 1
                    rerun_panel()

            with delete_col:
                st.text_input(
                    "Delete pages (e.g. 1,3-4)",
                    key=f"pdf_del_{photo_id}",
                    placeholder="Pages to delete, e.g. 1,3-4",
                    label_visibility="collapsed"
                )

            with button_col:
                st.button(
                    "🗑 Delete pages",
                    key=f"pdf_delete_{photo_id}",
                    on_click=delete_pdf_pages,
                    args=(photo_id,),
                    width="stretch"
                )


@st.fragment
def edit_photo_panel(photo_id):

    photo = get_photo(photo_id)

    if photo is None:
        close_editor()
        st.rerun()
        return

    if str(photo_id).startswith("pdf:"):
        edit_pdf_panel(photo_id, photo)
        return

    image = Image.open(io.BytesIO(photo["image_bytes"])).convert("RGB")

    crop_key = f"crop_mode_{photo_id}"
    zoom_key = f"zoom_{photo_id}"
    cropping = st.session_state.get(crop_key, False)
    zoom = st.session_state.get(zoom_key, 100)

    tool_col, image_col = st.columns([1, 14], gap="small")

    # ---------------- left corner: icon toolbar ----------------

    with tool_col:

        with st.container(key="editor_tools"):

            if st.button("✕", key=f"close_editor_{photo_id}"):
                close_editor()
                st.rerun()

            if cropping:

                if st.button("✔", key=f"apply_crop_{photo_id}", type="primary"):
                    crop_result = st.session_state.get(f"crop_result_{photo_id}")
                    if crop_result is not None:
                        update_photo_image(photo, crop_result)
                    st.session_state[crop_key] = False
                    rerun_panel()

                if st.button("✖", key=f"cancel_crop_{photo_id}"):
                    st.session_state[crop_key] = False
                    rerun_panel()

            else:

                if st.button("＋", key=f"zoom_in_{photo_id}"):
                    st.session_state[zoom_key] = min(300, zoom + 20)
                    rerun_panel()

                if st.button("－", key=f"zoom_out_{photo_id}"):
                    st.session_state[zoom_key] = max(40, zoom - 20)
                    rerun_panel()

                if st.button("↶", key=f"rotate_left_{photo_id}"):
                    update_photo_image(photo, image.rotate(90, expand=True))
                    rerun_panel()

                if st.button("↷", key=f"rotate_right_{photo_id}"):
                    update_photo_image(photo, image.rotate(-90, expand=True))
                    rerun_panel()

                if st.button("✂", key=f"toggle_crop_{photo_id}"):
                    st.session_state[crop_key] = True
                    rerun_panel()

                if st.button("↺", key=f"reset_photo_{photo_id}"):
                    update_photo_image(photo, Image.open(io.BytesIO(photo["original_bytes"])))
                    st.session_state[zoom_key] = 100
                    rerun_panel()

                if st.button("✔", key=f"save_editor_{photo_id}", type="primary"):
                    close_editor()
                    st.rerun()

            st.caption(f"{zoom}%")

    # ---------------- rest of the space: the image ----------------

    with image_col:

        if cropping:

            crop_result = st_cropper(
                image,
                realtime_update=True,
                box_color="#1765b3",
                aspect_ratio=None,
                return_type="image",
                key=f"cropper_{photo_id}_{len(photo['image_bytes'])}"
            )

            if crop_result is not None:
                st.session_state[f"crop_result_{photo_id}"] = crop_result

        else:

            render_ai_readout(photo_id)

            st.markdown(
                f"""
                <div class="editor-image-area">
                    <div class="editor-image-box" style="width:{zoom}%;height:{zoom}%;">
                        <img src="{image_to_data_uri(image)}"
                             alt="{html.escape(photo['name'])}">
                    </div>
                </div>
                """,
                unsafe_allow_html=True
            )


from components.form_schema import (  # noqa: E402,F401
    CATEGORIES, MAKE_OPTIONS, YES_NO,
)


# =========================================================
# DRAG-TO-RESIZE DIVIDER BETWEEN THE TWO PANELS
#
# A small script (it runs in the browser) draws a draggable bar with a grip
# in the middle. While you drag it shows the split (for example "46 | 54") and
# snaps to an exact 50 | 50 centre. Double-click the bar to reset to 50 | 50.
# The chosen width is remembered in the browser.
#
# The script is loaded into the page itself (not kept inside the helper
# frame), so it keeps working when Streamlit redraws the page, when a
# category is opened, and when the Image Manager is hidden and shown again.
# =========================================================

SPLITTER_VERSION = 3

SPLITTER_CORE = r"""
(function () {
  var P = window, D = document;
  if (P.__wsSplit && P.__wsSplit.stop) { P.__wsSplit.stop(); }

  var bar = null, tip = null, shield = null, timer = null, dragging = false;

  function setPct(pct) {
    D.documentElement.style.setProperty('--ws-left-w', pct.toFixed(2) + '%');
  }

  function cols() {
    var row = D.querySelector('.st-key-ws_split [data-testid="stHorizontalBlock"]');
    if (!row) { return null; }
    var c = row.querySelectorAll(':scope > [data-testid="stColumn"], :scope > [data-testid="column"]');
    if (c.length < 2) { return null; }
    return { row: row, a: c[0], b: c[1] };
  }

  function currentPct() {
    var c = cols(); if (!c) { return 50; }
    var a = c.a.getBoundingClientRect(), b = c.b.getBoundingClientRect();
    var total = a.width + b.width;
    return total ? a.width / total * 100 : 50;
  }

  function ensureElements() {
    if (!bar || !bar.isConnected) {
      bar = D.querySelector('.ws-splitter');
      if (!bar) {
        bar = D.createElement('div');
        bar.className = 'ws-splitter';
        bar.title = 'Drag to resize  |  double-click for 50 | 50';
        bar.innerHTML = '<span class="ws-grip">&#8660;</span>';
        D.body.appendChild(bar);
      }
      bar.onmousedown = onDown;
      bar.onmouseenter = function () { if (!dragging) { showTip(Math.abs(currentPct() - 50) < 0.6); } };
      bar.onmouseleave = function () { if (!dragging && tip) { tip.className = 'ws-splitter-label'; } };
      bar.ondblclick = function () {
        setPct(50);
        try { P.localStorage.setItem('wsLeftPct', '50'); } catch (e) {}
        setTimeout(function () { place(); showTip(true); }, 30);
      };
    }
    if (!tip || !tip.isConnected) {
      tip = D.querySelector('.ws-splitter-label');
      if (!tip) {
        tip = D.createElement('div');
        tip.className = 'ws-splitter-label';
        D.body.appendChild(tip);
      }
    }
  }

  function showTip(centre) {
    ensureElements();
    var left = Math.round(currentPct()), right = 100 - left;
    tip.textContent = (centre ? 'Centre  ' : '') + left + ' | ' + right;
    tip.className = 'ws-splitter-label show' + (centre ? ' centre' : '');
    var r = bar.getBoundingClientRect();
    tip.style.left = (r.left + 7) + 'px';
    tip.style.top = (r.top + r.height / 2 - 46) + 'px';
  }

  function place() {
    var c = cols();
    if (!c || P.innerWidth < 900) {
      if (bar) { bar.style.display = 'none'; }
      if (tip) { tip.className = 'ws-splitter-label'; }
      return;
    }
    ensureElements();
    var r = c.row.getBoundingClientRect(),
        a = c.a.getBoundingClientRect(),
        b = c.b.getBoundingClientRect(),
        mid = (a.right + b.left) / 2,
        top = Math.max(r.top, 0),
        bottom = Math.min(r.bottom, P.innerHeight);
    if (bottom <= top) { bar.style.display = 'none'; return; }
    bar.style.display = 'block';
    bar.style.left = (mid - 7) + 'px';
    bar.style.top = top + 'px';
    bar.style.height = (bottom - top) + 'px';
    bar.classList.toggle('is-centre', Math.abs(currentPct() - 50) < 0.6);
  }

  function onDown(e) {
    e.preventDefault();
    dragging = true;
    bar.classList.add('active');
    shield = D.createElement('div');
    shield.className = 'ws-splitter-shield';
    D.body.appendChild(shield);
    showTip(false);
  }

  function onMove(e) {
    if (!dragging) { return; }
    var c = cols(); if (!c) { return; }
    var r = c.row.getBoundingClientRect(),
        gap = c.b.getBoundingClientRect().left - c.a.getBoundingClientRect().right,
        pct = (e.clientX - r.left - gap / 2) / r.width * 100;
    pct = Math.min(78, Math.max(22, pct));
    var snapped = Math.abs(pct - 50) <= 2;
    if (snapped) { pct = 50; }
    setPct(pct);
    place();
    showTip(snapped);
  }

  function onUp() {
    if (!dragging) { return; }
    dragging = false;
    if (bar) { bar.classList.remove('active'); }
    if (tip) { tip.className = 'ws-splitter-label'; }
    if (shield) { shield.remove(); shield = null; }
    try {
      var v = parseFloat(D.documentElement.style.getPropertyValue('--ws-left-w'));
      if (v > 0) { P.localStorage.setItem('wsLeftPct', String(v)); }
    } catch (e) {}
  }

  function start() {
    try {
      var saved = parseFloat(P.localStorage.getItem('wsLeftPct'));
      if (saved > 0) { setPct(saved); }
    } catch (e) {}
    P.addEventListener('mousemove', onMove);
    P.addEventListener('mouseup', onUp);
    P.addEventListener('resize', place);
    D.addEventListener('scroll', place, true);
    timer = P.setInterval(place, 200);
    place();
  }

  function stop() {
    if (timer) { P.clearInterval(timer); timer = null; }
    P.removeEventListener('mousemove', onMove);
    P.removeEventListener('mouseup', onUp);
    P.removeEventListener('resize', place);
    D.removeEventListener('scroll', place, true);
    ['.ws-splitter', '.ws-splitter-label', '.ws-splitter-shield'].forEach(function (s) {
      var e = D.querySelector(s); if (e) { e.remove(); }
    });
    bar = null; tip = null; shield = null;
  }

  P.__wsSplit = { v: __VERSION__, stop: stop };
  start();
})();
"""

# Loads the script above into the page once (and again only if its version
# changes). Afterwards it keeps running on its own.
SPLITTER_JS = (
    "<script>(function(){"
    "var P=window.parent;"
    "if(!P.__wsSplit||P.__wsSplit.v!==__VERSION__){P.eval(__CODE__);}"
    "})();</script>"
).replace("__VERSION__", str(SPLITTER_VERSION)).replace(
    "__CODE__",
    json.dumps(SPLITTER_CORE.replace("__VERSION__", str(SPLITTER_VERSION)))
)


# =========================================================
# FORM FIELD HELPER
# =========================================================

def render_field(field, category):

    label, field_type, options = field
    key = f"{category}_{label}"

    rule = rules.field_rule(RULES, category, label)
    locked = rule["locked"] and not auth.is_manager(current_role)

    shown = label
    if rule["required"] and field_type not in rules.SKIP_TYPES:
        shown += " *"
    if locked:
        shown += " 🔒"

    if field_type == "text":
        st.text_input(shown, key=key, disabled=locked)

    elif field_type == "number":
        st.number_input(shown, min_value=0, step=1, key=key, disabled=locked)

    elif field_type == "date":
        st.date_input(shown, value=None, key=key, disabled=locked)

    elif field_type == "select":
        st.selectbox(shown, options, key=key, disabled=locked)

    elif field_type == "radio":
        st.radio(shown, options, horizontal=True, key=key, disabled=locked)

    elif field_type == "checkbox":
        st.checkbox(shown, key=key, disabled=locked)

    elif field_type == "textarea":
        st.text_area(shown, height=75, key=key, disabled=locked)

    # ---- TEMPORARY DEBUG: delete this block once the reset bug is found ----
    # Shows, right under the field, what is actually held in the live widget
    # state vs. the durable backing store, so a reset is visible immediately
    # instead of needing logs or screenshots after the fact. Hidden from
    # everyone by default -- add  &debug=1  to the page's URL to see it.
    if get_param("debug", "") == "1":
        st.caption(
            f"🐞 debug — live: {st.session_state.get(key)!r} | "
            f"saved copy: {st.session_state.form_store.get(key)!r}"
        )
    # ---- end temporary debug ----

    suggestion = st.session_state.get("ai_form", {}).get(key)

    # a plate that differs from the Reg. No is reported once, in the alert at the top of the form
    if suggestion and not suggestion.get("mismatch"):
        now = st.session_state.get(key)
        percent = int(suggestion["confidence"] * 100)

        if suggestion.get("default") and now == suggestion["value"]:
            hint = (
                f" The photos hinted {suggestion['alt']} ({percent}%)." if suggestion.get("alt") else ""
            )
            st.caption("🤖 Default for now (photos could not decide)." + hint + " Please check.")
        elif now == suggestion["value"]:
            st.caption(f"🤖 AI suggested · {percent}% sure. Please check.")
        elif not rules.is_filled(field_type, now):
            st.caption(f"🤖 Unsure: {suggestion['value']}? ({percent}%)")


# =========================================================
# CATEGORY FORM RENDERER
# =========================================================

def render_category_fields(category, fields):

    # More room when the Image Manager is collapsed -> 3 fields per row.
    per_row = 3 if st.session_state.get("images_collapsed") else 2

    for i in range(0, len(fields), per_row):
        row = fields[i:i + per_row]
        columns = st.columns(per_row)

        for col, field in zip(columns, row):
            with col:
                render_field(field, category)

    st.text_area(
        "QC Remarks" + (" *" if rules.remarks_required(RULES, category) else ""),
        placeholder="Enter remarks for this category...",
        key=f"remarks_{category}",
        height=65
    )


# =========================================================
# KEEP FORM VALUES WHEN A CATEGORY IS CLOSED
#
# Streamlit forgets the value of any widget that is not drawn in a run.
# Because only one category is open at a time, every value is copied into
# st.session_state.form_store at the start of each run and restored before
# the widgets are drawn, so nothing is lost when moving between categories.
# =========================================================

# Report extras (kept outside CATEGORIES on purpose). There is no input box
# for them: the Vahan fetch button / refurbishment page will fill these keys
# later, and the client report prints its Vahan and refurbishment pages only
# when they hold data.
VAHAN_FIELDS = [
    "Owner Name", "Owner Permanent Address", "Registered RTO",
    "RC Blacklist Status", "Fitness Upto", "Insurer", "Policy Number",
    "Insurance Valid Upto", "PUCC Number", "PUCC Valid Upto",
    "Name of Financier", "Vehicle Category", "Vehicle Class", "Fuel Norms",
    "Engine Capacity", "Body Type", "Car Colour", "RC Tax Upto",
    "Permit Type", "Permit Valid Upto",
]
REFURB_KEYS = ["refurb_key_cost", "refurb_rc_cost", "refurb_comment"]

FORM_KEYS = [
    f"{category}_{field[0]}"
    for category, fields in CATEGORIES.items()
    for field in fields
] + [f"remarks_{category}" for category in CATEGORIES] + ["hold_remarks"] + [
    f"vahan_{name}" for name in VAHAN_FIELDS
] + ["vahan__fetched_at", "vahan__source"] + REFURB_KEYS

# Values taken from the selected vehicle (only used the first time).
PREFILL = {}

if HAS_VEHICLE:
    PREFILL = {
        "Basic Vehicle Detail_Reg. No": reg_no,
        "Recommendation_Loan No/Ref No": loan_no,
    }


def sync_form_state():

    store = st.session_state.form_store

    for key in FORM_KEYS:
        if key in st.session_state:
            store[key] = st.session_state[key]

    for key, value in store.items():
        if key not in st.session_state and value is not None:
            st.session_state[key] = value

    for key, value in PREFILL.items():
        if key not in store and key not in st.session_state:
            st.session_state[key] = value


def load_saved_case():
    """Restore a previously saved inspection (once per browser tab)."""

    ss = st.session_state

    if ss.get("loaded_case") == CASE_KEY:
        return

    ss["loaded_case"] = CASE_KEY
    saved = db.load_case(CASE_KEY)

    if not saved:
        return

    ss.form_store.update(saved["form"])

    ss.photo_items = [
        {**photo, "thumb": make_thumbnail(
            Image.open(io.BytesIO(photo["image_bytes"]))
        )}
        for photo in saved["photos"]
    ]
    ss.videos = saved["videos"]
    ss.documents = saved["documents"]

    for document in saved["documents"]:
        ss[f"doc_type_{document['id']}"] = document["doc_type"]

    ss.qc_status = (
        "Draft Saved" if saved["status"] == "Draft" else saved["status"]
    )
    ss.saved_at = saved["updated_at"] or ""


def apply_rules():
    """Pre-fill defaults; keep locked fields at their default for executives."""
    ss = st.session_state
    store = ss.form_store
    is_exec = not auth.is_manager(current_role)

    for category, fields in CATEGORIES.items():
        for label, field_type, options in fields:
            rule = rules.field_rule(RULES, category, label)
            value = rules.default_value(field_type, rule["default"])

            if value is None or rules.default_problem(field_type, options, rule["default"]):
                continue

            key = f"{category}_{label}"

            if rule["locked"] and is_exec:
                # Only set the locked default the first time this field is
                # seen. Without this guard, apply_rules() runs on every
                # single rerun (including the one triggered by clicking
                # Approve) and would silently stomp a real, already-filled
                # value back to the rule's default every time.
                if key not in store and key not in ss:
                    ss[key] = value
                    store[key] = value
            elif key not in store and key not in ss:
                ss[key] = value


load_saved_case()
sync_form_state()
apply_rules()

if st.session_state.get("ai_loaded") != CASE_KEY:
    st.session_state["ai_loaded"] = CASE_KEY
    st.session_state["ai_results"] = db.get_photo_ai(CASE_KEY)
    st.session_state["ai_form"] = db.get_form_ai(CASE_KEY)
    st.session_state["ai_remarks"] = db.get_remarks(CASE_KEY)


# =========================================================
# CALLBACKS
# =========================================================

def persist_media():
    """Save photos / videos / documents right away (after upload or delete)."""
    ss = st.session_state

    db.save_media(
        CASE_KEY,
        reg_no,
        ss.photo_items,
        ss.videos,
        [
            {**doc, "doc_type": ss.get(f"doc_type_{doc['id']}", "Select Type")}
            for doc in ss.documents
        ],
    )


def delete_photo(photo_id):
    st.session_state.get("ai_results", {}).pop(photo_id, None)
    db.delete_photo_ai(CASE_KEY, [photo_id])
    st.session_state.photo_items = [
        item for item in st.session_state.photo_items
        if item["id"] != photo_id
    ]
    persist_media()


def sort_media():
    """One tagging system for photos and documents.

    A photo tagged Chassis Number / Engine Number / RC / Insurance moves to the
    Documents tab. An image in the Documents tab given a vehicle part (Front,
    Profile Photo ...) moves to the Photos tab. Runs at the top of every run, so
    a tag changed by hand or by the AI is sorted straight away.
    """
    ss = st.session_state
    changed = False

    def forget(old_id, old_key):
        ss.get("ai_results", {}).pop(old_key, None)
        db.delete_photo_ai(CASE_KEY, [old_key])

        if ss.get("editor_photo_id") in (old_id, old_key, f"doc:{old_id}"):
            ss["editor_photo_id"] = None

    for photo in list(ss.photo_items):
        tag = ss.get(f"photo_tag_{photo['id']}", photo.get("tag", "Select Part"))
        tag = LEGACY_TAGS.get(tag, tag)

        if tag not in DOCUMENT_TAGS or any(d["id"] == photo["id"] for d in ss.documents):
            continue

        ss.documents.append({
            "id": photo["id"], "name": photo["name"], "bytes": photo["image_bytes"],
            "is_image": True, "image_bytes": photo["image_bytes"],
            "original_bytes": photo.get("original_bytes", photo["image_bytes"]),
            "thumb": photo["thumb"],
        })
        ss[f"doc_type_{photo['id']}"] = tag
        ss.photo_items = [p for p in ss.photo_items if p["id"] != photo["id"]]
        ss.pop(f"photo_tag_{photo['id']}", None)
        forget(photo["id"], photo["id"])
        changed = True

    for document in list(ss.documents):
        tag = ss.get(f"doc_type_{document['id']}")

        if not document.get("is_image") or tag not in PHOTO_ONLY_TAGS \
                or any(p["id"] == document["id"] for p in ss.photo_items):
            continue

        ensure_image_fields(document)
        ss.photo_items.append({
            "id": document["id"], "name": document["name"],
            "image_bytes": document["image_bytes"], "original_bytes": document["original_bytes"],
            "thumb": document["thumb"], "tag": tag,
        })
        ss[f"photo_tag_{document['id']}"] = tag
        ss.documents = [d for d in ss.documents if d["id"] != document["id"]]
        ss.pop(f"doc_type_{document['id']}", None)
        forget(document["id"], f"doc:{document['id']}")
        changed = True

    # Only one Profile Photo: the one tagged last wins, an older one goes back to the part
    # the AI saw in it (or Select Part).
    def tag_of(photo):
        return ss.get(f"photo_tag_{photo['id']}", photo.get("tag"))

    profiles = [p for p in ss.photo_items if tag_of(p) == "Profile Photo"]
    keep = ss.get("profile_id")

    if len(profiles) > 1:
        newest = next((p["id"] for p in profiles if p["id"] != keep), profiles[0]["id"])

        for photo in profiles:
            if photo["id"] == newest:
                continue

            seen = (ss.get("ai_results", {}).get(photo["id"]) or {}).get("part")
            back = seen if seen in AI_PHOTO_TAGS else "Select Part"
            photo["tag"] = back
            ss[f"photo_tag_{photo['id']}"] = back
            changed = True

        keep = newest
    elif profiles:
        keep = profiles[0]["id"]

    ss["profile_id"] = keep

    # The Profile Photo always comes first, then the other photos in their own order.
    def is_profile(photo):
        return ss.get(f"photo_tag_{photo['id']}", photo.get("tag")) == "Profile Photo"

    ordered = sorted(ss.photo_items, key=lambda p: not is_profile(p))

    if [p["id"] for p in ordered] != [p["id"] for p in ss.photo_items]:
        ss.photo_items = ordered
        changed = True

    if changed:
        persist_media()

    return changed


# =========================================================
# PROGRESS: a small car with a nitro flame drives left to right until 100%
# =========================================================

# When one button does everything, the four steps share one drive: photos 0-20%,
# documents / videos 20-30%, form 30-80%, remarks 80-100%.
RACE_SPANS = {"photos": (0.0, 0.2), "files": (0.2, 0.3), "form": (0.3, 0.8), "remarks": (0.8, 1.0)}

CAR_SVG = (
    '<svg viewBox="0 0 64 28" width="64" height="28" xmlns="http://www.w3.org/2000/svg">'
    '<path d="M5 20 L7 14 Q8 12 11 12 L21 12 L27 5 Q28 4 30 4 L46 4 Q48 4 49 6 L53 12 L58 13 '
    'Q61 14 61 17 L61 20 Z" fill="#e63946"/>'
    '<path d="M24 12 L29 6.5 L36 6.5 L36 12 Z M39 12 L39 6.5 L46 6.5 L50 12 Z" fill="#cfe8ff"/>'
    '<rect x="5" y="17" width="4" height="3" fill="#ffd166"/>'
    '<circle cx="17" cy="21" r="5.2" fill="#2b2d42"/><circle cx="17" cy="21" r="2" fill="#adb5bd"/>'
    '<circle cx="47" cy="21" r="5.2" fill="#2b2d42"/><circle cx="47" cy="21" r="2" fill="#adb5bd"/>'
    "</svg>"
)


class CarProgress:
    """Same two calls as st.progress (progress(value, text=) and empty()), but drawn as a
    small car, with a nitro flame behind it, driving from the left to the right."""

    def __init__(self, text, step="photos"):
        ss = st.session_state
        self.start, self.end = ss.get("race_spans", RACE_SPANS)[step] if ss.get("race_on") else (0.0, 1.0)

        if not _CAR_BOX:
            with st.container(key="car_progress"):
                _CAR_BOX.append(st.empty())

        self.box = _CAR_BOX[0]
        self.progress(0.0, text=text)

    def progress(self, value, text=""):
        done = self.start + (self.end - self.start) * max(0.0, min(1.0, value))
        percent = int(round(done * 100))
        self.box.markdown(
            f'<div class="car-card"><div class="car-text">{html.escape(text)} <b>{percent}%</b></div>'
            f'<div class="car-track"><div class="car-fill" style="width:{percent}%"></div>'
            f'<div class="car-runner" style="left:calc((100% - 64px) * {done:.3f})">'
            f'<span class="car-flame"><i></i><i></i></span>{CAR_SVG}</div></div></div>',
            unsafe_allow_html=True,
        )

    def empty(self):
        # inside the one-button drive the car keeps going; the drive ends in finish_race()
        if not st.session_state.get("race_on"):
            self.box.empty()
            _CAR_BOX.clear()


def finish_race():
    """The car reaches 100%, stays a moment, then the progress card goes away."""
    if _CAR_BOX:
        _CAR_BOX[0].markdown(
            '<div class="car-card"><div class="car-text">Done <b>100%</b></div>'
            '<div class="car-track"><div class="car-fill" style="width:100%"></div>'
            f'<div class="car-runner" style="left:calc(100% - 64px)"><span class="car-flame"><i></i><i></i></span>{CAR_SVG}</div></div></div>',
            unsafe_allow_html=True,
        )
        time.sleep(0.6)
        _CAR_BOX[0].empty()
        _CAR_BOX.clear()


_CAR_BOX = []   # the one progress card of this run


def run_ai_check(recheck_all=False):
    """Ask the AI about the photos not checked yet. Suggestions only."""
    ss = st.session_state
    results = ss.setdefault("ai_results", {})
    parts = AI_PHOTO_TAGS + ([] if ai.provider() == "mock" else BASE_DOCUMENT_TAGS)
    todo = [p for p in ss.photo_items
            if recheck_all or p["id"] not in results or "profile_score" not in results[p["id"]]]

    if not todo:
        return [], 0

    bar = CarProgress("AI is checking the photos...", "photos")
    new, errors = ai.analyze_many(
        todo, parts,
        progress=lambda done, total: bar.progress(done / total, text=f"Checked {done} of {total}"),
    )
    bar.empty()

    before = {pid: results.get(pid) for pid in new}
    results.update(new)
    db.save_photo_ai(CASE_KEY, new)

    # The AI's part name goes straight into the real tag (it is what the report shows):
    #  - an empty tag is filled when the AI is at least 60% sure,
    #  - a different tag is replaced when the AI is at least 80% sure,
    # except a tag the executive changed by hand in this session, which is kept.
    manual = ss.setdefault("manual_tags", set())

    for photo in ss.photo_items:
        found = new.get(photo["id"])
        old = before.get(photo["id"])
        tag = photo.get("tag", "Select Part")

        if not found or found["part"] in ("Select Part", "Other") and tag != "Select Part":
            continue

        part, sure = found["part"], found["confidence"]

        if tag == "Select Part":
            apply = sure >= ai.MIN_CONFIDENCE
        elif part == tag or photo["id"] in manual:
            apply = False
        else:
            apply = sure >= AI_REPLACES_TAG_AT or (bool(old) and tag == old["part"] and sure >= ai.MIN_CONFIDENCE)

        if apply and part != "Select Part":
            photo["tag"] = part
            ss[f"photo_tag_{photo['id']}"] = part

    # No Profile Photo yet: the best whole-vehicle front-corner picture becomes it (a suggestion,
    # the executive can tag another photo).
    if not has_profile_photo():
        chosen = ai.best_profile([p for p in ss.photo_items if p["id"] not in manual], results)

        if chosen:
            for photo in ss.photo_items:
                if photo["id"] == chosen:
                    photo["tag"] = "Profile Photo"
                    ss[f"photo_tag_{chosen}"] = "Profile Photo"

    persist_media()
    return errors, len(new)


def field_is_blank(field_type, options, value):
    """Empty field. A dropdown with no "Select" row (like Make) counts as empty
    while it still shows its first row."""
    if field_type == "select" and options and "Select" not in options:
        return value in (None, "", options[0])

    return not rules.is_filled(field_type, value)


def _plate(text):
    return "".join(ch for ch in str(text).upper() if ch.isalnum())


NOTICE_ICONS = {"error": "!", "warning": "!", "success": "✓", "info": "i"}


def notice(level, title, text=""):
    """A professional alert card: coloured edge, round icon, bold title, quiet detail line."""
    lines = [re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(x)) for x in text.split("\n") if x.strip()]
    body = "".join(
        f"<li>{x[2:]}</li>" if x.startswith("- ") else f"<p>{x}</p>" for x in lines
    ).replace("<li>", "<ul><li>", 1) if lines else ""
    if "<ul>" in body:
        body = body[: body.rfind("</li>") + 5] + "</ul>" + body[body.rfind("</li>") + 5 :]
    return (
        f'<div class="notice notice-{level}"><span class="notice-icon">{NOTICE_ICONS[level]}</span>'
        f'<div><div class="notice-title">{html.escape(title)}</div>'
        + (f'<div class="notice-text">{body}</div>' if body else "")
        + "</div></div>"
    )


def show_notice(level, title, text=""):
    st.markdown(notice(level, title, text), unsafe_allow_html=True)


def show_closable(key, level, title, text=""):
    """A notice card with a ✕ inside it. It stays away until its text changes."""
    if text in st.session_state.get("dismissed_alerts", set()):
        return

    with st.container(key=f"plate_alert_{key}"):
        st.markdown(notice(level, title, text), unsafe_allow_html=True)
        st.button("✕", key=f"dismiss_alert_{key}", help="Remove this warning",
                  on_click=dismiss_alert, args=(text,))


def plate_alerts():
    """[(level, text)] about the number plate: red when it does not match the Reg. No,
    a warning when no photo shows it. Only after every photo has been checked."""
    ss = st.session_state
    results = ss.get("ai_results", {})
    seen = [results[p["id"]] for p in ss.photo_items if p["id"] in results]

    if ai.provider() == "mock" or not ss.photo_items or len(seen) < len(ss.photo_items) \
            or any("plate_visible" not in r for r in seen):
        return []

    expected = str(ss.get("Basic Vehicle Detail_Reg. No") or reg_no or "").strip()
    all_reads = [r["plate_text"] for r in seen if r.get("plate_text")]
    alerts = []

    # what the documents show, grouped by number: {"DL8CAX7423": ["RC", "Insurance"]}
    from_documents = {}

    for document in ss.documents:
        read = (results.get(f"doc:{document['id']}") or {}).get("reg_no")

        if read:
            kind = ss.get("doc_type_" + document["id"], "document")
            from_documents.setdefault(_plate(read), []).append(kind)

    # A plate photo often also catches a second vehicle in the background, and that one
    # stray read should not raise an alarm on its own. Count how many photos agree with the
    # Reg. No, and only treat a different plate as real evidence once it is read about as
    # often as the correct one, or no photo ever reads the correct one at all.
    agree_count = sum(1 for r in all_reads if _plate(r) == _plate(expected))
    wrong_counts = Counter(_plate(r) for r in all_reads if _plate(r) != _plate(expected))
    wrong_photos = sorted(
        plate for plate, count in wrong_counts.items()
        if count >= max(2, agree_count) or agree_count == 0
    )
    wrong_documents = {n: sorted(set(k)) for n, k in from_documents.items() if n != _plate(expected)}

    if wrong_photos or wrong_documents:
        parts = []

        if wrong_photos:
            parts.append("the plate in the photos reads " + " / ".join(wrong_photos))

        if wrong_documents:
            parts.append("the documents show " + "; ".join(
                f"{n} ({', '.join(k)})" for n, k in wrong_documents.items()))

        text = f"Number plate does NOT match the Reg. No {expected}: " + ", and ".join(parts) + "."

        if len(wrong_photos) == 1 and not wrong_documents and len(_plate(wrong_photos[0])) == len(_plate(expected)) \
                and sum(a != b for a, b in zip(_plate(wrong_photos[0]), _plate(expected))) <= 1:
            text += " Only one character differs, so it may be a misread: check the photo by eye."
        else:
            text += " Check that these photos and documents belong to this vehicle."

        alerts.append(("error", text))

    if not all_reads:
        if any(r.get("plate_visible") for r in seen):
            alerts.append(("warning", "A number plate is visible but could not be read. Please read it by eye "
                                      "and compare it with the Reg. No."))
        else:
            alerts.append(("warning", "Number plate is missing: no photo shows the vehicle's number plate. "
                                      "Ask for a photo of the plate, or check the vehicle."))

    return alerts


def dismiss_alert(text):
    st.session_state.setdefault("dismissed_alerts", set()).add(text)


def parts_alerts():
    """[(part, kind, note, photo_number)] - distinct parts the AI thinks are missing, broken or
    disassembled, across every photo category (not just one). Internal only, never shown to a
    client: it only tells the executive where to look closer."""
    ss = st.session_state
    results = ss.get("ai_results", {})
    seen = set()
    found = []

    for number, photo in enumerate(ss.photo_items, 1):
        for issue in (results.get(photo["id"]) or {}).get("part_issues", ()):
            key = (issue["on"], issue["kind"])

            if key in seen:
                continue

            seen.add(key)
            found.append((issue["on"], issue["kind"], issue.get("note", ""), number))

    return found


def show_parts_alert():
    """One alert box listing every part the AI thinks is missing, broken or disassembled, with
    a close button the executive can press to remove it. Comes back if the situation changes."""
    found = parts_alerts()

    if not found:
        return

    words = {"missing": "looks missing", "broken": "looks broken",
             "disassembled": "looks disassembled / not put back together"}
    lines = [
        f"- **{part}** {words[kind]} (photo #{number})." + (f" {note}" if note else "")
        for part, kind, note, number in found
    ]
    text = "\n".join(lines)

    # reuses the same "plate_alert_" container-key prefix as show_closable()/show_plate_alerts(),
    # which is what style.css's [class*="st-key-plate_alert_"] rules key off of to pin the
    # close button to the card's top-right corner - a different prefix would render unstyled
    show_closable("parts", "warning", "Possible missing / broken / disassembled parts", text)


def show_plate_alerts():
    """The number plate alert, once, with a ✕ the executive can press to remove it.
    If the situation changes (another number is read) the alert comes back."""
    dismissed = st.session_state.get("dismissed_alerts", set())

    for number, (level, text) in enumerate(plate_alerts()):
        if text in dismissed:
            continue

        with st.container(key=f"plate_alert_{number}"):
            st.markdown(
                notice(level, "Number plate mismatch" if level == "error" else "Number plate not verified", text),
                unsafe_allow_html=True,
            )
            st.button("✕", key=f"dismiss_alert_{number}", help="Remove this warning",
                      on_click=dismiss_alert, args=(text,))


# =========================================================
# PHOTO FORENSICS (duplicate / timestamp / editing-signs / AI-realism hint)
# =========================================================
# These four checks all work the same way as the number-plate check above:
# they look only at this vehicle's own photo_items + ai_results, return
# [(level, text)], and are shown with the same dismissible notice card
# (show_closable), so the executive sees and clears them exactly like the
# plate/parts warnings. None of this is shown anywhere in the client-facing
# report -- it is strictly an internal, best-effort pointer for the
# executive to look closer, never a verdict.

TIMESTAMP_GAP_MINUTES = 5
_EDITING_TOOL_HINTS = (
    "photoshop", "gimp", "lightroom", "snapseed", "picsart",
    "affinity photo", "pixelmator", "facetune", "canva",
)


def _photo_exif(photo):
    raw = photo.get("exif_json")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def _photo_phash(photo):
    """Perceptual hash of a photo, cached per photo id for the life of the
    session (recomputing on every rerun would be wasted work)."""
    if imagehash is None:
        return None

    cache = st.session_state.setdefault("photo_hashes", {})

    if photo["id"] not in cache:
        try:
            image = Image.open(io.BytesIO(photo["image_bytes"]))
            cache[photo["id"]] = imagehash.phash(image)
        except Exception:
            cache[photo["id"]] = None

    return cache[photo["id"]]


def duplicate_alerts():
    """[(level, text)] - photos within THIS vehicle's own set that look like
    the same image uploaded twice (or a near-identical re-save/re-crop).
    Never compares across different vehicles/cases."""
    photos = st.session_state.photo_items

    if imagehash is None or len(photos) < 2:
        return []

    pairs = []
    hashes = [(i + 1, _photo_phash(p)) for i, p in enumerate(photos)]

    for idx, (num_a, hash_a) in enumerate(hashes):
        if hash_a is None:
            continue
        for num_b, hash_b in hashes[idx + 1:]:
            if hash_b is None:
                continue
            if (hash_a - hash_b) <= 4:   # out of 64 bits; near-identical images
                pairs.append((num_a, num_b))

    if not pairs:
        return []

    lines = [f"- Photo #{a} and photo #{b} look like the same picture." for a, b in pairs]
    text = ("These photos may have been uploaded more than once, or one is a resave/"
            "recrop of the other:\n" + "\n".join(lines))

    return [("warning", text)]


def timestamp_alerts():
    """[(level, text)] - flags when this vehicle's photos were not all taken
    within a tight window of each other, which can mean photos from a
    different inspection / vehicle got mixed into this one.

    Two sources of a photo's capture time are used, in order of trust:
    1. Real EXIF data written by the camera/phone itself (works for almost
       every ordinary photo, never needs the AI).
    2. Failing that, a date/time the AI can read that is PRINTED on the photo
       itself, as an overlay -- the trick some "timestamp camera" apps use
       instead of writing real EXIF. This needs that one photo's own AI
       analysis to be done (not the whole set, just that photo), and is
       skipped entirely in mock mode since there is nothing real to read.

    A photo with neither is simply left out -- never flagged on its own."""
    ss = st.session_state
    photos = ss.photo_items
    results = ss.get("ai_results", {}) if ai.provider() != "mock" else {}
    stamped = []

    for number, photo in enumerate(photos, 1):
        raw = _photo_exif(photo).get("captured_at")
        source = "camera's own timestamp"

        if not raw:
            raw = (results.get(photo["id"]) or {}).get("printed_captured_at")
            source = "date/time printed on the photo"

        if not raw:
            continue

        try:
            stamped.append((number, datetime.fromisoformat(raw), source))
        except ValueError:
            continue

    if len(stamped) < 2:
        return []

    earliest = min(stamped, key=lambda item: item[1])
    latest = max(stamped, key=lambda item: item[1])
    gap = latest[1] - earliest[1]

    if gap.total_seconds() <= TIMESTAMP_GAP_MINUTES * 60:
        return []

    gap_minutes = int(gap.total_seconds() // 60)
    text = (
        f"Photo #{earliest[0]} ({earliest[2]}) was taken at {earliest[1].strftime('%d %b, %I:%M %p')} "
        f"and photo #{latest[0]} ({latest[2]}) at {latest[1].strftime('%d %b, %I:%M %p')} -- a gap of "
        f"about {gap_minutes} minutes (more than the {TIMESTAMP_GAP_MINUTES}-minute limit). "
        "This can mean photos from a different vehicle or a different visit were mixed in here. "
        "Please check that every photo in this case is of the same vehicle, from the same visit."
    )

    return [("error", text)]


def editing_signs_alerts():
    """[(level, text)] - photos whose own camera/phone recorded an editing
    app's name against them (e.g. "Adobe Photoshop"). This is only a
    possible sign, never proof -- most phones write their own camera app's
    name here too, so it is shown as a warning, not an error."""
    photos = st.session_state.photo_items
    hits = []

    for number, photo in enumerate(photos, 1):
        software = (_photo_exif(photo).get("software") or "").strip()
        if not software:
            continue
        if any(hint in software.lower() for hint in _EDITING_TOOL_HINTS):
            hits.append((number, software))

    if not hits:
        return []

    lines = [f"- Photo #{number}: recorded as edited with **{tool}**." for number, tool in hits]
    text = ("Possible signs of editing (not proof -- please look closely at these photos):\n"
            + "\n".join(lines))

    return [("warning", text)]


def realism_alerts():
    """[(level, text)] - photos the AI thinks may not be a real, unedited
    photograph (could be AI-generated, or a photo of a screen/printout).
    This is a low-confidence visual hint from the same AI call already made
    for each photo, never a definitive detector, and is skipped entirely
    until every photo has been checked (same guard as the plate check)."""
    ss = st.session_state
    results = ss.get("ai_results", {})
    seen = [results[p["id"]] for p in ss.photo_items if p["id"] in results]

    if ai.provider() == "mock" or not ss.photo_items or len(seen) < len(ss.photo_items):
        return []

    hits = []
    for number, photo in enumerate(ss.photo_items, 1):
        result = results.get(photo["id"]) or {}
        if result.get("looks_ai_generated"):
            hits.append((number, result.get("realism_note") or ""))

    if not hits:
        return []

    lines = [f"- Photo #{number} does not look like a real, unedited photograph."
             + (f" {note}" if note else "")
             for number, note in hits]
    text = ("The AI's best guess only -- please look at these yourself before deciding "
            "anything:\n" + "\n".join(lines))

    return [("warning", text)]


def vehicle_mismatch_alerts():
    """[(level, text)] - catches photos of a DIFFERENT vehicle mixed into this
    one case, using what the AI already sees in every photo: the vehicle's
    own color and body type (sedan/SUV/van/ambulance/...). Two kinds of
    mismatch are checked:
    1. The photos disagree with EACH OTHER (e.g. one photo shows a red SUV,
       another a white van) -- catches it even with no plate visible anywhere.
    2. A photo's body type plainly conflicts with this case's own "Vehicle
       Type" (e.g. this case is logged as a Car, but a photo looks like a bus
       or an ambulance).
    Only runs once every photo has been checked, same as the plate check --
    a half-finished analysis isn't enough to tell a real mismatch from the
    AI simply not having looked at every photo yet."""
    ss = st.session_state
    results = ss.get("ai_results", {})
    seen = [results[p["id"]] for p in ss.photo_items if p["id"] in results]

    if ai.provider() == "mock" or not ss.photo_items or len(seen) < len(ss.photo_items):
        return []

    colors, body_types = [], []
    for number, photo in enumerate(ss.photo_items, 1):
        result = results.get(photo["id"]) or {}
        if result.get("vehicle_color", "unknown") != "unknown":
            colors.append((number, result["vehicle_color"]))
        if result.get("vehicle_body_type", "unknown") != "unknown":
            body_types.append((number, result["vehicle_body_type"]))

    lines = []

    if len({c for _, c in colors}) > 1:
        lines.append("Body color looks different from photo to photo: " + ", ".join(
            f"photo #{number} looks {color}" for number, color in colors
        ) + ".")

    def _article(word):
        return "an" if word[:1].lower() in "aeiou" else "a"

    if len({b for _, b in body_types}) > 1:
        lines.append("Vehicle type looks different from photo to photo: " + ", ".join(
            f"photo #{number} looks like {_article(body)} {body.replace('_', ' ')}"
            for number, body in body_types
        ) + ".")

    # loose check against this case's own logged vehicle type -- only when it clearly
    # conflicts (a Car case shouldn't contain a bus/truck/ambulance/two-wheeler photo),
    # never fussy about a close call like sedan vs. hatchback
    _CASE_TYPE_CONFLICTS = {
        "car": {"bus", "truck", "two_wheeler", "three_wheeler", "ambulance"},
        "bike": {"bus", "truck", "van", "sedan", "suv", "hatchback", "ambulance"},
    }
    conflicting = _CASE_TYPE_CONFLICTS.get(str(vehicle_type).strip().lower(), set())
    off_case = [(n, b) for n, b in body_types if b in conflicting]

    if off_case:
        lines.append(
            f"This case is logged as a {vehicle_type}, but "
            + ", ".join(f"photo #{n} looks like {_article(b)} {b.replace('_', ' ')}" for n, b in off_case)
            + " -- doesn't match."
        )

    if not lines:
        return []

    text = ("These photos may not all be of the same vehicle:\n"
            + "\n".join(f"- {line}" for line in lines))

    return [("warning", text)]


def show_forensics_alerts():
    """Duplicate / timestamp-mismatch / editing-signs / AI-realism alerts, each
    shown the same dismissible way as the number-plate alert. Every check is
    independent: dismissing one leaves the others up, and each comes back on
    its own if the text it would show changes (new/removed photos, etc.)."""
    checks = (
        ("dup", duplicate_alerts, "Possible duplicate photos"),
        ("timestamp", timestamp_alerts, "Photo timestamps don't match"),
        ("vehicle_mismatch", vehicle_mismatch_alerts, "Photos may be of different vehicles"),
        ("editing", editing_signs_alerts, "Possible editing signs"),
        ("realism", realism_alerts, "Photo may not be a real photograph"),
    )

    for key, fn, title in checks:
        for alert_number, (level, text) in enumerate(fn()):
            show_closable(f"{key}_{alert_number}", level, title, text)


def show_insights():
    """The AI Insights card: condition index, what was found, and a suggested next step."""
    ss = st.session_state
    gaps = missing_images() if RULES["required_images"] and ss.photo_items else []
    plate_problem = any(level == "error" for level, _text in plate_alerts())
    found = insights.build(ss.photo_items, ss.get("ai_results", {}), gaps, plate_problem)

    if not found:
        return

    chips = [f"{found['checked']} of {found['total']} photos checked"]

    if found["damages"]:
        severe = f" ({found['severe']} severe)" if found["severe"] else ""
        chips.append(f"{len(found['damages'])} damage point(s){severe}")
    else:
        chips.append("No damage seen")

    if found["unclear"]:
        chips.append(f"{found['unclear']} unclear photo(s)")

    if found["gaps"]:
        chips.append("Missing: " + ", ".join(found["gaps"]))

    if found["plate_problem"]:
        chips.append("Number plate mismatch")

    st.markdown(
        f'<div class="insight insight-{found["tone"]}">'
        f'<div class="insight-ring" style="--p:{found["score"]}"><span>{found["score"]}</span></div>'
        f'<div class="insight-body"><div class="insight-title">AI says: {html.escape(found["headline"])}'
        f'<small>Condition index, out of 100</small></div>'
        f'<div class="insight-text">{html.escape(found["advice"])}</div>'
        '<div class="insight-chips">' + "".join(f"<span>{html.escape(c)}</span>" for c in chips)
        + "</div></div></div>",
        unsafe_allow_html=True,
    )

    if found["damages"]:
        with st.expander(f"Damage register ({len(found['damages'])})"):
            st.dataframe(pd.DataFrame(found["damages"]), hide_index=True, width="stretch")

    st.caption("An indication worked out from the AI photo checks. It only suggests: you make the final decision.")


def hinted_photos():
    """The photos, each with what the photo check found (damage, unclear) for the model to read."""
    results = st.session_state.get("ai_results", {})
    return [{**p, "hint": ai.photo_hint(results.get(p["id"]), p.get("tag", ""))}
            for p in st.session_state.photo_items]


def run_ai_fill():
    """Fill the empty form fields from the photos. Suggestions the executive can change."""
    ss = st.session_state
    min_conf = RULES["ai_min_confidence"] / 100
    replace = bool(ss.get("ai_replace", True))

    # photos need a part name first, so check any untagged ones
    seen = ss.get("ai_results", {})
    stale = [p for p in ss.photo_items if p["id"] not in seen or "view" not in seen[p["id"]]]
    errors = run_ai_check(recheck_all=bool(stale))[0] if stale else []
    sort_media()   # a photo the AI recognised as a chassis plate / RC now counts as a document

    # documents: read their type and numbers first (new ones only)
    if ss.documents and any(f"doc:{d['id']}" not in ss.get("ai_results", {}) for d in ss.documents):
        errors += run_ai_files("doc")

    bar = CarProgress("AI is reading the photos...", "form")
    found, skipped, more, ai_log = ai.suggest_form(
        hinted_photos(), ss.documents, ss.videos,
        progress=lambda done, total: bar.progress(done / max(total, 1), text=f"Section {done} of {total}"),
    )
    bar.empty()

    # The same photos can score a little differently from one call to the next. When the
    # very first pass leaves EVERY field just under the line (nothing to fill at all), one
    # more pass often clears it - so take it now, automatically, instead of making the
    # executive press "Fill form" a second time for the same photos. Keep whichever of the
    # two answers is more confident, field by field.
    if found and not any(item["confidence"] >= min_conf for item in found.values()):
        bar2 = CarProgress("Reading once more to be sure...", "form")
        found2, skipped2, more2, ai_log2 = ai.suggest_form(
            hinted_photos(), ss.documents, ss.videos,
            progress=lambda done, total: bar2.progress(done / max(total, 1), text=f"Section {done} of {total}"),
        )
        bar2.empty()

        for key, item in found2.items():
            if item["confidence"] > found.get(key, {"confidence": -1})["confidence"]:
                found[key] = item

        if len(skipped2) < len(skipped):
            skipped = skipped2

        more += more2
        rows_by_field = {row["field"]: row for row in ai_log}

        for row in ai_log2:
            existing = rows_by_field.get(row["field"])
            if not existing or (existing["status"].startswith("Not") and not row["status"].startswith("Not")):
                rows_by_field[row["field"]] = row

        ai_log = list(rows_by_field.values())

    # chassis / engine / reg numbers read from the documents (RC, plates)
    for document in ss.documents:
        read = ss.get("ai_results", {}).get(f"doc:{document['id']}")

        if not read:
            continue

        # Fill it even on a "poor" quality read (yellow alert): a guess the
        # executive can check beats leaving the field empty. Kept at 0.75 (same
        # as a "not good" read) so it still clears the default 70% fill bar.
        sure = 0.9 if read["quality"] == "good" else 0.75

        for key, value in (
            ("Documentation_Chassis Number", read.get("chassis")),
            ("Documentation_Engine Number", read.get("engine")),
            ("Basic Vehicle Detail_Reg. No", read.get("reg_no")),
        ):
            if value and found.get(key, {}).get("confidence", 0) < sure:
                found[key] = {"value": value, "confidence": sure, "reason": "Read from document"}

    # odometer: read straight from the photo that shows it
    best = max(
        (ss.get("ai_results", {}).get(p["id"], {}) for p in ss.photo_items),
        key=lambda res: res.get("odometer", 0) and res.get("confidence", 0),
        default={},
    )
    if best.get("odometer"):
        found["Basic Vehicle Detail_Odometer Reading"] = {
            "value": best["odometer"], "confidence": 0.85, "reason": "Read from the odometer photo",
        }
        ai_log.append({"field": "Basic Vehicle Detail / Odometer Reading", "answer": str(best["odometer"]),
                       "confidence": 0.85, "status": "Answered (read from the odometer photo)"})

    ai_labels = {c: {f[0] for f in fs} for c, fs in ai.fillable_fields().items()}
    rows = {row["field"]: dict(row) for row in ai_log}

    for document in ss.documents:
        read = ss.get("ai_results", {}).get(f"doc:{document['id']}")
        if read:
            for label, category, value in (
                ("Chassis Number", "Documentation", read.get("chassis")),
                ("Engine Number", "Documentation", read.get("engine")),
                ("Reg. No", "Basic Vehicle Detail", read.get("reg_no")),
            ):
                if value:
                    rows[f"{category} / {label}"] = {
                        "field": f"{category} / {label}", "answer": value,
                        "confidence": 0.9 if read["quality"] == "good" else 0.75,
                        "status": "Answered (read from a document)",
                    }

    suggestions = ss.setdefault("ai_form", {})
    previous = dict(suggestions)
    suggestions.clear()
    filled = left = defaulted = 0
    use_defaults = bool(RULES["ai_fallback"])

    for category, fields in CATEGORIES.items():
        for label, field_type, options in fields:
            key = f"{category}_{label}"
            extra = ai.EXTRA_DEFAULTS.get(key)
            row = rows.setdefault(f"{category} / {label}", {
                "field": f"{category} / {label}", "answer": "", "confidence": 0.0,
                "status": "Not returned by the AI",
            }) if (label in ai_labels.get(category, ()) or extra) else None
            item = found.get(key)
            rule = rules.field_rule(RULES, category, label)
            current = ss.get(key, ss.form_store.get(key))
            # a value the AI put in last time and nobody changed can be redone
            owned = key in previous and current == previous[key]["value"] and not previous[key].get("mismatch")
            blank = owned or field_is_blank(field_type, options, current)

            # "replace what is already filled": a sure answer from the photos beats an old entry
            # (the Reg. No is never replaced, a mismatch is reported instead)
            if (replace and not blank and item and label != "Reg. No"
                    and item["confidence"] >= min_conf and item["value"] != current):
                blank = True

            if row is None:
                continue

            if rule["locked"] and not auth.is_manager(current_role):
                row["status"] = "Skipped: locked"
                continue

            # the number plate in the photos does not match the Reg. No typed in
            if item and label == "Reg. No" and not blank:
                if _plate(item["value"]) != _plate(current) and item["confidence"] >= 0.5:
                    suggestions[key] = {**item, "mismatch": True}
                    row["status"] = "Warning: differs from the Reg. No in the form"
                else:
                    row["status"] = "Matches the Reg. No in the form"
                continue

            if not blank:
                row["status"] = "Skipped: already filled"
                continue

            standin = None
            if use_defaults and field_type == "select":
                standin = extra or ai.fallback_value(options)

            if item and item["confidence"] >= min_conf:
                suggestions[key] = item
                ss[key] = item["value"]
                ss.form_store[key] = item["value"]
                filled += 1
                row["status"] = "Filled"
            elif standin:
                # nothing sure from the photos: use the default for now
                suggestions[key] = {
                    "value": standin, "confidence": item["confidence"] if item else 0.0,
                    "reason": "Default", "default": True,
                    "alt": item["value"] if item else "",
                }
                ss[key] = standin
                ss.form_store[key] = standin
                defaulted += 1
                row["status"] = f"Default {standin}" + (
                    f" (AI said {item['value']} but only {int(item['confidence'] * 100)}% sure)" if item else ""
                )
            elif item:
                suggestions[key] = item
                left += 1
                row["status"] = f"Left empty: only {int(item['confidence'] * 100)}% sure (needs {int(min_conf * 100)}%)"
            else:
                row["status"] = "Left empty: the AI could not decide"

    ss["ai_log"] = [
        {"Field": r["field"], "AI answer": r["answer"],
         "Sure": f"{int(r['confidence'] * 100)}%" if r["answer"] else "", "Result": r["status"]}
        for r in rows.values()
    ]

    db.save_form_ai(CASE_KEY, suggestions)

    return {
        "filled": filled, "unsure": left, "defaulted": defaulted, "skipped": skipped,
        "used": (len(ss.photo_items), len(ss.documents), len(ss.videos)),
        "errors": errors + more,
    }


def run_ai_files(kind, recheck=False):
    """AI check for documents ("doc") or videos ("vid"). Suggestions only."""
    ss = st.session_state
    results = ss.setdefault("ai_results", {})
    items = ss.documents if kind == "doc" else ss.videos
    todo = [i for i in items if recheck or f"{kind}:{i['id']}" not in results]

    if not todo:
        return []

    bar = CarProgress("AI is checking...", "files")
    func = (lambda d: ai.analyze_document(d, DOCUMENT_TYPES + (AI_PHOTO_TAGS if d.get("is_image") else []))) if kind == "doc" else ai.analyze_video
    new, errors = ai.analyze_items(
        todo, func,
        progress=lambda done, total: bar.progress(done / total, text=f"Checked {done} of {total}"),
    )
    bar.empty()

    keyed = {f"{kind}:{i}": res for i, res in new.items()}
    results.update(keyed)
    db.save_photo_ai(CASE_KEY, keyed)

    if kind == "doc":
        for document in ss.documents:
            found = new.get(document["id"])
            key = f"doc_type_{document['id']}"

            if (
                found and found["doc_type"] != "Select Type"
                and found["confidence"] >= ai.MIN_CONFIDENCE
                and ss.get(key, "Select Type") == "Select Type"
            ):
                ss[key] = found["doc_type"]

        persist_media()

    return errors


def delete_video(video_id):
    st.session_state.get("ai_results", {}).pop(f"vid:{video_id}", None)
    db.delete_photo_ai(CASE_KEY, [f"vid:{video_id}"])
    st.session_state.videos = [
        item for item in st.session_state.videos
        if item["id"] != video_id
    ]
    persist_media()


def toggle_images():
    st.session_state.images_collapsed = not st.session_state.images_collapsed


def delete_all(kind):
    """Remove every photo / video / document at once (after confirmation)."""
    ss = st.session_state

    if kind == "photos":
        for photo in ss.photo_items:
            ss.pop(f"photo_tag_{photo['id']}", None)
        ss.photo_items = []
        ss["editor_photo_id"] = None
        ss["ai_results"] = {}
        db.delete_photo_ai(CASE_KEY)

    elif kind == "videos":
        gone = [f"vid:{v['id']}" for v in ss.videos]
        ss.videos = []
        for _k in gone:
            ss.get("ai_results", {}).pop(_k, None)
        db.delete_photo_ai(CASE_KEY, gone)

    elif kind == "documents":
        for doc in ss.documents:
            ss.pop(f"doc_type_{doc['id']}", None)
        gone = [f"doc:{d['id']}" for d in ss.documents]
        ss.documents = []
        for _k in gone:
            ss.get("ai_results", {}).pop(_k, None)
        db.delete_photo_ai(CASE_KEY, gone)

    ss[f"confirm_delete_all_{kind}"] = False
    persist_media()


def ask_delete_all(kind, ask):
    st.session_state[f"confirm_delete_all_{kind}"] = ask


def delete_all_bar(kind, count, label):
    """'Delete All' button with a Yes / Cancel confirmation step."""

    if count == 0:
        return

    confirm_key = f"confirm_delete_all_{kind}"

    if not st.session_state.get(confirm_key, False):

        st.button(
            f"🗑 Delete All {label} ({count})",
            key=f"delete_all_{kind}",
            on_click=ask_delete_all,
            args=(kind, True)
        )

    else:

        st.warning(f"Delete all {count} {label.lower()}? This cannot be undone.")

        yes_col, no_col, _ = st.columns([1, 1, 2])

        with yes_col:
            st.button(
                "Yes, delete all",
                key=f"delete_all_yes_{kind}",
                type="primary",
                on_click=delete_all,
                args=(kind,)
            )

        with no_col:
            st.button(
                "Cancel",
                key=f"delete_all_no_{kind}",
                on_click=ask_delete_all,
                args=(kind, False)
            )


def delete_document(document_id):
    st.session_state.get("ai_results", {}).pop(f"doc:{document_id}", None)
    db.delete_photo_ai(CASE_KEY, [f"doc:{document_id}"])
    st.session_state.documents = [
        item for item in st.session_state.documents
        if item["id"] != document_id
    ]
    persist_media()


def collect_form():
    """Every form value: remembered ones + the category currently open."""
    data = dict(st.session_state.form_store)

    for key in FORM_KEYS:
        if key in st.session_state:
            data[key] = st.session_state[key]

    if "refurb_items" in st.session_state.form_store:
        data["refurb_items"] = st.session_state.form_store["refurb_items"]

    return data


def has_profile_photo():
    ss = st.session_state
    return any(ss.get(f"photo_tag_{p['id']}", p.get("tag")) == "Profile Photo" for p in ss.photo_items)


def approval_problems(remarks):
    """Text listing what is still missing before the QC can be approved."""
    ss = st.session_state
    lines = []

    missing = rules.missing_fields(RULES, collect_form())

    for category, labels in missing.items():
        lines.append(f"- **{category}:** " + ", ".join(labels))

    for count, minimum, name in (
        (len(ss.photo_items), RULES["min_photos"], "photo"),
        (len(ss.videos), RULES["min_videos"], "video"),
        (len(ss.documents), RULES["min_documents"], "document"),
    ):
        if count < minimum:
            lines.append(f"- **Images:** upload at least {minimum} {name}(s) (now {count})")

    if RULES["profile_photo_required"] and ss.photo_items and not has_profile_photo():
        lines.append("- **Photos:** tag one photo as **Profile Photo** (it is the cover photo of the report)")

    if RULES["approve_remarks_required"] and not remarks:
        lines.append("- **Decision Remarks** are required to approve")

    if not lines:
        return ""

    return "Please complete the following before approving:\n" + "\n".join(lines)


def set_decision(status):
    """Validate, update the status, and save everything to the database."""

    # This runs as an on_click callback, which fires before this rerun's
    # own sync_form_state() has had a chance to run. Re-sync here first so
    # collect_form() below can never read a stale/half-updated form_store.
    sync_form_state()

    ss = st.session_state
    ss["decision_message"] = ("", "")

    if status in ("Draft Saved", "Approved"):
        ss["show_gaps"] = True

    remarks = str(ss.get("hold_remarks") or "").strip()

    if status in ("Hold", "Rejected") and not remarks:
        ss["decision_message"] = (
            "error",
            "Please enter the reason in the Decision Remarks box first."
        )
        return

    if status == "Approved":
        problems = approval_problems(remarks)

        if problems:
            ss["decision_message"] = ("error", problems)
            return

    if status == "Draft Saved":
        # A draft never undoes a final decision.
        stored_status = (
            ss.qc_status if ss.qc_status in db.FINAL_STATUSES else "Draft"
        )
    else:
        stored_status = status
        ss.qc_status = status

    if status == "Draft Saved" and ss.qc_status not in db.FINAL_STATUSES:
        ss.qc_status = "Draft Saved"

    ss.saved_at = datetime.now().strftime("%d-%m-%Y %I:%M %p")

    db.save_case(
        case_key=CASE_KEY,
        reg_no=reg_no,
        status=stored_status,
        form=collect_form(),
        photos=ss.photo_items,
        videos=ss.videos,
        documents=[
            {**doc, "doc_type": ss.get(f"doc_type_{doc['id']}", "Select Type")}
            for doc in ss.documents
        ],
        by_user=current_user or (qc_agent if qc_agent != "Unassigned" else "QC Executive"),
        remarks=remarks,
        updated_at=ss.saved_at,
    )

    ss["decision_message"] = ("success", f"Saved: {stored_status}.")


OWNER_ORDINALS = [
    "First", "Second", "Third", "Fourth", "Fifth", "Sixth", "Seventh", "Eighth",
]


def _blank(key):
    ss = st.session_state
    value = ss.get(key, ss.form_store.get(key))
    return value in (None, "", "Select", 0)


def _to_date(text):
    try:
        return datetime.strptime(text, "%d-%m-%Y").date()
    except (TypeError, ValueError):
        return None


def _option_for(value, options):
    """The dropdown option that matches a text from Vahan, or None."""
    low = str(value).strip().lower()
    for option in options:
        if option != "Select" and option.lower() == low:
            return option
    for option in options:  # e.g. "PETROL/CNG" -> "CNG"
        if option not in ("Select", "Other") and option.lower() in low:
            return option
    return None


def fetch_vahan():
    """Fetch the RTO record and fill the report's Vahan fields + empty QC fields.

    The Vahan fields are always refreshed. QC form fields are filled only when
    they are still empty, so nothing an executive typed is overwritten.
    """

    ss = st.session_state
    ss["vahan_message"] = ("", "")

    if vahan is None:
        ss["vahan_message"] = ("error", "components/vahan.py is missing.")
        return

    try:
        result = vahan.fetch(reg_no)
    except vahan.VahanError as error:
        ss["vahan_message"] = ("error", str(error))
        return
    except Exception as error:  # never break the page because of a lookup
        ss["vahan_message"] = ("error", f"Vahan lookup failed: {error}")
        return

    data = result["data"]
    store = ss.form_store

    # ---- fields printed on the report's Vahan page (always refreshed) ----
    report_values = {
        f"vahan_{label}": data[key]
        for key, label in vahan.VAHAN_LABELS.items()
        if data.get(key)
    }
    report_values["vahan__fetched_at"] = datetime.now().strftime("%d-%m-%Y %I:%M %p")
    report_values["vahan__source"] = result["source"]

    for key, value in report_values.items():
        ss[key] = value
        store[key] = value

    # ---- QC form fields (only when empty) ----
    fill = {}  # key -> value

    def put(category, label, value):
        if value not in (None, ""):
            fill[f"{category}_{label}"] = value

    basic = "Basic Vehicle Detail"
    options = {label: opts for label, _, opts in CATEGORIES[basic] if opts}

    put(basic, "Manufacturing Date", _to_date(data.get("mfg_date")))
    put(basic, "Registration Date", _to_date(data.get("reg_date")))
    put(basic, "RTO", data.get("rto"))
    put(basic, "Displacement", data.get("cc"))

    if result.get("owner_count"):
        n = result["owner_count"]
        put(basic, "No of Owners", OWNER_ORDINALS[n - 1] if n <= 8 else "Eighth+")

    put(basic, "Fuel Type", _option_for(data.get("fuel"), options["Fuel Type"]))

    maker_model = data.get("maker_model", "")
    makes = sorted(
        (m for m in MAKE_OPTIONS if m != "Select"), key=len, reverse=True
    )
    for make in makes:
        if maker_model.lower().startswith(make.lower()):
            put(basic, "Make", make)
            put(basic, "Model", maker_model[len(make):].strip().title())
            break

    put("Documentation", "Chassis Number", data.get("chassis"))
    put("Documentation", "Engine Number", data.get("engine"))

    financed = result.get("financed")
    if financed is None and data.get("financer"):
        financed = True
    if financed is not None:
        put("Documentation", "Is the car under Hypothecation", "Yes" if financed else "No")

    # The Make list has no "Select" entry, so an untouched Make shows the first
    # option (Audi). Treat that as empty while the Model is still empty.
    make_key = f"{basic}_Make"
    model_key = f"{basic}_Model"
    make_untouched = (
        ss.get(make_key, store.get(make_key)) in (None, MAKE_OPTIONS[0])
        and _blank(model_key)
    )

    filled = 0
    for key, value in fill.items():
        if _blank(key) or (key == make_key and make_untouched):
            ss[key] = value
            store[key] = value
            filled += 1

    ss["vahan_message"] = (
        "success",
        f"Vahan details fetched: {len(report_values) - 2} report fields, "
        f"{filled} empty QC field(s) filled. Please review them."
        + (" (TEST DATA - not real RTO data)" if result["source"] == "mock" else ""),
    )


def finish_inspection():
    # Persist to the database before collapsing the last open category.
    # Every other category transition (Next/Previous/toggle) autosaves;
    # Finish Inspection was the one place that didn't, leaving the last
    # category's edits resting only in memory until Draft/Approve.
    db.autosave_form(CASE_KEY, collect_form())
    st.session_state.active_category = None
    st.session_state.inspection_finished = True
    st.session_state["show_gaps"] = True


def untagged_css():
    """Thin red border on every photo / document that still has no tag, after Finish / Save / Approve."""
    if not st.session_state.get("show_gaps"):
        return ""

    ss = st.session_state
    rules_css = []

    for photo in ss.photo_items:
        if ss.get(f"photo_tag_{photo['id']}", photo.get("tag", "Select Part")) == "Select Part":
            rules_css.append(f".st-key-card_ph_{photo['id']}.st-key-card_ph_{photo['id']}")

    for document in ss.documents:
        if ss.get(f"doc_type_{document['id']}", "Select Type") == "Select Type":
            rules_css.append(f".st-key-card_doc_{document['id']}.st-key-card_doc_{document['id']}")

    if not rules_css:
        return ""

    return "<style>" + ",".join(rules_css) + "{border:1px solid #dc2626 !important;}</style>"


def run_ai_remarks():
    """Write a short remark for each section and one overall remark. Only empty
    boxes (or boxes still holding the AI's own unchanged text) are written."""
    ss = st.session_state
    values = collect_form()
    written = ss.setdefault("ai_remarks", {})

    # values that are only a stand-in default are not confirmed facts
    unverified = {
        key for key, item in ss.get("ai_form", {}).items()
        if item.get("default") and values.get(key) == item["value"]
    }

    def facts_of(category, fields):
        out = []

        for label, field_type, _options in fields:
            key = f"{category}_{label}"
            value = values.get(key)

            if key in unverified or field_type == "textarea" or not rules.is_filled(field_type, value):
                continue

            if field_type == "checkbox":
                value = "Yes"

            out.append((label, str(value)))

        return out

    sections = []

    for category, fields in CATEGORIES.items():
        if category == "Recommendation":
            continue

        facts = facts_of(category, fields)
        pictures = (
            ai.photos_for(category, hinted_photos(), [], (), tagged_only=True)[:4]
            if category in ai.CATEGORY_PHOTOS else []
        )

        if facts or pictures:
            sections.append({"category": category, "facts": facts, "pictures": pictures})

    vehicle = " ".join(
        str(values.get(f"Basic Vehicle Detail_{label}") or "")
        for label in ("Make", "Model", "Version")
    ).strip()
    odometer = values.get("Basic Vehicle Detail_Odometer Reading")
    fuel = values.get("Basic Vehicle Detail_Fuel Type")
    vehicle += (f", {odometer} km" if odometer else "") + (f", {fuel}" if fuel and fuel != "Select" else "")

    results = ss.get("ai_results", {})
    concerns = []

    for photo in ss.photo_items:
        res = results.get(photo["id"])
        tag = photo.get("tag", "Select Part")

        # a note from a photo the AI thinks shows another part than its tag would mislead
        if res and res.get("damage") and res.get("note") and not ai.tag_conflict(res, tag):
            concerns.append(f"{tag}: {res['note']}" if tag != "Select Part" else res["note"])

    concerns += [
        res["note"] for key, res in results.items()
        if str(key).startswith("vid:") and res.get("damage") and res.get("note")
    ]
    concerns = concerns[:8]

    bar = CarProgress("AI is writing the remarks...", "remarks")
    texts, overall, errors = ai.write_remarks(
        sections, vehicle.strip(", "), concerns, str(values.get("Recommendation_Overall Condition") or ""),
        progress=lambda done, total: bar.progress(done / total, text=f"Section {done} of {total}"),
        limits=[f"No photo of: {view}" for view in missing_images()],
    )
    bar.empty()

    targets = {f"remarks_{category}": text for category, text in texts.items()}

    if overall:
        targets["Recommendation_Comments"] = overall

    done = kept = 0

    for key, text in targets.items():
        current = str(ss.get(key, ss.form_store.get(key)) or "").strip()

        if current and current != written.get(key) and not ss.get("ai_replace", True):
            kept += 1      # the executive wrote it and "replace" is off: do not overwrite
            continue

        ss[key] = text
        ss.form_store[key] = text
        written[key] = text
        done += 1

    db.save_remarks(CASE_KEY, written)
    return {"done": done, "kept": kept, "errors": errors}


# One button does everything: tag photos, read documents, fill the form, write
# the remarks. It runs here, before any form widget is drawn, because it sets
# the values of those widgets.
sort_media()

CHECK_SPANS = {"photos": (0.0, 0.6), "files": (0.6, 1.0)}


def request_check(again):
    st.session_state["ai_check_pending"] = "again" if again else "new"


def run_check_all(again):
    """One drive of the car: photos, then documents, then videos. Suggestions only."""
    errors = []
    errors += run_ai_check(recheck_all=again)[0]
    errors += run_ai_files("doc", recheck=again)
    errors += run_ai_files("vid", recheck=again)
    return errors


_mode = st.session_state.pop("ai_check_pending", None)

if _mode and ai.is_configured():
    st.session_state["race_on"] = True
    st.session_state["race_spans"] = CHECK_SPANS

    try:
        st.session_state["ai_errors"] = run_check_all(_mode == "again")
    finally:
        st.session_state.pop("race_on", None)
        st.session_state.pop("race_spans", None)
        finish_race()

    sort_media()

if st.session_state.pop("ai_fill_pending", False):
    st.session_state["race_on"] = True

    try:
        st.session_state["ai_fill_report"] = run_ai_fill()
        st.session_state["ai_remarks_report"] = run_ai_remarks()
    finally:
        st.session_state.pop("race_on", None)
        finish_race()

    db.autosave_form(CASE_KEY, collect_form())


# =========================================================
# PAGE
# =========================================================

with st.container(key="ws_root"):

    # -----------------------------------------------------
    # HEADER
    # -----------------------------------------------------

    header_col1, header_col2 = st.columns([4, 1])

    with header_col1:
        st.markdown(
            '<div class="page-title">Vehicle Inspection Workspace</div>',
            unsafe_allow_html=True
        )
        st.markdown(
            '<div class="page-subtitle">Vehicle inspection and quality control panel</div>',
            unsafe_allow_html=True
        )

    with header_col2:
        st.markdown(
            f"""
            <div style="text-align:right;padding-top:8px;">
                <span class="status-pill">{html.escape(st.session_state.qc_status)}</span>
            </div>
            """,
            unsafe_allow_html=True
        )

    if not HAS_VEHICLE:
        st.info(
            "No vehicle was passed in the link, so demo details are shown. "
            "Open a vehicle from the QC Portal with the Open QC button."
        )

    # -----------------------------------------------------
    # VEHICLE INFORMATION STRIP
    # -----------------------------------------------------

    strip_fields = [
        ("REGISTRATION NO.", reg_no),
        ("VEHICLE TYPE", vehicle_type),
        ("DEALER", dealer),
        ("CE NAME", ce_name),
        ("CITY", city),
        ("LOAN NUMBER", loan_no),
        ("PRODUCT", product_type),
        ("REQUEST DATE", request_date_text),
        ("BUSINESS TYPE", business_type),
        ("QC AGENT", qc_agent),
    ]

    with st.container(key="ws_vehicle_strip", border=True):

        for row_start in (0, 5):

            strip_columns = st.columns(5)

            for col, (label, value) in zip(
                strip_columns, strip_fields[row_start:row_start + 5]
            ):
                with col:
                    st.markdown(
                        f"""
                        <div class="detail-label">{html.escape(str(label))}</div>
                        <div class="detail-value">{html.escape(str(value))}</div>
                        """,
                        unsafe_allow_html=True
                    )

    # -----------------------------------------------------
    # TWO PANEL LAYOUT (each panel scrolls on its own)
    # -----------------------------------------------------

    st.button(
        "◀ Hide Image Manager"
        if not st.session_state.images_collapsed
        else "▶ Show Image Manager",
        key="ws_toggle_images",
        on_click=toggle_images
    )

    if st.session_state.images_collapsed:

        # Image Manager is kept (hidden) so nothing is lost; the QC form
        # takes the full width. The divider hides itself automatically.
        left_panel = st.container(key="ws_hidden")
        right_panel = st.container(key="ws_full")

    else:

        with st.container(key="ws_split"):
            left_panel, right_panel = st.columns([1, 1.15], gap="large")

    # loads the divider script into the page (same place in both layouts)
    with st.container(key="ws_js"):
        components.html(SPLITTER_JS, height=1)

    # =====================================================
    # LEFT PANEL - IMAGE MANAGER
    # =====================================================

    with left_panel:

        with st.container(key="media_panel"):

            st.markdown(
                '<div class="panel-title">Image Manager</div>',
                unsafe_allow_html=True
            )

            st.markdown(
                '<div class="panel-subtitle">Vehicle Photos | Videos | Documents</div>',
                unsafe_allow_html=True
            )

            _all_items = (
                [("photo", p) for p in st.session_state.photo_items]
                + [("doc", d) for d in st.session_state.documents]
                + [("vid", v) for v in st.session_state.videos]
            )

            if _all_items and ai.is_configured():
                _res = st.session_state.get("ai_results", {})
                _new = sum(
                    (_i["id"] not in _res or "profile_score" not in _res[_i["id"]]) if _kind == "photo"
                    else (f"{_kind}:{_i['id']}" not in _res)
                    for _kind, _i in _all_items
                )
                c1, c2 = st.columns([2, 3], vertical_alignment="center")

                c1.button(
                    f"🤖 Check all images with AI ({_new} new)" if _new else "🤖 Check all images again",
                    key="ai_check_all", width="stretch",
                    on_click=request_check, args=(_new == 0,),
                )
                c2.caption(
                    f"Photos, documents and videos in one go ({ai.provider_label()}). "
                    "AI suggestions only: you decide what is correct."
                )

                for _error in st.session_state.pop("ai_errors", []):
                    show_notice("error", "AI check problem", _error)

                show_insights()

            if _all_items and not ai.is_configured():
                st.caption(
                    "🤖 AI check is off: OPENAI_API_KEY is not set. Set it in the "
                    "terminal that starts Streamlit, then restart Streamlit."
                )

            photo_tab, video_tab, document_tab = st.tabs([
                "📷 Photos",
                "🎥 Videos",
                "📄 Documents"
            ])

            # -------------------------------------------------
            # PHOTOS
            # -------------------------------------------------

            with photo_tab:

                st.markdown(
                    f"**Uploaded Photos ({len(st.session_state.photo_items)})**"
                )

                delete_all_bar("photos", len(st.session_state.photo_items), "Photos")

                if RULES["profile_photo_required"] and st.session_state.photo_items and not has_profile_photo():
                    show_closable("profile", "warning", "Profile Photo required",
                                  "Tag one photo as **Profile Photo**. It becomes the cover photo of the report.")

                ai_results = st.session_state.get("ai_results", {})

                if st.session_state.photo_items and ai_results:
                    seen = [ai_results[p["id"]] for p in st.session_state.photo_items if p["id"] in ai_results]
                    attention = sum(1 for res in seen if ai.needs_attention(res))
                    st.markdown(
                        f"**AI check:** {len(seen)} of {len(st.session_state.photo_items)} photos checked, "
                        + (f"**{attention} need your attention**" if attention else "none need attention")
                    )

                if st.session_state.photo_items and RULES["required_images"]:
                    gaps = missing_images()
                    profile_alert = RULES["profile_photo_required"] and not has_profile_photo()

                    if profile_alert:
                        gaps = [g for g in gaps if g != "Profile Photo"]

                    if gaps:
                        show_closable("required", "warning", "Required images missing",
                                      "Nothing is tagged for: " + ", ".join(gaps)
                                      + ". This is a warning only, you can still decide.")
                    elif not profile_alert:
                        show_notice("success", "All required images covered")

                with st.expander("＋ Add Photos", expanded=False):

                    uploaded_photos = st.file_uploader(
                        "Select inspection photos",
                        type=["jpg", "jpeg", "png", "webp"],
                        accept_multiple_files=True,
                        key=f"photos_upload_{st.session_state.photo_uploader_nonce}"
                    )

                    if uploaded_photos:

                        existing_ids = {
                            item["id"] for item in st.session_state.photo_items
                        }

                        for uploaded_photo in uploaded_photos:

                            image_bytes = uploaded_photo.getvalue()
                            photo_id = hashlib.md5(image_bytes).hexdigest()

                            if photo_id in existing_ids:
                                continue

                            try:
                                exif_json = extract_photo_exif(image_bytes)

                                image = ImageOps.exif_transpose(
                                    Image.open(io.BytesIO(image_bytes))
                                ).convert("RGB")

                                st.session_state.photo_items.append({
                                    "id": photo_id,
                                    "name": uploaded_photo.name,
                                    "image_bytes": image_to_bytes(image),
                                    "original_bytes": image_to_bytes(image),
                                    "thumb": make_thumbnail(image),
                                    "tag": "Select Part",
                                    "exif_json": exif_json,
                                })

                                existing_ids.add(photo_id)

                            except Exception:
                                st.error(f"Could not read {uploaded_photo.name}")

                        # A fresh uploader key empties the uploader, so a photo
                        # deleted later cannot be re-added by the old selection.
                        persist_media()
                        st.session_state.photo_uploader_nonce += 1
                        st.rerun()

                photos = st.session_state.photo_items

                if not photos:
                    st.info("No photos uploaded yet. Click Add Photos to upload.")

                else:

                    with st.container(key="css_thumbs_photos"):
                        st.markdown(
                            "<style>"
                            + "".join(thumb_css("ph", item) for item in photos)
                            + "".join(
                                f".st-key-card_ph_{item['id']}{{border-color:#f59e0b !important;}}"
                                for item in photos
                                if ai.needs_attention(st.session_state.get("ai_results", {}).get(item["id"]))
                            )
                            + "</style>",
                            unsafe_allow_html=True
                        )

                    st.markdown(untagged_css(), unsafe_allow_html=True)

                    # Cards flow into as many columns as the panel width allows.
                    with st.container(key="grid_photos"):

                        for photo in photos:

                            with st.container(border=True, key=f"card_ph_{photo['id']}"):

                                name_col, delete_col = st.columns([3, 2])

                                with name_col:
                                    st.caption(photo["name"])

                                with delete_col:
                                    st.button(
                                        "✕",
                                        key=f"delete_photo_{photo['id']}",
                                        on_click=delete_photo,
                                        args=(photo["id"],)
                                    )

                                thumb_button("ph", photo, photo["id"])

                                current_tag = photo.get("tag", "Select Part")

                                tag_key = f"photo_tag_{photo['id']}"
                                st.session_state.setdefault(
                                    tag_key,
                                    current_tag if current_tag in PHOTO_CHOICES else "Select Part",
                                )

                                if st.session_state.get(tag_key) not in PHOTO_CHOICES:
                                    st.session_state[tag_key] = "Select Part"

                                photo["tag"] = st.selectbox(
                                    "Vehicle Part",
                                    PHOTO_CHOICES,
                                    key=tag_key,
                                    format_func=photo_choice_label,
                                    on_change=mark_manual,
                                    args=(photo["id"],),
                                    label_visibility="collapsed"
                                )

                                if photo["tag"] != "Select Part":
                                    st.caption(f"🏷️ **{photo['tag']}**")   # the dropdown cuts long names off

                                result = st.session_state.get("ai_results", {}).get(photo["id"])
                                # a tag the executive chose by hand is final: no "AI sees ..." disagreement text
                                by_hand = photo["id"] in st.session_state.get("manual_tags", ())
                                note = ai.badge(result, result["part"] if by_hand and result else photo.get("tag", ""))

                                if note:
                                    st.caption(note)

            # -------------------------------------------------
            # VIDEOS
            # -------------------------------------------------

            with video_tab:

                delete_all_bar("videos", len(st.session_state.videos), "Videos")

                if st.session_state.videos and ai.is_configured() and not ai.video_supported():
                    show_notice("warning", "Video check unavailable",
                                "Video check needs ffmpeg. Install it with: sudo apt install ffmpeg")

                uploaded_videos = st.file_uploader(
                    "Upload inspection videos",
                    type=["mp4", "mov", "avi", "mkv"],
                    accept_multiple_files=True,
                    key=f"videos_upload_{st.session_state.video_uploader_nonce}"
                )

                if uploaded_videos:

                    existing_ids = {item["id"] for item in st.session_state.videos}

                    for uploaded_video in uploaded_videos:

                        video_bytes = uploaded_video.getvalue()
                        video_id = hashlib.md5(video_bytes).hexdigest()

                        if video_id not in existing_ids:
                            st.session_state.videos.append({
                                "id": video_id,
                                "name": uploaded_video.name,
                                "bytes": video_bytes
                            })
                            existing_ids.add(video_id)

                    persist_media()
                    st.session_state.video_uploader_nonce += 1
                    st.rerun()

                if st.session_state.videos:

                    for video in st.session_state.videos:

                        with st.container(border=True):

                            name_col, delete_col = st.columns([4, 1])

                            with name_col:
                                st.markdown(f"**{video['name']}**")

                            with delete_col:
                                st.button(
                                    "✕",
                                    key=f"delete_video_{video['id']}",
                                    help="Delete video",
                                    on_click=delete_video,
                                    args=(video["id"],)
                                )

                            st.video(video["bytes"])

                            _note = ai.video_badge(
                                st.session_state.get("ai_results", {}).get(f"vid:{video['id']}")
                            )

                            if _note:
                                st.caption(_note)

                else:
                    st.info("No videos uploaded yet.")

            # -------------------------------------------------
            # DOCUMENTS
            # -------------------------------------------------

            with document_tab:

                delete_all_bar("documents", len(st.session_state.documents), "Documents")

                uploaded_documents = st.file_uploader(
                    "Upload vehicle documents",
                    type=["pdf", "jpg", "jpeg", "png"],
                    accept_multiple_files=True,
                    key=f"documents_upload_{st.session_state.document_uploader_nonce}"
                )

                if uploaded_documents:

                    existing_ids = {item["id"] for item in st.session_state.documents}

                    for uploaded_document in uploaded_documents:

                        document_bytes = uploaded_document.getvalue()
                        document_id = hashlib.md5(document_bytes).hexdigest()

                        if document_id not in existing_ids:
                            st.session_state.documents.append({
                                "id": document_id,
                                "name": uploaded_document.name,
                                "bytes": document_bytes,
                                "is_image": uploaded_document.name.lower().endswith(
                                    (".jpg", ".jpeg", ".png")
                                )
                            })
                            existing_ids.add(document_id)

                    persist_media()
                    st.session_state.document_uploader_nonce += 1
                    st.rerun()

                if st.session_state.documents:

                    all_documents = st.session_state.documents

                    # Images first, PDFs below them.
                    sections = [
                        ("Images", "images",
                         [d for d in all_documents if d.get("is_image")]),
                        ("PDF Documents", "pdfs",
                         [d for d in all_documents if not d.get("is_image")]),
                    ]

                    viewable_ids = set()

                    for _title, _key, docs in sections:
                        for document in docs:
                            if document.get("is_image"):
                                ensure_image_fields(document)
                                viewable_ids.add(document["id"])
                            elif ensure_pdf_fields(document):
                                viewable_ids.add(document["id"])

                    with st.container(key="css_thumbs_documents"):
                        st.markdown(
                            "<style>"
                            + "".join(
                                thumb_css("doc", d)
                                for d in all_documents if d["id"] in viewable_ids
                            )
                            + "</style>",
                            unsafe_allow_html=True
                        )

                    st.markdown(untagged_css(), unsafe_allow_html=True)

                    for section_title, section_key, docs in sections:

                        if not docs:
                            continue

                        st.markdown(
                            f'<div class="doc-section-title">{section_title} ({len(docs)})</div>',
                            unsafe_allow_html=True
                        )

                        with st.container(key=f"grid_docs_{section_key}"):

                            for document in docs:

                                is_image = bool(document.get("is_image"))
                                viewable = document["id"] in viewable_ids
                                editor_id = ("doc:" if is_image else "pdf:") + document["id"]

                                with st.container(border=True, key=f"card_doc_{document['id']}"):

                                    name_col, delete_col = st.columns([3, 2])

                                    with name_col:
                                        st.caption(document["name"])

                                    with delete_col:
                                        st.button(
                                            "✕",
                                            key=f"delete_document_{document['id']}",
                                            on_click=delete_document,
                                            args=(document["id"],)
                                        )

                                    if viewable:
                                        thumb_button("doc", document, editor_id)
                                    else:
                                        st.info(
                                            "PDF preview unavailable."
                                            if HAS_PDF else
                                            "Install PyMuPDF to preview PDFs."
                                        )

                                    if not is_image and viewable:
                                        st.caption(f"PDF · {document['page_count']} page(s)")

                                    if not is_image:

                                        view_col, download_col = st.columns(2)

                                        with view_col:
                                            if viewable:
                                                st.button(
                                                    "👁 View",
                                                    key=f"view_pdf_{document['id']}",
                                                    on_click=open_editor,
                                                    args=(editor_id,),
                                                    width="stretch"
                                                )

                                        with download_col:
                                            st.download_button(
                                                "⬇",
                                                document["bytes"],
                                                file_name=document["name"],
                                                key=f"download_{document['id']}",
                                                help="Download",
                                                width="stretch"
                                            )

                                    if st.session_state.get(f"doc_type_{document['id']}") not in doc_choices(document):
                                        st.session_state[f"doc_type_{document['id']}"] = "Select Type"

                                    st.selectbox(
                                        "Document Type",
                                        doc_choices(document),
                                        key=f"doc_type_{document['id']}",
                                        format_func=doc_choice_label,
                                        label_visibility="collapsed"
                                    )

                                    _kind = st.session_state.get(f"doc_type_{document['id']}", "Select Type")

                                    if _kind != "Select Type":
                                        st.caption(f"🏷️ **{_kind}**")

                                    _note = ai.document_badge(
                                        st.session_state.get("ai_results", {}).get(f"doc:{document['id']}")
                                    )

                                    if _note:
                                        st.caption(_note)

                else:
                    st.info("No documents uploaded yet.")

    # =====================================================
    # RIGHT PANEL - QC CATEGORIES
    # =====================================================

    with right_panel:

        with st.container(key="qc_panel"):

            title_col, vahan_col = st.columns([3, 1], vertical_alignment="center")

            with title_col:
                st.markdown(
                    '<div class="panel-title">Vehicle QC Inspection</div>',
                    unsafe_allow_html=True
                )

            _report = st.session_state.pop("ai_fill_report", None)

            if _report:
                st.caption(
                    "Used: {} photo(s), {} document(s), {} video(s) from the Image Manager.".format(*_report["used"])
                )
                show_notice(
                    "success", "AI form fill complete",
                    f"AI filled {_report['filled']} field(s) from the photos. "
                    + (f"{_report['defaulted']} field(s) the photos could not decide were given a default "
                       "(Average, Ok, Good, Not Applicable or Not Available) for now. "
                       if _report["defaulted"] else "")
                    + (f"{_report['unsure']} more were uncertain and left empty (hint shown under the field). "
                       if _report["unsure"] else "")
                    + "Please check every one before approving."
                )
                if _report["skipped"]:
                    st.caption(
                        "No tagged photos for: " + ", ".join(_report["skipped"])
                        + ". Tag photos (or press Check photos with AI) and fill again."
                    )
                for _error in _report["errors"]:
                    show_notice("error", "AI check problem", _error)

                if st.session_state.get("ai_log"):
                    with st.expander("What the AI answered for each field"):
                        st.dataframe(st.session_state["ai_log"], hide_index=True, width="stretch")

            show_plate_alerts()
            show_parts_alert()
            show_forensics_alerts()

            _rem = st.session_state.pop("ai_remarks_report", None)

            if _rem:
                show_notice(
                    "success", "AI remarks written",
                    f"AI wrote {_rem['done']} remark(s), including the overall remark in "
                    "Recommendation > Comments."
                    + (f" {_rem['kept']} box(es) you wrote yourself were left unchanged." if _rem["kept"] else "")
                    + " Please read and edit them."
                )
                for _error in _rem["errors"]:
                    show_notice("error", "AI remark problem", _error)

            _tpa = db.get_tpa_submission(CASE_KEY)

            if _tpa:
                st.info(
                    f"Uploaded by TPA **{_tpa['tpa_name']}** on "
                    f"{_tpa['submitted_at']:%d-%m-%Y %I:%M %p}"
                    + (f"  \nTPA remarks: {_tpa['remarks']}" if _tpa["remarks"] else "")
                )

            with vahan_col:
                if ai.is_configured() and (
                    st.session_state.photo_items or st.session_state.documents or st.session_state.videos
                ):
                    if st.button(
                        "🤖 Fill form and write remarks",
                        key="ai_fill_form",
                        help="AI reads the photos, documents and videos, fills the empty fields and writes the remarks. You check and change everything.",
                        width="stretch",
                    ):
                        st.session_state["ai_fill_pending"] = True
                        st.rerun()

                    st.checkbox(
                        "Replace what is already filled",
                        value=True,
                        key="ai_replace",
                        help="On: where the AI is sure, it replaces old entries and old remarks. "
                             "Off: it only fills empty fields and keeps everything already written. "
                             "Locked fields and the Reg. No are never replaced.",
                    )

                st.button(
                    "Fetch Vahan",
                    icon=":material/sync:",
                    key="fetch_vahan",
                    on_click=fetch_vahan,
                    help="Fetch RC details from RTO / Vahan and fill the report",
                    width="stretch",
                )

            kind, message = st.session_state.get("vahan_message", ("", ""))

            if kind == "error":
                show_notice("error", "Vahan fetch failed", message)
            elif kind == "success":
                show_notice("success", "Vahan details fetched", message)

            fetched = [
                (label, st.session_state.get(f"vahan_{label}"))
                for label in VAHAN_FIELDS
                if st.session_state.get(f"vahan_{label}")
            ]

            if fetched:
                with st.expander(
                    "Vahan details "
                    f"(fetched {st.session_state.get('vahan__fetched_at', '')})"
                ):
                    st.markdown(
                        "\n".join(f"- **{label}:** {value}" for label, value in fetched)
                    )

            st.markdown(
                '<div class="panel-subtitle">Open a category to inspect. '
                'Only one category stays open at a time.</div>',
                unsafe_allow_html=True
            )

            category_names = list(CATEGORIES.keys())

            for index, (category, fields) in enumerate(CATEGORIES.items()):

                is_open = st.session_state.active_category == category

                left = rules.missing_count(RULES, collect_form(), category)
                note = f"   ·   {left} required left" if left else "   ✓"
                button_label = (
                    f"▼  {category}{note}" if is_open else f"▶  {category}{note}"
                )
                gap_mark = "_gap" if left and st.session_state.get("show_gaps") else ""

                if st.button(
                    button_label,
                    key=f"category_toggle_{index}" + ("_open" if is_open else "") + gap_mark,
                    width="stretch"
                ):
                    st.session_state.active_category = None if is_open else category
                    db.autosave_form(CASE_KEY, collect_form())
                    st.rerun()

                if is_open:

                    with st.container(key=f"category_body_{index}"):
                        render_category_fields(category, fields)

                    nav_col1, nav_col2 = st.columns(2)

                    with nav_col1:

                        if index > 0:

                            if st.button(
                                "← Previous Category",
                                key=f"previous_category_{index}",
                                width="stretch"
                            ):
                                st.session_state.active_category = category_names[index - 1]
                                db.autosave_form(CASE_KEY, collect_form())
                                st.rerun()

                    with nav_col2:

                        if index < len(category_names) - 1:

                            if st.button(
                                "Next Category →",
                                key=f"next_category_{index}",
                                type="primary",
                                width="stretch"
                            ):
                                st.session_state.active_category = category_names[index + 1]
                                db.autosave_form(CASE_KEY, collect_form())
                                st.rerun()

                        else:

                            st.button(
                                "✓ Finish Inspection",
                                key="finish_inspection",
                                type="primary",
                                width="stretch",
                                on_click=finish_inspection
                            )

            # -------------------------------------------------
            # FINAL QC DECISION
            # -------------------------------------------------

            st.divider()

            st.markdown(
                '<div class="panel-title">Final QC Decision</div>',
                unsafe_allow_html=True
            )

            if st.session_state.inspection_finished:
                st.success(
                    "All categories reviewed. Please make the final QC decision."
                )

            st.caption(
                "Save your inspection or submit the final QC decision. "
                "The decision is always made by the QC executive."
            )

            st.text_area(
                "Decision Remarks (required for Hold and Reject"
                + (" and Approve)" if RULES["approve_remarks_required"] else ")"),
                placeholder="Enter the reason for putting on hold or rejecting...",
                key="hold_remarks",
                height=75
            )

            col1, col2 = st.columns(2)

            with col1:

                st.button(
                    "💾 Save Draft",
                    key="decision_draft",
                    width="stretch",
                    on_click=set_decision,
                    args=("Draft Saved",)
                )

                st.button(
                    "⏸ Put on Hold",
                    key="decision_hold",
                    width="stretch",
                    on_click=set_decision,
                    args=("Hold",)
                )

            with col2:

                st.button(
                    "❌ Reject",
                    key="decision_reject",
                    width="stretch",
                    on_click=set_decision,
                    args=("Rejected",)
                )

                st.button(
                    "✅ Approve QC",
                    key="decision_approve",
                    width="stretch",
                    on_click=set_decision,
                    args=("Approved",)
                )

            kind, message = st.session_state.get("decision_message", ("", ""))

            if kind == "error":
                show_notice("error", "Approval blocked" if "before approving" in message else "Decision not saved", message)
            elif kind == "success":
                show_notice("success", "Decision saved", message)

            st.divider()

            st.write(f"**Current QC Status:** {st.session_state.qc_status}")

            if st.session_state.saved_at:
                st.caption(f"Last updated: {st.session_state.saved_at}")

            # The client report exists only once the approval is saved.
            if db.get_status(CASE_KEY) == "Approved":

                if report is None:
                    show_notice("warning", "Report library missing",
                                "Install it first:  pip install reportlab")
                else:
                    try:
                        report_path = report.ensure_report_file(
                            CASE_KEY, {"dealer": dealer, "city": city}
                        )
                        st.link_button(
                            "📄 Open Inspection Report",
                            report_path,
                            type="primary",
                            width="stretch",
                        )
                    except Exception as error:
                        show_notice("error", "Report could not be created", str(error))

    st.caption("Vehicle Inspection QC Portal | Prototype")


# =========================================================
# IMAGE EDITOR PANEL
# Centred with a 20% gap on all four sides; click outside to close.
# =========================================================

editor_photo_id = st.session_state.get("editor_photo_id")

if editor_photo_id and get_photo(editor_photo_id) is not None:

    with st.container(key="image_modal_backdrop"):
        st.button(
            " ",
            key="close_editor_backdrop",
            help="Click outside to close",
            on_click=close_editor
        )

    with st.container(key="image_modal"):
        edit_photo_panel(editor_photo_id)