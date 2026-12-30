import html
import math
import os
import time

# Every datetime.now() in this app (db.py, pages, components, ...) uses the
# server's own system clock. Locally that's already IST, but Streamlit
# Cloud's servers run on UTC, which made every timestamp in the app look
# ~5.5 hours behind. Fixing the process's timezone here, once, at the very
# top of the entry-point script, makes every datetime.now() call anywhere
# in the app return correct IST time -- no need to touch each file.
os.environ["TZ"] = "Asia/Kolkata"
if hasattr(time, "tzset"):
    time.tzset()

# Keys and settings can be kept in a ".env" file next to app.py (one "NAME=value" per line)
# instead of exporting them in the terminal every time. Safe if the file is missing.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path
from urllib.parse import urlencode

import hashlib
import io

import pandas as pd
import streamlit as st
from PIL import Image, ImageOps

from components import accuracy, ai, auth, db, monitor, rules
from components import login_ui
from components.idle import idle_watch
from components.form_schema import CATEGORIES, DOCUMENT_TAGS, DOCUMENT_TYPES, VEHICLE_PARTS

try:
    from components import report
    REPORT_ERROR = ""
except ImportError as error:  # run:  pip install reportlab
    report = None
    REPORT_ERROR = str(error)

from components.sample_data import vehicles as base_vehicles, qc_executives

try:
    from components.sample_data import qc_managers
except ImportError:
    # Add  qc_managers = ["Name 1", "Name 2"]  to components/sample_data.py
    # to set the real manager names.
    qc_managers = ["Manager 1", "Manager 2"]


# ==================================================
# PAGE CONFIGURATION
# ==================================================

st.set_page_config(
    page_title="Inspection QC Panel",
    page_icon="🚗",
    layout="wide"
)

BASE_DIR = Path(__file__).resolve().parent

# ----------------------------------------------------------
# WORKSPACE LOCATION
#
# Default (single server):  the workspace is the multipage file
#   pages/vehicle_workspace.py, served by the SAME server at
#   /vehicle_workspace  ->  run only:  streamlit run app.py
#
# Optional (two servers): set the environment variable
#   WORKSPACE_BASE_URL=http://localhost:8502
#   and start the workspace separately on port 8502.
# ----------------------------------------------------------

WORKSPACE_BASE_URL = os.environ.get("WORKSPACE_BASE_URL", "").rstrip("/")
WORKSPACE_PATH = "/vehicle_workspace"


# ==================================================
# LOAD CSS
# ==================================================

css_file = BASE_DIR / "style.css"

if css_file.is_file():
    st.markdown(
        f"<style>{css_file.read_text(encoding='utf-8')}</style>",
        unsafe_allow_html=True
    )
else:
    st.warning("style.css file not found.")


def workspace_url_for(vehicle):
    """Build the workspace URL for a NEW browser tab.

    Every value is converted to a plain string and sent as a normal URL
    query parameter, so nothing non-serialisable can be passed and the new
    tab does not depend on this tab's session state.
    """
    request_date = vehicle.get("request_date")

    params = {
        "reg_no": vehicle.get("reg_no", ""),
        "vehicle_type": vehicle.get("vehicle_type", ""),
        "dealer": vehicle.get("dealer", ""),
        "ce_name": vehicle.get("ce_name", ""),
        "city": vehicle.get("city", ""),
        "loan_number": vehicle.get("loan_number", ""),
        "product_type": vehicle.get("product_type", ""),
        "business_type": vehicle.get("business_type", ""),
        "qc_agent": vehicle.get("last_assignee") or "",
        "t": auth.make_token(st.session_state["auth_user"]["username"]),
        "qc_status": vehicle.get("qc_status", ""),
        "request_date": (
            request_date.strftime("%d %b %Y, %I:%M %p")
            if hasattr(request_date, "strftime")
            else str(request_date or "")
        ),
    }

    return f"{WORKSPACE_BASE_URL}{WORKSPACE_PATH}?{urlencode(params)}"


# ==================================================
# LOGIN
#
# Accounts live in the database (components/auth.py). The first run creates
# one account per name in sample_data and writes their one-time passwords to
# data/initial_logins.txt. The signed token in the address (?t=...) keeps you
# signed in after a browser refresh and lets the workspace tab trust you.
# ==================================================

auth.seed_users(
    sorted({str(n).strip() for n in qc_managers if str(n).strip()}, key=str.casefold),
    sorted({str(n).strip() for n in qc_executives if str(n).strip()}, key=str.casefold),
)
auth.ensure_admin()

# ==================================================
# RECOVERY VIEW
#
# Streamlit Cloud's container can reset between deploys, which wipes
# data/*.db (gitignored on purpose -- it holds password hashes). When that
# happens, auth.seed_users()/ensure_admin() above silently create brand-new
# accounts with brand-new random passwords, different from whatever you'd
# set before. This view lets you see the CURRENT working passwords any time
# that happens, instead of being locked out. Gated behind a secret set in
# Streamlit Cloud's own Secrets manager (never committed to git), so nobody
# else can open it. Visit <your-app-url>/?recover=<your RECOVERY_KEY value>.
# ==================================================
_recovery_key = ""
try:
    _recovery_key = str(st.secrets.get("RECOVERY_KEY", "")).strip()
except Exception:
    _recovery_key = ""

if _recovery_key and st.query_params.get("recover") == _recovery_key:
    st.title("Recovery: current logins")
    st.warning(
        "This lists every one-time password this server has generated since "
        "its database was last reset. If an account already had its password "
        "changed through the app, its real current password is NOT shown here "
        "-- only its original one-time password is."
    )
    if auth.INITIAL_LOGINS_FILE.is_file():
        st.code(auth.INITIAL_LOGINS_FILE.read_text(encoding="utf-8"), language=None)
    else:
        st.write("No data/initial_logins.txt on this server yet.")
    st.stop()


def sign_out():
    if "auth_user" in st.session_state:
        db.close_session(st.session_state["auth_user"]["username"])

    st.session_state.pop("auth_user", None)
    st.query_params.clear()


def expire_session():
    """Idle too long: back to the sign-in page (the old session stays 'Timed out' in Monitoring)."""
    st.session_state.pop("auth_user", None)
    st.session_state["expired_notice"] = True
    st.query_params.clear()


def start_session(user):
    """A fresh password sign-in always starts a new session, even if the person's last one timed out."""
    db.touch_session(user["username"], user["name"], idle_minutes=int(rules.load().get("idle_logout_minutes", 15)))


def sign_in(user):
    start_session(user)
    st.session_state["auth_user"] = user
    st.query_params["t"] = auth.make_token(user["username"])


def render_login():
    hello, tone = login_ui.greeting()
    middle = login_ui.shell(hello, "Sign in to continue your inspections", tone)

    with middle:
        if st.session_state.pop("expired_notice", False):
            st.markdown(
                login_ui.notice("info", "Signed out",
                                "The portal was not used for a while, so you were signed out. Please sign in again."),
                unsafe_allow_html=True,
            )

        message = st.empty()    # the red / orange card goes here, above the fields

        with st.form("login_form"):
            username = st.text_input("Username", placeholder="Enter your username")
            password = st.text_input("Password", type="password", placeholder="Enter your password")
            login_ui.caps_lock_hint()
            submitted = st.form_submit_button("Sign in", type="primary", width="stretch")

        st.markdown(
            '<div class="auth-secure">Need help? <b>Contact your QC manager</b> · Authorised users only</div>'
            f'<div class="auth-copy">{login_ui.COPYRIGHT}</div>',
            unsafe_allow_html=True,
        )

        if submitted:
            blocked = db.login_blocked_seconds(username)

            if blocked:
                message.markdown(login_ui.notice(
                    "warning", "Too many attempts",
                    f"This username is blocked for {blocked // 60} min {blocked % 60:02d} s. "
                    "Try again then, or ask your manager to reset your password."),
                    unsafe_allow_html=True)
                return

            user = auth.authenticate(username, password)

            if user:
                db.login_succeeded(username)
                start_session(user)
                st.session_state["auth_user"] = user
                st.session_state["login_failures"] = 0
                if not user["must_change"]:
                    st.query_params["t"] = auth.make_token(user["username"])
                st.rerun()
            else:
                time.sleep(min(st.session_state.get("login_failures", 0), 5))
                st.session_state["login_failures"] = st.session_state.get("login_failures", 0) + 1
                tries, blocked = db.login_failed(username)

                st.markdown(
                    "<style>.st-key-auth_box [data-baseweb='input']{border:1px solid #fda29b !important}</style>",
                    unsafe_allow_html=True,
                )

                if blocked:
                    message.markdown(login_ui.notice(
                        "warning", "Too many attempts",
                        f"This username is blocked for {blocked // 60} minutes. "
                        "Try again then, or ask your manager to reset your password."),
                        unsafe_allow_html=True)
                else:
                    message.markdown(login_ui.notice(
                        "error", "Incorrect username or password",
                        f"Attempt **{tries} of {db.MAX_LOGIN_FAILS}**. After {db.MAX_LOGIN_FAILS} wrong tries "
                        f"this username is blocked for {db.LOGIN_BLOCK_MINUTES} minutes."),
                        unsafe_allow_html=True)


def render_password_form(forced):
    """Change-password form. forced=True: first sign-in, nothing else is shown."""
    user = st.session_state["auth_user"]

    if forced:
        box = login_ui.shell("Choose your password", f"Welcome {user['name']}. Please set your own password to continue.", "plain")
    else:
        box = st.container()

    with box:
        with st.form("password_form", clear_on_submit=True):
            current = st.text_input("Current password", type="password") if not forced else None
            new = st.text_input("New password", type="password")
            again = st.text_input("Repeat new password", type="password")
            saved = st.form_submit_button("Save password", type="primary", width="stretch" if forced else "content")

        if saved:
            problem = auth.password_problem(new)
            fresh = db.get_user(user["username"])

            if not forced and not auth.verify_password(current, fresh["password_hash"]):
                st.error("The current password is not correct.")
            elif problem:
                st.error(problem)
            elif new != again:
                st.error("The two passwords do not match.")
            else:
                auth.change_password(user["username"], new)
                st.session_state["auth_user"] = db.get_user(user["username"])
                st.query_params["t"] = auth.make_token(user["username"])
                _cached_account.clear()
                st.success("Password saved.")
                if forced:
                    st.rerun()


if "auth_user" not in st.session_state:
    _token_user = auth.read_token(st.query_params.get("t", ""))

    if _token_user:
        st.session_state["auth_user"] = _token_user

if "auth_user" not in st.session_state:
    render_login()
    st.stop()

@st.cache_data(ttl=20, show_spinner=False)
def _cached_account(username):
    return db.get_user(username)


# refresh the account every run: a deactivated user is signed out within
# ~20s (was "at once", but with login accounts now in Turso, re-checking
# this on literally every click/rerun meant a network round-trip before
# anything else on the page could happen -- this cache is what fixes that).
_account = _cached_account(st.session_state["auth_user"]["username"])

if not _account or not _account["active"]:
    sign_out()
    st.rerun()

_idle_minutes = int(rules.load().get("idle_logout_minutes", 15))

if db.session_expired(_account["username"], _idle_minutes):
    expire_session()
    st.rerun()

st.session_state["auth_user"] = _account
db.touch_session(_account["username"], _account["name"], idle_minutes=_idle_minutes)   # Monitoring page
idle_watch(_idle_minutes)

if _account["must_change"]:
    render_password_form(forced=True)
    st.stop()


def current_user():
    """(name, role) of the signed-in person."""
    account = st.session_state["auth_user"]
    return account["name"], account["role"]


_active_users = [u for u in db.list_users() if u["active"]]

EXECUTIVE_NAMES = sorted(
    (u["name"] for u in _active_users if u["role"] == "Executive"), key=str.casefold
)
MANAGER_NAMES = sorted(
    (u["name"] for u in _active_users if u["role"] == "Manager"), key=str.casefold
)


# ==================================================
# SIDEBAR
# ==================================================

with st.sidebar:

    with st.container(key="sidebar_expanded"):

        with st.container(key="sidebar_brand"):
            st.markdown(
                '<div class="sb-brand">'
                '<div class="sb-brand-icon">'
                '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
                'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
                '<path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z"/><path d="M9 12l2 2 4-4"/>'
                '</svg></div>'
                '<div class="sb-brand-text"><div class="sb-brand-title">Inspection QC</div>'
                '<div class="sb-brand-sub">Vehicle Quality Control</div></div>'
                '</div>',
                unsafe_allow_html=True,
            )

        _role = current_user()[1]

        # The nav list itself is the one part of the sidebar allowed to scroll --
        # wrapped in its own keyed container so it can flex to fill whatever
        # space is left between the brand row and the footer, and scroll
        # internally on a role with many items (Admin) instead of pushing the
        # footer (and its copyright line) off the bottom of the screen.
        with st.container(key="sidebar_nav"):

            if _role == "TPA":
                _pages = ["TPA Upload", "My Submissions", "Settings"]

                if st.session_state.get("selected_page") not in _pages:
                    st.session_state["selected_page"] = _pages[0]

                selected_page = st.radio(
                    "Navigation",
                    _pages,
                    key="selected_page",
                    label_visibility="collapsed",
                )

            else:
                # Grouped sidebar: a page only appears in a group when the role can
                # open it (same visibility rules as before -- an Executive sees only
                # Dashboard / Dealer QC List / QC TAT / Settings; a Manager/Admin sees
                # everything). Empty groups are dropped entirely.
                _is_mgr = auth.is_manager(_role)
                _is_admin = _role == "Admin"

                # Material Symbols (outline icon font Streamlit ships natively)
                # instead of emoji, so every icon shares one consistent line weight.
                GROUPS = [
                    ("Overview", [("Dashboard", ":material/dashboard:")]),
                    ("Quality control", [
                        ("Dealer QC List", ":material/assignment:"),
                        ("QC Reports", ":material/description:") if _is_mgr else None,
                        ("QC TAT", ":material/schedule:"),
                    ]),
                    ("AI and data", [
                        ("Monitoring", ":material/monitoring:") if _is_mgr else None,
                        ("AI Accuracy", ":material/track_changes:") if _is_mgr else None,
                        ("AI Training", ":material/psychology:") if _is_mgr else None,
                        ("TPA Upload", ":material/upload:") if _is_mgr else None,
                    ]),
                    ("Administration", [
                        ("Workspace Rules", ":material/verified_user:") if _is_mgr else None,
                        ("Control Panel", ":material/tune:") if _is_admin else None,
                        ("Settings", ":material/settings:"),
                    ]),
                ]
                GROUPS = [(name, [item for item in items if item]) for name, items in GROUPS]
                GROUPS = [(name, items) for name, items in GROUPS if items]

                _pages = [label for _, items in GROUPS for label, _icon in items]

                if st.session_state.get("selected_page") not in _pages:
                    st.session_state["selected_page"] = _pages[0]

                current = st.session_state["selected_page"]

                def _slug(text):
                    return "".join(ch if ch.isalnum() else "_" for ch in text.lower())

                def _nav_row(label, icon):
                    is_active = current == label
                    key = f"navbtn_{_slug(label)}" + ("_active" if is_active else "")
                    if st.button(label, key=key, icon=icon, width="stretch"):
                        st.session_state["selected_page"] = label
                        st.rerun()

                for _name, _items in GROUPS:
                    st.markdown(f'<div class="sb-group-label">{_name}</div>', unsafe_allow_html=True)
                    for _label, _icon in _items:
                        _nav_row(_label, _icon)

                selected_page = st.session_state["selected_page"]

        with st.container(key="sidebar_footer"):
            _initial = (current_user()[0] or "?")[:1].upper()
            st.markdown(
                f'<div class="sb-footer">'
                f'<div class="sb-footer-avatar">{_initial}</div>'
                f'<div class="sb-footer-text"><div class="sb-footer-role">{_role}</div>'
                f'<div class="sb-footer-copy">Inspection QC Portal<br>{login_ui.COPYRIGHT}</div></div>'
                f'</div>',
                unsafe_allow_html=True,
            )



# ==================================================
# PROFILE MENU (top right corner)
# ==================================================

@st.dialog("My profile")
def show_profile():

    me = st.session_state["auth_user"]
    fresh = db.get_user(me["username"]) or me

    def line(label, value):
        st.markdown(f"**{label}**  \n{value or '—'}")

    line("Name", fresh["name"])
    line("Employee ID", fresh.get("employee_id"))
    line("Designation", fresh.get("designation") or fresh["role"])
    line("City", fresh.get("city"))
    line("Role", fresh["role"])
    line("Username", fresh["username"])
    st.caption("To change these details, ask your Admin. To change your password, open Settings.")


with st.container(key="profile_menu"):
    with st.popover(f"👤 {current_user()[0]}"):
        if st.button("Profile", key="open_profile", width="stretch"):
            st.session_state["show_profile"] = True
            st.rerun()
        st.button("Sign out", key="sign_out", on_click=sign_out, width="stretch")

if st.session_state.pop("show_profile", False):
    show_profile()

def stat_cards(cards):
    """cards: [(tone, label, value, note, svg_path), ...] shown as a row of stat cards."""
    def svg(path):
        return (
            '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{path}</svg>'
        )

    for column, (tone, label, value, note, icon) in zip(st.columns(len(cards)), cards):
        column.markdown(
            f'<div class="stat-card stat-{tone}"><div class="stat-icon">{svg(icon)}</div>'
            f'<div class="stat-body"><div class="stat-label">{label}</div>'
            f'<div class="stat-value">{value}</div><div class="stat-note">{note}</div></div></div>',
            unsafe_allow_html=True,
        )


# ==================================================
# RESET FILTERS
# ==================================================

def reset_filters(tab_key):

    filter_keys = [
        "vehicle",
        "dealer",
        "ce",
        "agent",
        "date_from",
        "date_to",
        "reg_search"
    ]

    for item in filter_keys:

        key = f"{tab_key}_{item}"

        if item in ["vehicle", "dealer", "ce", "agent"]:
            st.session_state[key] = "All"

        elif item in ["date_from", "date_to"]:
            st.session_state[key] = None

        else:
            st.session_state[key] = ""

    st.session_state[f"{tab_key}_page"] = 1


def get_case_key(vehicle):
    """Return a stable key for opening a vehicle's history popup."""
    loan_number = str(vehicle.get("loan_number", "")).strip()
    reg_no = str(vehicle.get("reg_no", "")).strip()
    return f"{loan_number}::{reg_no}"


# Decisions saved in the workspace (Hold / Approved / Rejected) are stored in
# the database and override the status of the sample records, so a vehicle
# moves to the right queue as soon as the executive decides.
_saved_status = db.get_status_overrides()

# Assignments made in the portal (by a manager, or by an executive for
# themselves) are stored in the database and replace the sample assignee.
_saved_assignees = db.get_current_assignees()

vehicles = [
    dict(
        v,
        qc_status=_saved_status.get(get_case_key(v), v.get("qc_status")),
        last_assignee=_saved_assignees.get(
            get_case_key(v), v.get("last_assignee")
        ),
    )
    for v in base_vehicles
]

# A deleted vehicle stays deleted for good: it is matched by its key and by its registration number,
# so it does not come back after a restart even if the sample file changes its loan number.
_deleted_rows = db.get_deleted_cases()
_deleted_keys = {d["case_key"] for d in _deleted_rows}
_deleted_regs = {"".join(ch for ch in str(d["reg_no"]).upper() if ch.isalnum()) for d in _deleted_rows if d["reg_no"]}
vehicles = [
    v for v in vehicles
    if get_case_key(v) not in _deleted_keys
    and "".join(ch for ch in str(v.get("reg_no", "")).upper() if ch.isalnum()) not in _deleted_regs
]

# Vehicles uploaded by the TPA panel join the same list (status "Pending").
for _t in db.list_tpa_submissions():
    _key = _t["case_key"]
    vehicles.append({
        "dealer": _t["dealer"],
        "ce_name": _t.get("ce_name") or "",
        "city": _t["city"],
        "reg_no": _t["reg_no"],
        "vehicle_type": _t["vehicle_type"],
        "request_date": _t["submitted_at"],
        "loan_number": _t["loan_number"],
        "product_type": _t["product_type"],
        "business_type": _t["business_type"],
        "last_assignee": _saved_assignees.get(_key),
        "qc_status": _saved_status.get(_key, "Pending"),
        "assignment_history": [],
        "source": "TPA",
    })


# ==================================================
# ASSIGNEE HISTORY POPUP
# ==================================================

def _history_value(record, possible_keys, default="—"):
    for key in possible_keys:
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return default


def display_status(vehicle):
    """Map the stored qc_status to the label shown in the history popup."""
    status = str(vehicle.get("qc_status") or "").strip()

    if status in ("Approved", "Hold", "Rejected"):
        return status, status.lower()

    return "Under Process", "process"


def show_vehicle_history(vehicle):
    """Medium-sized centred popup: registration no., status, history."""

    @st.dialog("Assignee History", width="medium")
    def _history_dialog():

        reg_no = vehicle.get("reg_no", "—")
        status_label, status_class = display_status(vehicle)

        head_col, status_col = st.columns([3, 2])

        with head_col:
            st.markdown(
                "<div style='font-size:12px;color:#64748b;font-weight:700'>"
                "REGISTRATION NO.</div>"
                f"<div style='font-size:20px;font-weight:800;color:#1e293b'>"
                f"{html.escape(str(reg_no))}</div>",
                unsafe_allow_html=True
            )

        with status_col:
            st.markdown(
                "<div style='font-size:12px;color:#64748b;font-weight:700'>"
                "CURRENT QC STATUS</div>"
                f"<span class='status-badge status-{status_class}'>"
                f"{html.escape(status_label)}</span>",
                unsafe_allow_html=True
            )

        st.write("")
        st.markdown("**Assignee History**")

        rows = []

        # Assignments made in the portal: newest first, with who made them.
        for entry in db.get_assignments(get_case_key(vehicle)):
            rows.append({
                "Date & Time": entry["at"],
                "Assignee": entry["assignee"] or "Unassigned",
                "Assigned By": f'{entry["by_user"]} ({entry["by_role"]})',
                "Type": entry["kind"],
            })

        # Older history that came with the vehicle record.
        for item in vehicle.get("assignment_history", []) or []:
            if isinstance(item, dict):
                rows.append({
                    "Date & Time": _history_value(
                        item, ["date_time", "timestamp", "datetime", "date"]
                    ),
                    "Assignee": _history_value(
                        item, ["executive", "qc_executive", "assignee", "name"]
                    ),
                    "Assigned By": "—",
                    "Type": "—",
                })
            else:
                rows.append({
                    "Date & Time": "—", "Assignee": str(item),
                    "Assigned By": "—", "Type": "—",
                })

        # Fall back to the stored assignee if there is no history at all.
        if not rows and vehicle.get("last_assignee"):
            rows.append({
                "Date & Time": "—",
                "Assignee": str(vehicle.get("last_assignee")),
                "Assigned By": "—",
                "Type": "—",
            })

        if rows:
            st.dataframe(
                rows,
                width="stretch",
                hide_index=True
            )
        else:
            st.caption("No assignee history available.")

        decisions = db.get_status_history(get_case_key(vehicle))

        if decisions:
            st.markdown("**QC Decisions**")
            st.dataframe(
                [
                    {
                        "Date & Time": d["at"],
                        "Status": d["status"],
                        "By": d["by_user"] or "—",
                        "Remarks": d["remarks"] or "—",
                    }
                    for d in decisions
                ],
                hide_index=True
            )

        st.write("")

        if st.button("Close", key="close_history_dialog", width="stretch"):
            st.rerun()

    _history_dialog()


# ==================================================
# ASSIGNING VEHICLES
# ==================================================

FINISHED = ("Approved", "Rejected")
NOT_ACTIVE = ("Approved", "Rejected", "Hold")     # a decision is made: these no longer count toward the workload limit


def holder_of(vehicle):
    """Who holds this vehicle right now (fresh from the database)."""
    saved = db.get_current_assignees()
    return str(saved.get(get_case_key(vehicle), vehicle.get("last_assignee")) or "").strip()


def open_counts():
    """{executive: number of vehicles still waiting for their QC (no Approved / Rejected / Hold decision yet)}."""
    saved = db.get_current_assignees()
    statuses = db.get_status_overrides()
    counts = {}

    for vehicle in vehicles:
        key = get_case_key(vehicle)
        name = str(saved.get(key, vehicle.get("last_assignee")) or "").strip()

        if name and statuses.get(key, vehicle.get("qc_status")) not in NOT_ACTIVE:
            counts[name] = counts.get(name, 0) + 1

    return counts


def limit_for(name):
    """The workload limit of one executive (0 = no limit): their own, else the default."""
    current = rules.load()
    own = current.get("executive_limits", {}).get(name)

    return int(own if own is not None else current.get("max_open_per_executive", 0))


def free_slots(name, counts=None):
    """How many more vehicles this executive can take (None = no limit)."""
    limit = limit_for(name)

    if limit <= 0:
        return None

    return max(limit - (counts or open_counts()).get(name, 0), 0)


def do_assign(case_key, assignee, kind, override=False):
    user, role = current_user()

    if assignee:
        mine_already = any(get_case_key(v) == case_key and holder_of(v) == assignee for v in vehicles)
        room = free_slots(assignee)

        if not mine_already and room is not None and room < 1 and not override:
            st.session_state["assign_notice"] = (
                f"{assignee} already has {limit_for(assignee)} vehicles waiting for QC, which is the limit. "
                "Finish or release one first, or raise the limit in Workspace Rules (a manager can also tick 'Allow above the limit')."
            )
            return

    db.assign(case_key, assignee, user, role, kind)


def assign_from_select(case_key, select_key):
    """Manager: assign to the chosen person (an executive, or themselves), or unassign."""
    choice = st.session_state.get(select_key, "Unassigned")
    assignee = "" if choice == "Unassigned" else choice
    user, _role = current_user()

    if assignee == user:
        kind = "Self-assigned"
    else:
        kind = "Assigned by manager" if assignee else "Unassigned by manager"

    do_assign(case_key, assignee, kind, override=bool(st.session_state.get(select_key + "_over")))


def person_label(name):
    """'Ravi · 3 of 5 waiting' for the assign lists."""
    if name == "Unassigned":
        return name

    limit = limit_for(name)
    waiting = open_counts().get(name, 0)
    me = current_user()[0]

    return ("Me (" + name + ")" if name == me else name) + f" · {waiting}" + (f" of {limit}" if limit > 0 else "") + " waiting"


def can_open_qc(vehicle):
    """Managers can open any vehicle; executives only their own."""
    user, role = current_user()

    if auth.is_manager(role):
        return True

    return str(vehicle.get("last_assignee") or "").strip() == user


@st.dialog("Bulk assign", width="large")
def bulk_assign_dialog():
    """Tick vehicles, choose who gets them. The workload limit is checked before anything is saved."""
    me, role = current_user()
    manager = auth.is_manager(role)
    counts = open_counts()

    pool = [
        v for v in vehicles
        if v.get("qc_status") not in NOT_ACTIVE and (not holder_of(v) or (manager and st.session_state.get("bulk_all")))
    ]

    if manager:
        st.checkbox("Also show vehicles that are already assigned (re-assign)", key="bulk_all")

    if not pool:
        st.info("No unassigned vehicle is waiting.")
        return

    pool.sort(key=lambda v: v.get("request_date") or datetime.min)

    if manager:
        names = [me] + [n for n in EXECUTIVE_NAMES if n != me]

        def label(name):
            room = free_slots(name, counts)
            limit = limit_for(name)
            return ("Me (" + name + ")" if name == me else name) + f" · {counts.get(name, 0)} waiting" + (f" of {limit}" if limit > 0 else " (no limit)")

        target = st.selectbox("Assign to", names, format_func=label, key="bulk_target")
    else:
        target = me
        st.caption(f"These vehicles will be assigned to you ({me}).")

    room = free_slots(target, counts)
    st.caption(
        f"{target} can take {room} more vehicle(s)." if room is not None
        else f"{target} has no workload limit."
    )

    pick_n = st.session_state.get("bulk_preselect", 0)
    frame = pd.DataFrame({
        "Select": [i < pick_n for i in range(len(pool))],
        "Registration No.": [str(v.get("reg_no", "")) for v in pool],
        "Dealer": [str(v.get("dealer", "")) for v in pool],
        "City": [str(v.get("city", "")) for v in pool],
        "Business": [str(v.get("business_type", "")) for v in pool],
        "Requested": [v["request_date"].strftime("%d %b %Y") if hasattr(v.get("request_date"), "strftime") else "" for v in pool],
        "Now with": [holder_of(v) or "Unassigned" for v in pool],
    })

    q1, q2 = st.columns([2, 2], vertical_alignment="bottom")
    n_default = min(room if room is not None else 10, len(pool)) or 1
    n_pick = q1.number_input("Quick pick: tick the oldest", 1, len(pool), min(n_default, len(pool)), key="bulk_n")

    if q2.button("Tick them", key="bulk_tick"):
        st.session_state["bulk_preselect"] = int(n_pick)
        st.session_state["bulk_version"] = st.session_state.get("bulk_version", 0) + 1
        st.rerun(scope="fragment")

    edited = st.data_editor(
        frame,
        hide_index=True,
        width="stretch",
        height=min(40 + 35 * len(pool), 360),
        disabled=[c for c in frame.columns if c != "Select"],
        column_config={"Select": st.column_config.CheckboxColumn("Select", width="small")},
        key=f"bulk_editor_{st.session_state.get('bulk_version', 0)}",
    )
    chosen = [pool[i] for i, ticked in enumerate(edited["Select"]) if ticked]
    over = room is not None and len(chosen) > room
    override = False

    st.markdown(f"**{len(chosen)}** vehicle(s) selected")

    if over:
        st.markdown(login_ui.notice(
            "warning", "Over the workload limit",
            f"{target} can take {room} more, but {len(chosen)} are selected. Untick "
            f"{len(chosen) - room}" + (", or tick the box below to go above the limit." if manager else ".")),
            unsafe_allow_html=True)

        if manager:
            override = st.checkbox("Allow above the limit this time", key="bulk_override")

    if st.button(
        f"Assign {len(chosen)} to {target}", type="primary", width="stretch", key="bulk_go",
        disabled=not chosen or (over and not override),
    ):
        kind = "Assigned by manager (bulk)" if manager else "Self-assigned (bulk)"

        for vehicle in chosen:
            db.assign(get_case_key(vehicle), target, me, role, kind)

        st.session_state["assign_done"] = f"{len(chosen)} vehicle(s) assigned to {target}."

        for key in ("bulk_preselect", "bulk_version", "bulk_all", "bulk_override"):
            st.session_state.pop(key, None)

        st.rerun()


def render_assign_control(vehicle, tab_key, row_index):
    """Assign popover. Managers assign anyone; executives can pick up an
    unassigned vehicle or take over a Hold case (the owner may be on leave)."""

    user, role = current_user()
    case_key = get_case_key(vehicle)
    current = str(vehicle.get("last_assignee") or "").strip()
    is_hold = vehicle.get("qc_status") == "Hold"
    suffix = f"{tab_key}_{row_index}"

    with st.popover("Assign", width="stretch"):

        if auth.is_manager(role):

            if current == user:
                st.caption("Assigned to you.")
                st.button(
                    "Release (unassign)",
                    key=f"assign_release_{suffix}",
                    on_click=do_assign,
                    args=(case_key, "", "Released by manager"),
                    width="stretch"
                )
            else:
                st.button(
                    "Assign to me",
                    key=f"assign_me_{suffix}",
                    type="primary",
                    on_click=do_assign,
                    args=(case_key, user, "Self-assigned"),
                    width="stretch"
                )

            st.caption("Or pick a person (executives show how many they hold)")

            options = ["Unassigned"] + [user] + [n for n in EXECUTIVE_NAMES if n != user]

            if current and current not in options:
                options.append(current)

            select_key = f"assign_select_{suffix}"

            st.selectbox(
                "Assign to",
                options,
                index=options.index(current) if current in options else 0,
                format_func=person_label,
                key=select_key
            )

            st.checkbox("Allow above the workload limit", key=select_key + "_over")

            st.button(
                "Save assignment",
                key=f"assign_save_{suffix}",
                type="primary",
                on_click=assign_from_select,
                args=(case_key, select_key),
                width="stretch"
            )

        elif current == user:

            st.caption("Assigned to you.")

            st.button(
                "Release (unassign)",
                key=f"assign_release_{suffix}",
                on_click=do_assign,
                args=(case_key, "", "Released by executive"),
                width="stretch"
            )

        else:
            # Unassigned, or owned by another executive (possibly on leave):
            # an executive can only take the case for themselves.
            if not current:
                label, kind = "Assign to me", "Self-assigned"
                st.caption("Not assigned yet.")
            elif is_hold:
                label, kind = "Take over (Hold case)", "Self-assigned (Hold take-over)"
                st.caption(f"On hold, currently with {current}.")
            else:
                label, kind = "Take over from " + current, "Self-assigned (taken over)"
                st.caption(f"Currently with {current}.")

            st.button(
                label,
                key=f"assign_me_{suffix}",
                type="primary",
                on_click=do_assign,
                args=(case_key, user, kind),
                width="stretch"
            )


def render_vehicle_table(records, tab_key):
    """Render rows with native Streamlit widgets plus an HTML new-tab link."""

    column_weights = [11, 9, 8, 11, 12, 13, 10, 15, 10]
    headers = [
        "Dealer Name", "CE Name", "City", "Registration No.",
        "Request Date & Time", "Product", "Business Type", "Action",
        "Last Assignee"
    ]

    header_columns = st.columns(column_weights, gap="small")
    for col, label in zip(header_columns, headers):
        with col:
            st.markdown(
                f'<div class="vehicle-native-header">{html.escape(label)}</div>',
                unsafe_allow_html=True
            )

    for row_index, vehicle in enumerate(records):

        with st.container(border=True):

            row_columns = st.columns(column_weights, gap="small")

            cell_values = [
                vehicle.get("dealer", "—"),
                vehicle.get("ce_name", "—"),
                vehicle.get("city", "—"),
            ]
            for col, value in zip(row_columns[:3], cell_values):
                with col:
                    st.markdown(
                        f'<div class="vehicle-native-cell">{html.escape(str(value))}</div>',
                        unsafe_allow_html=True
                    )

            with row_columns[3]:
                reg_no = html.escape(str(vehicle.get("reg_no", "—")))
                vehicle_type = html.escape(str(vehicle.get("vehicle_type", "—")))
                st.markdown(
                    f'<div class="vehicle-native-cell"><div class="vehicle-native-reg">{reg_no}</div>'
                    f'<div class="vehicle-native-type">({vehicle_type})</div></div>',
                    unsafe_allow_html=True
                )

            with row_columns[4]:
                request_date = vehicle.get("request_date")
                date_text = (
                    request_date.strftime("%d %b %Y, %I:%M %p")
                    if hasattr(request_date, "strftime") else "—"
                )
                st.markdown(
                    f'<div class="vehicle-native-cell">{html.escape(date_text)}</div>',
                    unsafe_allow_html=True
                )

            with row_columns[5]:
                product = f'{vehicle.get("loan_number", "—")} - {vehicle.get("product_type", "—")}'
                st.markdown(
                    f'<div class="vehicle-native-cell">{html.escape(str(product))}</div>',
                    unsafe_allow_html=True
                )

            with row_columns[6]:
                business_type = html.escape(str(vehicle.get("business_type", "—")))
                st.markdown(
                    f'<div class="vehicle-native-cell">{business_type}</div>',
                    unsafe_allow_html=True
                )

            with row_columns[7]:

                if can_open_qc(vehicle):

                    workspace_url = workspace_url_for(vehicle)

                    st.markdown(
                        f'<a class="open-qc-new-tab" '
                        f'href="{html.escape(workspace_url, quote=True)}" '
                        f'target="_blank" rel="noopener noreferrer">Open QC ↗</a>',
                        unsafe_allow_html=True
                    )

                else:

                    st.markdown(
                        '<span class="open-qc-disabled" '
                        'title="Assign this vehicle to yourself first">Open QC ↗</span>',
                        unsafe_allow_html=True
                    )

                assign_col, eye_col = st.columns([4, 2], gap="small")

                with assign_col:
                    render_assign_control(vehicle, tab_key, row_index)

                with eye_col:
                    if st.button(
                        "👁",
                        key=f"history_eye_{tab_key}_{row_index}",
                        help="View Assignee History"
                    ):
                        st.session_state["pending_history_vehicle"] = get_case_key(vehicle)

            with row_columns[8]:
                assignee = html.escape(str(vehicle.get("last_assignee") or "Unassigned"))
                st.markdown(
                    f'<div class="vehicle-native-cell">{assignee}</div>',
                    unsafe_allow_html=True
                )

    # Consume the click exactly once so the popup never reopens by itself.
    pending_key = st.session_state.pop("pending_history_vehicle", None)

    if pending_key:
        selected_vehicle = next(
            (item for item in vehicles if get_case_key(item) == pending_key),
            None
        )
        if selected_vehicle:
            show_vehicle_history(selected_vehicle)


def render_report_table(rows):
    """Approved vehicles in the same row style as the QC queues."""

    column_weights = [11, 9, 8, 11, 12, 13, 10, 12, 9]
    headers = [
        "Dealer Name", "CE Name", "City", "Registration No.",
        "Request Date & Time", "Product", "Business Type",
        "Approved On", "Action"
    ]

    header_columns = st.columns(column_weights, gap="small")
    for col, label in zip(header_columns, headers):
        with col:
            st.markdown(
                f'<div class="vehicle-native-header">{html.escape(label)}</div>',
                unsafe_allow_html=True
            )

    def cell(col, value):
        with col:
            st.markdown(
                f'<div class="vehicle-native-cell">{html.escape(str(value))}</div>',
                unsafe_allow_html=True
            )

    for r in rows:

        v = r["vehicle"]

        with st.container(border=True):

            cols = st.columns(column_weights, gap="small")

            cell(cols[0], r["dealer"] or "—")
            cell(cols[1], r["ce_name"] or "—")
            cell(cols[2], r["city"] or "—")

            with cols[3]:
                st.markdown(
                    f'<div class="vehicle-native-cell"><div class="vehicle-native-reg">'
                    f'{html.escape(str(r["reg_no"]))}</div>'
                    f'<div class="vehicle-native-type">({html.escape(str(r["vehicle_type"]))})</div></div>',
                    unsafe_allow_html=True
                )

            request_date = v.get("request_date")
            cell(
                cols[4],
                request_date.strftime("%d %b %Y, %I:%M %p")
                if hasattr(request_date, "strftime") else "—"
            )
            cell(cols[5], f'{r["loan_number"]} - {r["product_type"]}')
            cell(cols[6], r["business_type"] or "—")

            with cols[7]:
                approved_at = r["approved_at"]
                st.markdown(
                    f'<div class="vehicle-native-cell">'
                    f'{html.escape(approved_at.strftime("%d %b %Y, %I:%M %p") if hasattr(approved_at, "strftime") else "—")}'
                    f'<div class="vehicle-native-type">by {html.escape(str(r["approved_by"]))}</div></div>',
                    unsafe_allow_html=True
                )

            with cols[8]:
                case_key = get_case_key(v)
                qc_col, report_col = st.columns(2, gap="small")

                with qc_col:
                    st.markdown(
                        f'<a class="open-qc-new-tab icon-only" title="Open QC" '
                        f'href="{html.escape(workspace_url_for(v), quote=True)}" '
                        f'target="_blank" rel="noopener noreferrer">⚙️</a>',
                        unsafe_allow_html=True
                    )

                with report_col:
                    if report is not None and r["has_saved_approval"]:
                        try:
                            report_path = report.ensure_report_file(case_key, v)
                        except Exception as error:
                            report_path = None
                            report_error = str(error)

                        if report_path:
                            st.link_button(
                                " ",
                                report_path,
                                icon=":material/description:",
                                help="Open Inspection Report (opens in a new tab)",
                                width="stretch",
                            )
                        else:
                            st.button(
                                " ",
                                icon=":material/description:",
                                key=f"report_err_{case_key}",
                                disabled=True,
                                width="stretch",
                                help=f"Report could not be created: {report_error}",
                            )
                    else:
                        st.button(
                            " ",
                            icon=":material/description:",
                            key=f"report_na_{case_key}",
                            disabled=True,
                            width="stretch",
                            help=(
                                "Install reportlab:  pip install reportlab"
                                if report is None
                                else "The report is created when the vehicle is approved in the workspace."
                            ),
                        )


# ==================================================
# PAGINATION
# ==================================================

def show_pagination(tab_key, total_records, current_page, total_pages):
    """Previous / numbered pages (max 7 shown) / Next."""

    st.write("")

    window = 7
    first = max(1, current_page - window // 2)
    last = min(total_pages, first + window - 1)
    first = max(1, last - window + 1)
    visible_pages = list(range(first, last + 1))

    pagination_columns = st.columns([1] + [1] * len(visible_pages) + [1])

    with pagination_columns[0]:
        if st.button(
            "‹",
            key=f"{tab_key}_previous",
            disabled=(current_page == 1),
            width="stretch"
        ):
            st.session_state[f"{tab_key}_page"] = current_page - 1
            st.rerun()

    for column, page_number in zip(pagination_columns[1:-1], visible_pages):
        with column:
            if st.button(
                str(page_number),
                key=f"{tab_key}_page_{page_number}",
                type=("primary" if current_page == page_number else "secondary"),
                width="stretch"
            ):
                st.session_state[f"{tab_key}_page"] = page_number
                st.rerun()

    with pagination_columns[-1]:
        if st.button(
            "›",
            key=f"{tab_key}_next",
            disabled=(current_page == total_pages),
            width="stretch"
        ):
            st.session_state[f"{tab_key}_page"] = current_page + 1
            st.rerun()

    st.caption(
        f"Page {current_page} of {total_pages}  |  "
        f"Total entries: {total_records}"
    )


# ==================================================
# VEHICLE QUEUE
# ==================================================

def show_vehicle_queue(tab_key, heading, records):

    st.subheader(heading)
    st.caption(f"Total cases: {len(records)}")

    if not records:
        st.info("No vehicle requests found in this queue.")
        return

    # ----------------------------------------------
    # FILTER OPTIONS
    # ----------------------------------------------

    vehicle_options = ["All"] + sorted(set(v["vehicle_type"] for v in records))
    dealer_options = ["All"] + sorted(set(v["dealer"] for v in records))
    ce_options = ["All"] + sorted(set(v["ce_name"] for v in records))

    # Every QC executive + anyone already holding an assignment.
    all_agent_names = {
        str(name).strip() for name in qc_executives if str(name).strip()
    }
    all_agent_names.update(
        str(v["last_assignee"]).strip()
        for v in vehicles
        if str(v.get("last_assignee") or "").strip()
    )

    agent_options = ["All", "Unassigned"] + sorted(
        all_agent_names, key=str.casefold
    )

    # ----------------------------------------------
    # FIRST FILTER ROW
    # ----------------------------------------------

    col1, col2, col3, col4 = st.columns(4)

    with col1:
        selected_vehicle = st.selectbox(
            "Select Vehicle Type", vehicle_options, key=f"{tab_key}_vehicle"
        )

    with col2:
        selected_dealer = st.selectbox(
            "Select Dealer", dealer_options, key=f"{tab_key}_dealer"
        )

    with col3:
        selected_ce = st.selectbox(
            "Select CE", ce_options, key=f"{tab_key}_ce"
        )

    with col4:
        selected_agent = st.selectbox(
            "Select QC Agent", agent_options, key=f"{tab_key}_agent"
        )

    # ----------------------------------------------
    # SECOND FILTER ROW
    # ----------------------------------------------

    col5, col6, col7 = st.columns([1, 1, 2])

    with col5:
        date_from = st.date_input("From", value=None, key=f"{tab_key}_date_from")

    with col6:
        date_to = st.date_input("To", value=None, key=f"{tab_key}_date_to")

    with col7:
        reg_search = st.text_input(
            "Registration No. / Ref Code",
            placeholder="Enter registration number or loan number",
            key=f"{tab_key}_reg_search"
        )

    # ----------------------------------------------
    # SEARCH AND RESET BUTTONS
    # ----------------------------------------------

    st.write("")

    empty_col, search_col, reset_col = st.columns([7, 1, 1])

    with search_col:
        st.button(
            "Search",
            key=f"{tab_key}_search_button",
            type="primary",
            width="stretch"
        )

    with reset_col:
        st.button(
            "Reset",
            key=f"{tab_key}_reset_button",
            type="secondary",
            width="stretch",
            on_click=reset_filters,
            args=(tab_key,)
        )

    if date_from and date_to and date_from > date_to:
        st.error("From date cannot be later than To date.")
        return

    # ----------------------------------------------
    # APPLY FILTERS
    # ----------------------------------------------

    filtered_records = list(records)

    if selected_vehicle != "All":
        filtered_records = [
            v for v in filtered_records if v["vehicle_type"] == selected_vehicle
        ]

    if selected_dealer != "All":
        filtered_records = [
            v for v in filtered_records if v["dealer"] == selected_dealer
        ]

    if selected_ce != "All":
        filtered_records = [
            v for v in filtered_records if v["ce_name"] == selected_ce
        ]

    if selected_agent == "Unassigned":
        filtered_records = [
            v for v in filtered_records
            if not str(v.get("last_assignee") or "").strip()
        ]

    elif selected_agent != "All":
        filtered_records = [
            v for v in filtered_records
            if str(v.get("last_assignee") or "").strip() == selected_agent
        ]

    if date_from:
        filtered_records = [
            v for v in filtered_records
            if v["request_date"].date() >= date_from
        ]

    if date_to:
        filtered_records = [
            v for v in filtered_records
            if v["request_date"].date() <= date_to
        ]

    if reg_search:
        search_text = reg_search.strip().lower()
        filtered_records = [
            v for v in filtered_records
            if (
                search_text in str(v["reg_no"]).lower()
                or search_text in str(v["loan_number"]).lower()
            )
        ]

    # The signed-in person's own vehicles that still need QC come first (oldest first);
    # everything else keeps its normal order below them.
    me = current_user()[0]
    mine = [v for v in filtered_records
            if str(v.get("last_assignee") or "").strip() == me and v.get("qc_status") not in NOT_ACTIVE]
    mine.sort(key=lambda v: v.get("request_date") or datetime.min)
    mine_ids = {id(v) for v in mine}
    filtered_records = mine + [v for v in filtered_records if id(v) not in mine_ids]

    # ----------------------------------------------
    # PAGINATION (10 per page)
    # ----------------------------------------------

    records_per_page = 10
    total_records = len(filtered_records)
    total_pages = max(1, math.ceil(total_records / records_per_page))

    page_key = f"{tab_key}_page"

    if page_key not in st.session_state:
        st.session_state[page_key] = 1

    current_page = min(st.session_state[page_key], total_pages)
    st.session_state[page_key] = current_page

    start_index = (current_page - 1) * records_per_page
    page_records = filtered_records[start_index:start_index + records_per_page]

    # ----------------------------------------------
    # DISPLAY TABLE
    # ----------------------------------------------

    st.divider()

    if page_records:

        render_vehicle_table(page_records, tab_key)

        if total_pages > 1:
            show_pagination(tab_key, total_records, current_page, total_pages)
        else:
            st.caption(f"Showing {total_records} of {len(records)} cases")

    else:
        st.warning("No matching vehicle requests found.")


# ==================================================
# DASHBOARD
# ==================================================

if selected_page == "Dashboard":

    today = date.today()

    st.markdown(
        '<div class="dash-header">'
        '<div class="dash-header-left">'
        '<div class="dash-header-icon">'
        '<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/>'
        '<rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>'
        '</svg></div>'
        '<div><div class="dash-header-title">Dashboard</div>'
        '<div class="dash-subtitle">Overview of vehicle QC activities</div></div>'
        '</div>'
        f'<div class="dash-header-date">📅 {today.strftime("%A, %d %b %Y")}</div>'
        '</div>'
        '<div class="dash-header-divider"></div>',
        unsafe_allow_html=True
    )

    total_qc = len(vehicles)

    assigned_qc = sum(1 for v in vehicles if v["last_assignee"])

    unassigned_qc = total_qc - assigned_qc

    approved_today = sum(
        1 for v in vehicles
        if (
            v["qc_status"] == "Approved"
            and v["request_date"].date() == today
        )
    )

    def share(part):
        return f"{round(part * 100 / total_qc)}% of all QC" if total_qc else "No QC yet"

    cards = [
        ("blue", "Total QC Listed", total_qc, "All vehicles in the list",
         '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>'),
        ("green", "QC Assigned", assigned_qc, share(assigned_qc),
         '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.9 1.9 6.5 5.5"/>'
         '<path d="M16.5 11l2 2 3.5-4"/>'),
        ("orange", "QC Unassigned", unassigned_qc, "Waiting for an executive" if unassigned_qc else "Everything is assigned",
         '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
        ("purple", "Approved Today", approved_today, "Final decision: Approved",
         '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
    ]

    stat_cards(cards)

    # ---- same 4 metrics, split out by business type (Repo / Retail) ----
    # purely additive: the combined cards above are untouched.
    def business_cards(label_prefix, subset):
        sub_total = len(subset)
        sub_assigned = sum(1 for v in subset if v["last_assignee"])
        sub_unassigned = sub_total - sub_assigned
        sub_approved_today = sum(
            1 for v in subset
            if v["qc_status"] == "Approved" and v["request_date"].date() == today
        )

        def sub_share(part):
            return f"{round(part * 100 / sub_total)}% of {label_prefix} QC" if sub_total else "No QC yet"

        return [
            ("blue", f"{label_prefix} QC Listed", sub_total, f"All {label_prefix} vehicles",
             '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>'),
            ("green", f"{label_prefix} Assigned", sub_assigned, sub_share(sub_assigned),
             '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.9 1.9 6.5 5.5"/>'
             '<path d="M16.5 11l2 2 3.5-4"/>'),
            ("orange", f"{label_prefix} Unassigned", sub_unassigned,
             "Waiting for an executive" if sub_unassigned else "Everything is assigned",
             '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
            ("purple", f"{label_prefix} Approved Today", sub_approved_today, "Final decision: Approved",
             '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
        ]

    st.markdown(
        '<div class="dash-section"><span class="dash-section-title">By Business Type</span>'
        '<span class="dash-section-line"></span></div>',
        unsafe_allow_html=True
    )

    st.markdown(
        '<span class="dash-group-label dash-group-repo">Repo</span>',
        unsafe_allow_html=True
    )
    stat_cards(business_cards("Repo", [v for v in vehicles if v["business_type"] == "B2B-Repo"]))

    st.markdown(
        '<span class="dash-group-label dash-group-retail">Retail</span>',
        unsafe_allow_html=True
    )
    stat_cards(business_cards("Retail", [v for v in vehicles if v["business_type"] == "B2B-Retail"]))


# ==================================================
# DEALER QC LIST
# ==================================================

elif selected_page == "Dealer QC List":

    st.title("Dealer QC List")
    st.caption("Manage vehicle requests, QC assignments and inspections.")

    _problem = st.session_state.pop("assign_notice", None)
    _done = st.session_state.pop("assign_done", None)

    if _problem:
        st.markdown(login_ui.notice("warning", "Not assigned", _problem), unsafe_allow_html=True)

    if _done:
        st.markdown(login_ui.notice("success", "Assigned", _done), unsafe_allow_html=True)

    _me, _my_role = current_user()
    _counts = open_counts()
    _bar, _info = st.columns([1, 3], vertical_alignment="center")

    if _bar.button("Bulk assign", key="open_bulk_assign", width="stretch"):
        bulk_assign_dialog()

    if not auth.is_manager(_my_role):
        _room = free_slots(_me, _counts)
        _info.caption(
            f"You have {_counts.get(_me, 0)} vehicle(s) waiting for QC"
            + (f" of {limit_for(_me)} allowed, {_room} more can be taken." if _room is not None else ".")
        )
    else:
        _info.caption("Tick several vehicles and give them to an executive in one step.")

    st.divider()

    closed_statuses = ["Hold", "Approved", "Rejected"]

    retail_cases = [
        v for v in vehicles
        if v["business_type"] == "B2B-Retail"
        and v["qc_status"] not in closed_statuses
    ]

    repo_cases = [
        v for v in vehicles
        if v["business_type"] == "B2B-Repo"
        and v["qc_status"] not in closed_statuses
    ]

    hold_cases = [v for v in vehicles if v["qc_status"] == "Hold"]
    approved_cases = [v for v in vehicles if v["qc_status"] == "Approved"]
    rejected_cases = [v for v in vehicles if v["qc_status"] == "Rejected"]

    if "active_queue" not in st.session_state:
        st.session_state.active_queue = "retail"

    queue_buttons = [
        ("B2B-Retail", "retail"),
        ("B2B-Repo", "repo"),
        ("Hold", "hold"),
        ("Approved", "approved"),
        ("Rejected", "rejected"),
    ]

    # The key carries an "_active" suffix on the selected queue so style.css
    # can show which queue is open while keeping each queue's own colour.
    with st.container(key="queue_button_group"):

        button_columns = st.columns(5, gap="small")

        for column, (label, queue_key) in zip(button_columns, queue_buttons):

            is_active = st.session_state.active_queue == queue_key

            with column:
                if st.button(
                    label,
                    key=f"queue_{queue_key}" + ("_active" if is_active else ""),
                    width="stretch"
                ):
                    st.session_state.active_queue = queue_key
                    st.rerun()

    st.divider()

    if st.session_state.active_queue == "retail":
        show_vehicle_queue("retail", "B2B-Retail Cases", retail_cases)

    elif st.session_state.active_queue == "repo":
        show_vehicle_queue("repo", "B2B-Repo Cases", repo_cases)

    elif st.session_state.active_queue == "hold":
        show_vehicle_queue("hold", "Hold Cases", hold_cases)

    elif st.session_state.active_queue == "approved":
        show_vehicle_queue("approved", "Approved Cases", approved_cases)

    elif st.session_state.active_queue == "rejected":
        show_vehicle_queue("rejected", "Rejected Cases", rejected_cases)


# ==================================================
# QC REPORTS
# ==================================================

elif selected_page == "QC Reports":

    st.title("QC Reports")
    st.caption("Every approved vehicle appears here. Use the filters to find a report.")

    # ----------------------------------------------
    # BUILD THE LIST OF APPROVED VEHICLES
    # ----------------------------------------------

    _approved_info = db.get_decisions("Approved")

    def _parse_saved_time(text):
        try:
            return datetime.strptime(text, "%d-%m-%Y %I:%M %p")
        except (TypeError, ValueError):
            return None

    report_rows = []

    for v in vehicles:

        if v.get("qc_status") != "Approved":
            continue

        info = _approved_info.get(get_case_key(v))

        # Only vehicles really approved in the workspace are listed (the
        # "Approved" status of the sample records is ignored here).
        if not info:
            continue

        approved_at = _parse_saved_time(info.get("at"))
        request_date = v.get("request_date")

        report_rows.append(
            {
                "vehicle": v,
                "reg_no": v.get("reg_no", ""),
                "loan_number": v.get("loan_number", ""),
                "vehicle_type": v.get("vehicle_type", ""),
                "dealer": v.get("dealer", ""),
                "ce_name": v.get("ce_name", ""),
                "city": v.get("city", ""),
                "product_type": v.get("product_type", ""),
                "business_type": v.get("business_type", ""),
                "approved_at": approved_at or request_date,
                "approved_by": info.get("by_user") or "—",
                "has_saved_approval": bool(info),
            }
        )

    report_rows.sort(
        key=lambda r: r["approved_at"] if hasattr(r["approved_at"], "year") else datetime.min,
        reverse=True,
    )

    def _options(field):
        return ["All"] + sorted({str(r[field]) for r in report_rows if r[field]}, key=str.casefold)

    def reset_report_filters():
        for key in list(st.session_state.keys()):
            if key.startswith("rep_"):
                del st.session_state[key]

    if not report_rows:
        st.info(
            "No approved vehicles yet. A vehicle appears here as soon as you "
            "click Approve QC in its workspace."
        )

    else:

        # ------------------------------------------
        # FILTERS
        # ------------------------------------------

        c1, c2, c3, c4 = st.columns(4)

        with c1:
            f_vehicle = st.selectbox("Vehicle Category", _options("vehicle_type"), key="rep_vehicle")
        with c2:
            f_dealer = st.selectbox("Client / Dealer", _options("dealer"), key="rep_dealer")
        with c3:
            f_city = st.selectbox("City", _options("city"), key="rep_city")
        with c4:
            f_ce = st.selectbox("CE", _options("ce_name"), key="rep_ce")

        c5, c6, c7, c8 = st.columns(4)

        with c5:
            f_product = st.selectbox("Product Type", _options("product_type"), key="rep_product")
        with c6:
            f_business = st.selectbox("Business Type", _options("business_type"), key="rep_business")
        with c7:
            f_from = st.date_input("Approved From", value=None, key="rep_from")
        with c8:
            f_to = st.date_input("Approved To", value=None, key="rep_to")

        s1, s2, s3 = st.columns([6, 1, 1])

        with s1:
            f_search = st.text_input(
                "Search",
                placeholder="Registration number, loan number, client, CE or city",
                key="rep_search",
                label_visibility="collapsed",
            )
        with s2:
            st.button("Search", key="rep_search_btn", type="primary", width="stretch")
        with s3:
            st.button("Reset", key="rep_reset_btn", width="stretch", on_click=reset_report_filters)

        if f_from and f_to and f_from > f_to:
            st.error("From date cannot be later than To date.")
            st.stop()

        # ------------------------------------------
        # APPLY FILTERS
        # ------------------------------------------

        shown = report_rows

        for field, chosen in [
            ("vehicle_type", f_vehicle), ("dealer", f_dealer), ("city", f_city),
            ("ce_name", f_ce), ("product_type", f_product), ("business_type", f_business),
        ]:
            if chosen != "All":
                shown = [r for r in shown if str(r[field]) == chosen]

        if f_from:
            shown = [r for r in shown if hasattr(r["approved_at"], "date") and r["approved_at"].date() >= f_from]
        if f_to:
            shown = [r for r in shown if hasattr(r["approved_at"], "date") and r["approved_at"].date() <= f_to]

        if f_search.strip():
            text = f_search.strip().lower()
            shown = [
                r for r in shown
                if any(text in str(r[k]).lower() for k in ("reg_no", "loan_number", "dealer", "ce_name", "city"))
            ]

        # ------------------------------------------
        # SUMMARY + TABLE
        # ------------------------------------------

        today = date.today()
        m1, m2, m3 = st.columns(3)
        m1.metric("Approved vehicles", len(report_rows))
        m2.metric("Matching filters", len(shown))
        m3.metric(
            "Approved this month",
            sum(
                1 for r in report_rows
                if hasattr(r["approved_at"], "month")
                and (r["approved_at"].year, r["approved_at"].month) == (today.year, today.month)
            ),
        )

        if not shown:
            st.warning("No reports match these filters.")

        else:
            csv_lines = [
                "Dealer,CE,City,Registration No.,Vehicle Category,Loan No.,"
                "Product,Business Type,Approved On,Approved By"
            ]
            for r in shown:
                values = [
                    r["dealer"], r["ce_name"], r["city"], r["reg_no"], r["vehicle_type"],
                    r["loan_number"], r["product_type"], r["business_type"],
                    r["approved_at"].strftime("%d %b %Y, %I:%M %p")
                    if hasattr(r["approved_at"], "strftime") else "",
                    r["approved_by"],
                ]
                csv_lines.append(
                    ",".join('"' + str(x).replace('"', '""') + '"' for x in values)
                )

            _left, _right = st.columns([5, 1])

            with _right:
                st.download_button(
                    "Download CSV",
                    "\n".join(csv_lines),
                    file_name="qc_reports.csv",
                    mime="text/csv",
                    width="stretch",
                )

            records_per_page = 10
            total_pages = max(1, math.ceil(len(shown) / records_per_page))
            current_page = min(st.session_state.get("rep_page", 1), total_pages)
            st.session_state["rep_page"] = current_page

            start = (current_page - 1) * records_per_page
            render_report_table(shown[start:start + records_per_page])

            if total_pages > 1:
                show_pagination("rep", len(shown), current_page, total_pages)
            else:
                st.caption(f"Showing {len(shown)} of {len(report_rows)} reports")


# ==================================================
# SETTINGS
# ==================================================

elif selected_page == "TPA Upload" and _role in ("TPA", "Admin", "Manager"):

    st.title("Vehicle Upload")
    st.caption(
        "Upload the vehicle photos and the few details you have. Everything else "
        "is filled in by the QC team. After you submit, the vehicle appears in the QC list."
    )

    tpa_rules = rules.load()
    BUSINESS = {"Repo": "B2B-Repo", "Retail": "B2B-Retail"}
    TPA_DOCUMENT_TYPES = [
        "Select Type", "RC", "Insurance", "Chassis Number", "Engine Number",
        "VIN Plate", "Inventory Yard Copy", "Other",
    ]

    if st.session_state.get("tpa_notice"):
        st.success(st.session_state.pop("tpa_notice"))

    vehicle_types = sorted(
        {str(v.get("vehicle_type") or "").strip() for v in vehicles} - {""}
        | {tpa_rules["tpa_vehicle_type"]}
    )

    with st.form("tpa_upload", clear_on_submit=True):

        c1, c2 = st.columns(2)
        reg_text = c1.text_input("Vehicle Reg. No *", placeholder="DL01AB1234")
        business = c2.radio("Business Type *", list(BUSINESS), index=None, horizontal=True)

        c3, c4, c4b = st.columns(3)
        loan_text = c3.text_input("Loan / Ref No", help="Leave empty and a reference number is generated.")
        dealer_text = c4.text_input("Dealer / Party name")
        ce_text = c4b.text_input("CE Name")

        c5, c6, c7, c8 = st.columns(4)
        city_text = c5.text_input("City")
        vtype = c6.selectbox(
            "Vehicle Type", vehicle_types,
            index=vehicle_types.index(tpa_rules["tpa_vehicle_type"]),
        )
        product_text = c7.text_input("Product Type", value=tpa_rules["tpa_product_type"])
        odometer = c8.number_input("Odometer (km)", min_value=0, step=1)

        note = st.text_area("Remarks (optional)", height=75)

        photo_files = st.file_uploader(
            f"Vehicle photos * (at least {tpa_rules['tpa_min_photos']})",
            type=["jpg", "jpeg", "png", "webp"],
            accept_multiple_files=True,
        )
        doc_files = st.file_uploader(
            "Document images / PDFs: RC, insurance, chassis, engine plate (optional)",
            type=["pdf", "jpg", "jpeg", "png"],
            accept_multiple_files=True,
        )
        doc_type = st.selectbox(
            "Document type (applies to the documents above; QC can change it later)",
            TPA_DOCUMENT_TYPES,
        )
        video_files = st.file_uploader(
            "Videos (optional)", type=["mp4", "mov", "webm", "m4v"],
            accept_multiple_files=True,
        )

        submit = st.form_submit_button("Submit vehicle", type="primary")

    if submit:
        reg_clean = "".join(ch for ch in reg_text.upper() if ch.isalnum())
        problems = []

        if len(reg_clean) < 4:
            problems.append("Enter the vehicle registration number.")
        if business is None:
            problems.append("Choose the business type: Repo or Retail.")
        if len(photo_files or []) < tpa_rules["tpa_min_photos"]:
            problems.append(f"Upload at least {tpa_rules['tpa_min_photos']} photo(s).")

        loan_clean = loan_text.strip() or db.tpa_next_loan_number()
        case_key = f"{loan_clean}::{reg_clean}"

        if not problems and any(get_case_key(v) == case_key for v in base_vehicles):
            problems.append("This vehicle is already in the QC list.")

        if problems:
            st.error("Not submitted:\n" + "\n".join(f"- {p}" for p in problems))
        else:
            with st.spinner("Saving photos..."):
                photos, seen, unreadable = [], set(), []

                for upload in photo_files:
                    raw = upload.getvalue()
                    photo_id = hashlib.md5(raw).hexdigest()

                    if photo_id in seen:
                        continue

                    try:
                        image = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
                    except Exception:
                        unreadable.append(upload.name)
                        continue

                    image.thumbnail((2400, 2400))
                    buffer = io.BytesIO()
                    image.save(buffer, format="JPEG", quality=92)
                    seen.add(photo_id)
                    photos.append({
                        "id": photo_id, "name": upload.name, "tag": "Select Part",
                        "image_bytes": buffer.getvalue(), "original_bytes": buffer.getvalue(),
                    })

                videos = [
                    {"id": hashlib.md5(v.getvalue()).hexdigest(), "name": v.name, "bytes": v.getvalue()}
                    for v in (video_files or [])
                ]

            documents, doc_seen = [], set()
            for upload in doc_files or []:
                raw = upload.getvalue()
                doc_id = hashlib.md5(raw).hexdigest()
                if doc_id in doc_seen:
                    continue
                doc_seen.add(doc_id)
                documents.append({
                    "id": doc_id, "name": upload.name, "bytes": raw, "doc_type": doc_type,
                    "is_image": upload.name.lower().endswith((".jpg", ".jpeg", ".png")),
                })

            if unreadable:
                st.error("Not submitted. These files are not valid images: " + ", ".join(unreadable))
            elif len(photos) < tpa_rules["tpa_min_photos"]:
                st.error(f"Not submitted: upload at least {tpa_rules['tpa_min_photos']} different photo(s).")
            else:
                form_values = {"Basic Vehicle Detail_Reg. No": reg_clean}
                if odometer:
                    form_values["Basic Vehicle Detail_Odometer Reading"] = int(odometer)

                me = st.session_state["auth_user"]
                created = db.create_tpa_submission(
                    {
                        "case_key": case_key, "reg_no": reg_clean, "loan_number": loan_clean,
                        "dealer": dealer_text.strip(), "city": city_text.strip(),
                        "ce_name": ce_text.strip(),
                        "vehicle_type": vtype, "product_type": product_text.strip(),
                        "business_type": BUSINESS[business], "odometer": int(odometer),
                        "remarks": note.strip(), "tpa_username": me["username"],
                        "tpa_name": me["name"],
                    },
                    form_values, photos, videos, documents,
                )

                if created:
                    st.session_state["tpa_notice"] = (
                        f"Submitted: {reg_clean} ({business}), {len(photos)} photo(s), {len(documents)} document(s). "
                        f"Reference {loan_clean}. It is now in the QC list."
                    )
                    st.rerun()
                else:
                    st.error("This vehicle was already submitted.")


elif selected_page == "My Submissions" and _role == "TPA":

    st.title("My Submissions")
    mine = db.list_tpa_submissions(st.session_state["auth_user"]["username"])

    if not mine:
        st.info("You have not submitted any vehicle yet.")
    else:
        st.dataframe(
            [
                {
                    "Reg. No": t["reg_no"],
                    "Ref No": t["loan_number"],
                    "Business": t["business_type"].replace("B2B-", ""),
                    "Dealer": t["dealer"] or "—",
                    "City": t["city"] or "—",
                    "CE": t.get("ce_name") or "—",
                    "Photos": t["photo_count"],
                    "Submitted": t["submitted_at"].strftime("%d-%m-%Y %I:%M %p"),
                    "QC status": "Pending" if t["qc_status"] in ("Pending", "Draft") else t["qc_status"],
                }
                for t in mine
            ],
            hide_index=True,
            width="stretch",
        )


# ==================================================
# MONITORING (managers): sign-in times, decisions and time taken per executive
# ==================================================

elif selected_page == "QC TAT":

    st.title("QC TAT")
    st.caption("Approved, Hold and Rejected cases per day, and the time a QC takes")

    _me, _role = current_user()
    _manager = auth.is_manager(_role)

    c1, c2, _gap = st.columns([1, 1, 2])
    _range = c1.date_input(
        "Date",
        value=(date.today(), date.today()), max_value=date.today(), key="tat_day",
        help="Today by default. Pick a start and an end date to filter.",
    )
    _range = _range if isinstance(_range, (list, tuple)) else (_range,)
    tat_day = _range[0]
    tat_end = _range[1] if len(_range) > 1 else _range[0]

    if _manager:
        _names = [u["name"] for u in db.list_users() if u["active"] and u["role"] == "Executive"]
        _pick = c2.selectbox("Executive", ["All executives"] + _names, key="tat_who")
    else:
        _pick = _me

    _everyone = _pick == "All executives"
    _log = db.get_decision_log()
    _people = [u["name"] for u in db.list_users() if u["active"] and u["role"] == "Executive"] if _manager else [_me]
    _result = monitor.tat(tat_day, _people, db.get_case_opens(), _log, tat_end)
    _rows = [r for r in _result["table"] if _everyone or r["Executive"] == _pick]
    _cases = [x for x in _result["cases"] if _everyone or x["Executive"] == _pick]
    _avgs = [r["_avg"] for r in _rows if r["_avg"] is not None]

    stat_cards([
        ("purple", "Approved", sum(r["Approved"] for r in _rows), "Standing approvals",
         '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
        ("orange", "Hold", sum(r["Hold"] for r in _rows), "Currently on hold",
         '<circle cx="12" cy="12" r="9"/><path d="M10 9v6M14 9v6"/>'),
        ("blue", "Rejected", sum(r["Rejected"] for r in _rows), "Standing rejections",
         '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>'),
        ("green", "Avg TAT", monitor.minutes_text(sum(_avgs) / len(_avgs)) if _avgs else "-", "Open to decision",
         '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    ])

    if _manager and _everyone:
        st.subheader("All executives")
        st.dataframe(pd.DataFrame(_rows).drop(columns=["_avg"]), hide_index=True, width="stretch")

    st.subheader("Day by day")
    _span = min((tat_end - tat_day).days, 92)
    _days = [tat_end - timedelta(days=i) for i in range(_span + 1)]
    st.dataframe(
        pd.DataFrame(monitor.daily_counts(_days, None if _everyone else _pick, _log)),
        hide_index=True, width="stretch",
    )

    with st.expander(f"Cases decided in this period ({len(_cases)})", expanded=True):
        if _cases:
            st.dataframe(
                pd.DataFrame(_cases).drop(columns=["_at"]),
                hide_index=True, width="stretch",
            )
        else:
            st.caption("No decision stands in this period.")

    st.caption(
        "Each case is counted once, by its latest decision. If a case was approved and later put on Hold, "
        "it counts as Hold (Approved goes down by one), and if it is approved again it counts as Approved. "
        "TAT is the time from opening the vehicle to the decision."
    )


elif selected_page == "AI Accuracy" and auth.is_manager(current_user()[1]):

    st.title("AI Accuracy")
    st.caption(
        "How often the AI's own suggestion matched what the case was finally recorded as, "
        "measured only from decided cases (Approved, Hold or Rejected). Internal only: "
        "this never appears in the client report."
    )

    _a = accuracy.compute()

    if not _a["cases_with_data"]:
        st.info(
            "No decided case has AI results saved yet. Run \"Check all images with AI\" on a few "
            "real cases and take them to a decision (Approve, Hold or Reject), then come back here."
        )
    else:
        st.caption(f"Based on {_a['cases_with_data']} decided case(s) out of {_a['cases_total']} total.")

        stat_cards([
            ("purple", "Part tagging", f"{_a['part_pct']}%" if _a["part_pct"] is not None else "-",
             f"{_a['part_kept']} of {_a['part_total']} confident tags kept as-is",
             '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
            ("blue", "Other form fields", f"{_a['other_field_pct']}%" if _a["other_field_pct"] is not None else "-",
             f"{_a['other_field_kept']} of {_a['other_field_total']} AI-filled fields kept",
             '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
        ])

        if _a["fields"]:
            st.subheader("Numbers the AI reads from documents")
            st.dataframe(pd.DataFrame(_a["fields"]), hide_index=True, width="stretch")
        else:
            st.caption("No decided case has a chassis, engine or registration number read by the AI yet.")

        st.subheader("Where the AI's part tag was changed most")

        if _a["top_confusions"]:
            st.dataframe(pd.DataFrame(_a["top_confusions"]), hide_index=True, width="stretch")
        else:
            st.caption("Every confident part tag was kept as-is. Nothing to show yet.")

        st.caption(
            "\"Kept\" means the final answer still matches the AI's first suggestion, not that it was "
            "definitely correct — a tag nobody looked at closely also counts as kept. Use this as a "
            "direction, and tell Claude about any case where you know the AI was wrong so the examples "
            "can be used to improve it."
        )


elif selected_page == "Monitoring" and auth.is_manager(current_user()[1]):

    st.title("Monitoring")
    st.caption("Who signed in, what they decided and how long a QC took")

    pick, _ = st.columns([1, 3])
    day = pick.date_input("Date", value=date.today(), max_value=date.today(), key="monitor_day")

    _people = [u["name"] for u in db.list_users() if u["active"] and u["role"] == "Executive"]
    _pending = {}

    for _v in vehicles:
        if _v["last_assignee"] and _v["qc_status"] not in NOT_ACTIVE:
            _pending[_v["last_assignee"]] = _pending.get(_v["last_assignee"], 0) + 1

    report = monitor.build(
        day, _people, db.get_sessions(), db.get_case_opens(), db.get_decision_log(), _pending
    )
    table = report["table"]
    _pending_total = sum(r["Pending now"] for r in table)

    for _row in table:
        _limit = limit_for(_row["Executive"])
        _row["Pending now"] = f'{_row["Pending now"]} / {_limit}' if _limit > 0 else _row["Pending now"]

    signed_in = [r for r in table if r["First login"] != "-"]
    online = [r for r in table if r["Status"] == "Online"]
    approved = sum(r["Approved"] for r in table)
    decided = sum(r["Total decided"] for r in table)
    averages = [r["_avg"] for r in table if r["_avg"] is not None]

    stat_cards([
        ("blue", "Signed in", len(signed_in), f"{len(online)} online right now" if day == date.today() else "On this date",
         '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.9 1.9 6.5 5.5"/><path d="M17 8h5M19.5 5.5v5"/>'),
        ("purple", "Approved", approved, f"{decided} decisions in total",
         '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>'),
        ("orange", "Avg time per QC", monitor.minutes_text(sum(averages) / len(averages)) if averages else "-",
         "Open to decision",
         '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
        ("green", "Pending now", _pending_total, "Assigned, not yet decided",
         '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>'),
    ])

    st.subheader("Executives")

    if table:
        st.dataframe(
            pd.DataFrame(table).drop(columns=["_avg"]),
            hide_index=True,
            width="stretch",
        )
    else:
        st.caption("No executives yet.")

    with st.expander(f"Every sign-in and sign-out ({len(report['sessions'])})"):
        if report["sessions"]:
            st.dataframe(pd.DataFrame(report["sessions"]), hide_index=True, width="stretch")
        else:
            st.caption("Nobody signed in on this date.")

    with st.expander(f"Decisions of the day ({len(report['decisions'])})", expanded=True):
        if report["decisions"]:
            st.dataframe(pd.DataFrame(report["decisions"]), hide_index=True, width="stretch")
        else:
            st.caption("No decision was made on this date.")

    st.caption(
        "A sign-out is the Sign out button. If someone just closes the browser, the session ends "
        "after the idle limit (Workspace Rules, 15 minutes by default) and shows as Timed out with the last time they were active. "
        "Time taken counts from the first time the vehicle was opened. History starts from when this "
        "update was installed."
    )


elif selected_page == "Workspace Rules" and auth.is_manager(current_user()[1]):

    st.title("Workspace Rules")
    st.caption(
        "Decide what executives must fill in the inspection form. Rules apply to "
        "every vehicle straight away. Executives cannot approve a vehicle until "
        "every required item is complete (Save Draft, Hold and Reject are never blocked)."
    )

    current = rules.load()

    with st.form("workspace_rules"):

        st.subheader("Before a vehicle can be approved")

        g1, g2, g3 = st.columns(3)
        min_photos = g1.number_input("Minimum photos", 0, 100, int(current["min_photos"]))
        min_videos = g2.number_input("Minimum videos", 0, 20, int(current["min_videos"]))
        min_docs = g3.number_input("Minimum documents", 0, 50, int(current["min_documents"]))
        idle_minutes = st.number_input(
            "Sign out automatically after this many minutes without use (0 = never)",
            0, 600, int(current["idle_logout_minutes"]),
        )
        profile_required = st.checkbox(
            "A photo must be tagged Profile Photo to approve (it becomes the cover photo of the report)",
            value=bool(current["profile_photo_required"]),
        )
        st.subheader("Images")
        e1, e2 = st.columns(2)
        photo_text = e1.text_input(
            "Extra PHOTO names (comma separated)",
            value=", ".join(current["custom_photo_tags"]),
            help="An image given one of these names stays in the Photos tab. Example: Spare Wheel, Jack",
        )
        doc_text = e2.text_input(
            "Extra DOCUMENT names (comma separated)",
            value=", ".join(current["custom_doc_tags"]),
            help="An image given one of these names moves to the Documents tab. Example: Service Book, Form 29",
        )
        st.caption("New names appear in the tag dropdown of Photos and Documents. "
                   "After saving they can also be chosen as required below.")
        all_names = list(dict.fromkeys(
            [t for t in VEHICLE_PARTS if t not in ("Select Part", "Other")]
            + DOCUMENT_TAGS + current["custom_photo_tags"] + current["custom_doc_tags"]
        ))
        required_images = st.multiselect(
            "Required images (a warning is shown while one is missing; approval is never blocked)",
            all_names,
            default=[n for n in current["required_images"] if n in all_names],
        )
        st.subheader("Workload")
        max_open = st.number_input(
            "Most vehicles one executive may have waiting for QC (0 = no limit)",
            0, 500, int(current["max_open_per_executive"]),
            help="Counts vehicles assigned to the executive that are still waiting for QC. Once a decision is "
                 "made (Approved, Rejected or Hold) the vehicle stops counting. An executive at the limit "
                 "cannot assign or take over another vehicle. A manager can still go above it in Bulk assign.",
        )
        limit_rows = pd.DataFrame({
            "Executive": EXECUTIVE_NAMES,
            "Own limit (empty = use the number above)": [
                current["executive_limits"].get(n) for n in EXECUTIVE_NAMES
            ],
        })
        limit_table = st.data_editor(
            limit_rows, hide_index=True, width="stretch", disabled=["Executive"], key="exec_limit_table",
            column_config={"Own limit (empty = use the number above)": st.column_config.NumberColumn(
                min_value=0, max_value=500, step=1)},
        )
        approve_remarks = st.checkbox(
            "Decision remarks required to approve (always required for Hold and Reject)",
            value=bool(current["approve_remarks_required"]),
        )

        st.subheader("TPA upload panel")
        t1, t2, t3 = st.columns(3)
        tpa_vtype = t1.text_input("Default vehicle type", value=current["tpa_vehicle_type"])
        tpa_product = t2.text_input("Default product type", value=current["tpa_product_type"])
        tpa_min = t3.number_input("Minimum photos from TPA", 1, 100, int(current["tpa_min_photos"]))

        st.subheader("AI form filling")
        ai_fallback = st.selectbox(
            "When the photos cannot decide a dropdown, fill it with a default",
            ["Yes: Average / Ok / Good / Not Applicable / Not Available", "No: leave it empty"],
            index=1 if not current["ai_fallback"] else 0,
            help="Each dropdown gets the first of these it has: Average, Ok, Good, 40-60%, "
                 "Not Applicable, Not Available. The field is marked as a default so the "
                 "executive still checks it.",
        )
        ai_conf = st.slider(
            "Minimum AI confidence (%) to fill a field. Below this the AI only shows a hint.",
            30, 100, int(current["ai_min_confidence"]),
        )

        st.subheader("Form fields")
        st.caption(
            "Required = must be filled to approve.  Locked = executives cannot change it "
            "(managers can).  Default = filled automatically in a new inspection; for a "
            "dropdown type one of the listed values, for a date type 2026-12-31."
        )

        every_required = st.checkbox("Mark every field required when I save (overrides the table below)")

        tabs = st.tabs(list(CATEGORIES.keys()))
        editors = {}
        remarks_boxes = {}

        for tab, (category, fields) in zip(tabs, CATEGORIES.items()):
            with tab:
                remarks_boxes[category] = st.checkbox(
                    "QC Remarks box is required in this category",
                    value=rules.remarks_required(current, category),
                    key=f"wr_rem_{category}",
                )

                table = []
                for label, field_type, options in fields:
                    rule = rules.field_rule(current, category, label)
                    table.append({
                        "Field": label,
                        "Type": field_type,
                        "Allowed values": ", ".join(o for o in (options or []) if o != "Select"),
                        "Required": rule["required"],
                        "Locked": rule["locked"],
                        "Default": rule["default"],
                    })

                editors[category] = st.data_editor(
                    pd.DataFrame(table),
                    hide_index=True,
                    width="stretch",
                    disabled=["Field", "Type", "Allowed values"],
                    key=f"wr_table_{category}",
                    column_config={
                        "Required": st.column_config.CheckboxColumn(width="small"),
                        "Locked": st.column_config.CheckboxColumn(width="small"),
                        "Allowed values": st.column_config.TextColumn(width="large"),
                    },
                )

        saved_clicked = st.form_submit_button("Save rules", type="primary")

    if saved_clicked:
        def _names(text):
            built_in = set(VEHICLE_PARTS) | set(DOCUMENT_TYPES)
            return [n for n in dict.fromkeys(x.strip() for x in text.split(",")) if n and n not in built_in]

        new_rules = {
            "fields": {},
            "categories": {},
            "min_photos": int(min_photos),
            "min_videos": int(min_videos),
            "min_documents": int(min_docs),
            "approve_remarks_required": bool(approve_remarks),
            "profile_photo_required": bool(profile_required),
            "idle_logout_minutes": int(idle_minutes),
            "max_open_per_executive": int(max_open),
            "executive_limits": {
                row["Executive"]: int(row["Own limit (empty = use the number above)"])
                for _, row in limit_table.iterrows()
                if pd.notna(row["Own limit (empty = use the number above)"])
            },
            "custom_photo_tags": _names(photo_text),
            "custom_doc_tags": [n for n in _names(doc_text) if n not in _names(photo_text)],
            "required_images": list(required_images),
            "tpa_vehicle_type": tpa_vtype.strip() or "Car",
            "tpa_product_type": tpa_product.strip(),
            "tpa_min_photos": int(tpa_min),
            "ai_min_confidence": int(ai_conf),
            "ai_fallback": "auto" if ai_fallback.startswith("Yes") else "",
        }
        errors = []

        for category, fields in CATEGORIES.items():
            if remarks_boxes[category]:
                new_rules["categories"][category] = {"remarks_required": True}

            rows = editors[category].to_dict("records")

            for (label, field_type, options), row in zip(fields, rows):
                default = str(row["Default"] or "").strip()
                problem = rules.default_problem(field_type, options, default)

                if problem:
                    errors.append(f"{category} / {label}: default {problem}.")
                    continue

                required = True if every_required else bool(row["Required"])
                locked = bool(row["Locked"])

                if not required or locked or default:
                    new_rules["fields"][f"{category}::{label}"] = {
                        "required": required, "locked": locked, "default": default,
                    }

        if errors:
            st.error("Nothing was saved. Please fix:\n" + "\n".join(f"- {e}" for e in errors))
        else:
            rules.save(new_rules)
            st.success("Workspace rules saved. They apply to vehicles opened from now on.")


elif selected_page == "AI Training" and auth.is_manager(_role):

    st.title("AI Training")
    st.info(
        "Teach the AI what you mean. This does not retrain the AI model itself: your example "
        "photos and written rules are sent along with every AI check, which usually makes it "
        "follow your meaning of dent, scratch, left and right. 3 to 5 clear photos per label "
        "is plenty. Use typical, easy-to-see photos."
    )

    fillable = {
        category: [f for f in fields if f[1] == "select"]
        for category, fields in ai.fillable_fields().items()
        if category not in ("Basic Vehicle Detail", "Documentation")
    }
    me_name = current_user()[0]
    PART_CHOICES = [p for p in VEHICLE_PARTS if p != "Select Part"]

    def label_picker(prefix):
        """Choose what a photo is. Returns (kind, category, field, value)."""
        what = st.radio(
            "What do you want to teach?",
            ["Which part or side is this photo?", "What condition does this photo show?"],
            horizontal=True, key=f"{prefix}_kind",
        )

        if what.startswith("Which"):
            value = st.selectbox("This photo shows", PART_CHOICES, key=f"{prefix}_part")
            return "part", "", "", value

        c1, c2, c3 = st.columns(3)
        category = c1.selectbox("Section", list(fillable), key=f"{prefix}_cat")
        field = c2.selectbox("Field", [f[0] for f in fillable[category]], key=f"{prefix}_field")
        options = next(f[2] for f in fillable[category] if f[0] == field)
        value = c3.selectbox(
            "It is", [o for o in options if o != "Select"], key=f"{prefix}_value"
        )
        return "condition", category, field, value

    tab_teach, tab_lib, tab_rules, tab_test = st.tabs(
        ["Teach with photos", "Example library", "Written rules", "Test the AI"]
    )

    with tab_teach:
        kind, category, field, value = label_picker("teach")
        note = st.text_area(
            "Explain it in your words (optional but powerful)",
            placeholder="Example: this is the RIGHT side, the front of the car points to the right of the picture."
            if kind == "part" else "Example: dent = pressed-in metal, even if the paint is not broken.",
            key="teach_note", height=75,
        )
        files = st.file_uploader(
            "Photos (one or many, all with the same label)",
            type=["jpg", "jpeg", "png", "webp"], accept_multiple_files=True,
            key=f"teach_files_{st.session_state.get('teach_nonce', 0)}",
        )

        if st.button("Save as examples", type="primary", key="teach_save"):
            saved = 0

            for upload in files or []:
                try:
                    small = ai.prepare_example(upload.getvalue())
                except Exception:
                    st.error(f"{upload.name} is not a valid image.")
                    continue

                db.add_example(kind, category, field, value, note.strip(), small, me_name)
                saved += 1

            if saved:
                st.session_state["teach_notice"] = f"Saved {saved} example(s) for: {value}."
                st.session_state["teach_nonce"] = st.session_state.get("teach_nonce", 0) + 1
                st.rerun()
            elif not files:
                st.error("Choose at least one photo.")

        if st.session_state.get("teach_notice"):
            st.success(st.session_state.pop("teach_notice"))

    with tab_lib:
        everything = db.list_examples()

        if not everything:
            st.info("No examples yet. Add some in the first tab.")
        else:
            counts = {}
            for e in everything:
                name = e["value"] if e["kind"] == "part" else f"{e['field']} = {e['value']}"
                counts[name] = counts.get(name, 0) + 1

            st.caption(f"{len(everything)} example(s). " + "  |  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))

            f1, f2 = st.columns([2, 3])
            show_kind = f1.selectbox("Show", ["All", "Part or side", "Condition"], key="lib_kind")
            search = f2.text_input("Search label or note", key="lib_search").strip().lower()

            shown = [
                e for e in everything
                if (show_kind == "All" or (show_kind == "Part or side") == (e["kind"] == "part"))
                and (not search or search in (e["value"] + e["field"] + e["note"]).lower())
            ]

            pages = max(1, -(-len(shown) // 12))
            page_no = st.number_input("Page", 1, pages, 1, key="lib_page") if pages > 1 else 1

            for row_start in range(0, len(shown[(page_no - 1) * 12:(page_no) * 12]), 4):
                chunk = shown[(page_no - 1) * 12:(page_no) * 12][row_start:row_start + 4]
                columns = st.columns(4)

                for column, e in zip(columns, chunk):
                    with column.container(border=True):
                        st.image(db.get_example_image(e["id"]), width="stretch")
                        st.markdown(
                            f"**{e['value']}**" + (f"  \n{e['field']}" if e["field"] else "")
                            + (f"  \n_{e['note']}_" if e["note"] else "")
                        )
                        st.caption(f"{e['created_by']} · {e['created_at']}")
                        if st.button("Delete", key=f"del_example_{e['id']}", width="stretch"):
                            db.delete_example(e["id"])
                            st.rerun()

    with tab_rules:
        saved_rules = ai.load_guidelines()

        with st.form("ai_rules"):
            general = st.text_area(
                "General rules for the AI",
                value=saved_rules["general"], height=150,
                placeholder="Example:\nLeft and right are the vehicle's own left and right, as seen by its driver.\n"
                            "Ignore dust and reflections. A small stone chip is not a dent.",
            )
            st.caption("Meanings of your own words. Add a row for each (use + at the bottom of the table).")
            terms = st.data_editor(
                pd.DataFrame(saved_rules["terms"] or [], columns=["term", "meaning"]),
                num_rows="dynamic", hide_index=True, width="stretch",
                column_config={
                    "term": st.column_config.TextColumn("Word", width="small"),
                    "meaning": st.column_config.TextColumn("What it means for us", width="large"),
                },
            )
            save_rules_clicked = st.form_submit_button("Save rules", type="primary")

        if save_rules_clicked:
            clean = [
                {"term": str(r["term"]).strip(), "meaning": str(r["meaning"]).strip()}
                for r in terms.to_dict("records")
                if str(r.get("term") or "").strip() and str(r.get("meaning") or "").strip()
                and str(r["term"]) != "nan" and str(r["meaning"]) != "nan"
            ]
            ai.save_guidelines(general.strip(), clean)
            st.success("Rules saved. The AI uses them from the next check.")

    with tab_test:
        st.caption("Try the AI on one photo. If it is wrong, save the correct answer as an example right here.")
        kind_t, category_t, field_t, value_t = label_picker("test")
        test_file = st.file_uploader("Photo to test", type=["jpg", "jpeg", "png", "webp"], key="test_file")

        if test_file is not None:
            st.image(test_file, width=320)

            if st.button("Ask the AI", key="test_run"):
                raw = test_file.getvalue()
                try:
                    with st.spinner("Asking the AI..."):
                        if kind_t == "part":
                            found = ai.analyze_photo(raw, PART_CHOICES + ["Select Part"])
                            st.session_state["test_result"] = (
                                f"Part: **{found['part']}** ({int(found['confidence'] * 100)}% sure)  \n"
                                f"View: {found['view'] or '-'}  \nPhoto quality: {found['quality']}"
                            )
                        else:
                            field_tuple = next(f for f in fillable[category_t] if f[0] == field_t)
                            answers, _log = ai.suggest_category(category_t, [field_tuple], [(raw, "test")])
                            got = answers.get(field_t)
                            st.session_state["test_result"] = (
                                f"{field_t}: **{got['value']}** ({int(got['confidence'] * 100)}% sure)  \n{got['reason']}"
                                if got else f"{field_t}: the AI could not decide from this photo."
                            )
                except ai.AIError as error:
                    st.session_state["test_result"] = f"Error: {error}"

            if st.session_state.get("test_result"):
                st.info(st.session_state["test_result"])
                note_t = st.text_input("Note for the example (optional)", key="test_note")

                if st.button(f"The correct answer is: {value_t}. Save as example", key="test_save"):
                    db.add_example(kind_t, category_t, field_t, value_t, note_t.strip(),
                                   ai.prepare_example(test_file.getvalue()), me_name)
                    st.session_state.pop("test_result", None)
                    st.success("Saved as an example.")


elif selected_page == "Control Panel" and current_user()[1] == "Admin":

    st.title("Control Panel")
    st.caption("Create users, change roles, reset forgotten passwords, switch accounts off or delete them.")

    me = st.session_state["auth_user"]["username"]
    users = db.list_users()
    assigned_counts = {}
    for _name in db.get_current_assignees().values():
        assigned_counts[_name] = assigned_counts.get(_name, 0) + 1

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Users", len(users))
    m2.metric("Active", sum(1 for u in users if u["active"]))
    m3.metric("Managers / Admins", sum(1 for u in users if u["role"] in ("Admin", "Manager")))
    m4.metric("Executives", sum(1 for u in users if u["role"] == "Executive"))
    m5.metric("TPA", sum(1 for u in users if u["role"] == "TPA"))

    tab_list, tab_add, tab_manage, tab_vehicles = st.tabs(
        ["All users", "Add user", "Manage a user", "Delete vehicles"]
    )

    with tab_list:
        f1, f2, f3 = st.columns([3, 2, 2])
        q = f1.text_input("Search name or username", key="cp_q").strip().lower()
        f_role = f2.selectbox("Role", ["All"] + list(auth.ROLES), key="cp_role")
        f_state = f3.selectbox("Status", ["All", "Active", "Switched off"], key="cp_state")

        shown = [
            u for u in users
            if (not q or q in u["name"].lower() or q in u["username"].lower())
            and (f_role == "All" or u["role"] == f_role)
            and (f_state == "All" or (u["active"] == (f_state == "Active")))
        ]

        st.dataframe(
            [
                {
                    "Username": u["username"],
                    "Name": u["name"],
                    "Role": u["role"],
                    "Employee ID": u.get("employee_id") or "—",
                    "Designation": u.get("designation") or "—",
                    "City": u.get("city") or "—",
                    "Status": "Active" if u["active"] else "Switched off",
                    "Password": "Must change" if u["must_change"] else "Set",
                    "Vehicles assigned": assigned_counts.get(u["name"], 0),
                    "Created": u["created_at"],
                }
                for u in shown
            ],
            hide_index=True,
            width="stretch",
        )

    with tab_add:
        with st.form("add_user", clear_on_submit=True):
            c1, c2 = st.columns(2)
            new_name = c1.text_input("Full name")
            new_username = c2.text_input("Username (optional)")
            c3, c4 = st.columns(2)
            new_role = c3.selectbox("Role", list(auth.ROLES), index=2)
            new_password = c4.text_input(
                "One-time password (optional)",
                help="Leave empty to generate one. The user must change it at the first sign-in.",
            )
            c5, c6, c7 = st.columns(3)
            new_emp = c5.text_input("Employee ID")
            new_desig = c6.text_input("Designation")
            new_city = c7.text_input("City")
            add = st.form_submit_button("Create user", type="primary")

        if add:
            if not new_name.strip():
                st.error("Enter the full name.")
            else:
                username = new_username.strip().lower() or auth.username_from(
                    new_name, taken=[u["username"] for u in users]
                )
                password = new_password or auth.generate_password()
                problem = auth.password_problem(password)

                if problem:
                    st.error(problem)
                elif db.create_user(
                    username, new_name.strip(), new_role, auth.hash_password(password),
                    city=new_city.strip(), employee_id=new_emp.strip(), designation=new_desig.strip(),
                ):
                    st.success(
                        f"User created.  Username: **{username}**   "
                        f"One-time password: **{password}**   (shown only now)"
                    )
                else:
                    st.error("That username already exists.")

    with tab_manage:
        labels = [f"{u['name']} ({u['username']}) - {u['role']}" for u in users]
        choice = st.selectbox("User", labels, key="cp_user")
        target = users[labels.index(choice)]
        is_me = target["username"] == me
        active_admins = [u for u in users if u["role"] == "Admin" and u["active"]]
        last_admin = target["role"] == "Admin" and target["active"] and len(active_admins) <= 1
        n_cases = assigned_counts.get(target["name"], 0)

        st.write(
            f"**{target['name']}** - {target['role']} - "
            f"{'Active' if target['active'] else 'Switched off'} - "
            f"{n_cases} vehicle(s) currently assigned"
        )

        st.subheader("Profile details")
        pr1, pr2, pr3, pr4 = st.columns([2, 2, 2, 1], vertical_alignment="bottom")
        emp_val = pr1.text_input("Employee ID", value=target.get("employee_id") or "", key=f"cp_emp_{target['username']}")
        des_val = pr2.text_input("Designation", value=target.get("designation") or "", key=f"cp_des_{target['username']}")
        city_val = pr3.text_input("City", value=target.get("city") or "", key=f"cp_city_{target['username']}")
        if pr4.button("Save", key="cp_profile_save", width="stretch"):
            db.update_profile(target["username"], city_val.strip(), emp_val.strip(), des_val.strip())
            st.success("Profile details saved.")

        st.subheader("Forgot password")
        st.caption("Creates a new one-time password. The user must choose their own at the next sign-in.")
        p1, p2 = st.columns([1, 2])
        custom_pw = p2.text_input("Password (optional, leave empty to generate)", key="cp_pw", label_visibility="collapsed",
                                  placeholder="Optional: type a one-time password")
        if p1.button("Reset password", key="cp_reset", width="stretch"):
            temp = custom_pw or auth.generate_password()
            problem = auth.password_problem(temp)
            if problem:
                st.error(problem)
            else:
                db.set_password(target["username"], auth.hash_password(temp), must_change=True)
                _cached_account.clear()
                st.success(f"New one-time password for {target['name']}: **{temp}** (shown only now)")

        st.subheader("Role")
        r1, r2 = st.columns([2, 1])
        new_r = r1.selectbox("Role", list(auth.ROLES), index=list(auth.ROLES).index(target["role"]),
                             key=f"cp_r_{target['username']}", label_visibility="collapsed")
        if r2.button("Change role", key="cp_role_btn", width="stretch"):
            if new_r == target["role"]:
                st.info("That is already the role.")
            elif target["role"] == "Admin" and (is_me or last_admin):
                st.error("You cannot remove the last Admin, or your own Admin role.")
            else:
                db.set_role(target["username"], new_r)
                _cached_account.clear()
                st.rerun()

        st.subheader("Account")
        a1, a2 = st.columns(2)
        with a1:
            if is_me or last_admin:
                st.button("Switch off account", disabled=True, width="stretch",
                          help="You cannot switch off your own account or the last Admin.")
            elif target["active"]:
                if st.button("Switch off account", key="cp_off", width="stretch"):
                    db.set_active(target["username"], False)
                    _cached_account.clear()
                    st.rerun()
            elif st.button("Switch on account", key="cp_on", width="stretch"):
                db.set_active(target["username"], True)
                _cached_account.clear()
                st.rerun()

        with a2:
            if is_me or last_admin:
                st.button("Delete user", disabled=True, width="stretch",
                          help="You cannot delete your own account or the last Admin.")
            else:
                sure = st.checkbox(
                    "Yes, delete this user permanently" + (f" ({n_cases} assigned vehicle(s) will stay with this name)" if n_cases else ""),
                    key=f"cp_sure_{target['username']}",
                )
                if st.button("Delete user", key="cp_del", width="stretch", disabled=not sure):
                    db.delete_user(target["username"])
                    _cached_account.clear()
                    st.rerun()
        st.caption("Tip: Switch off keeps the history and can be undone. Delete cannot be undone.")

    with tab_vehicles:
        st.caption(
            "Search a registration number, then delete that vehicle from the QC list. "
            "Its photos, form entries, history and assignments are removed and it cannot be undone."
        )
        reg_q = "".join(ch for ch in st.text_input("Registration number", key="del_reg").upper() if ch.isalnum())
        found = [
            v for v in vehicles
            if reg_q and reg_q in "".join(ch for ch in str(v.get("reg_no", "")).upper() if ch.isalnum())
        ]

        if reg_q and not found:
            st.info("No vehicle found with that registration number.")

        for v in found[:20]:
            ckey = get_case_key(v)
            c1, c2, c3 = st.columns([5, 3, 2], vertical_alignment="center")
            c1.markdown(
                f"**{v.get('reg_no')}** - {v.get('business_type') or '—'} - "
                f"{v.get('dealer') or '—'} - Ref {v.get('loan_number')}  \n"
                f"Status: {v.get('qc_status') or 'Pending'} - Assigned: {v.get('last_assignee') or 'No one'}"
            )
            sure = c2.checkbox("Yes, delete", key=f"del_sure_{ckey}")
            if c3.button("Delete vehicle", key=f"del_btn_{ckey}", disabled=not sure, width="stretch"):
                try:
                    if report is not None:
                        import shutil
                        shutil.rmtree(
                            report.STATIC_DIR / report._media_token(ckey, db.get_updated_at(ckey)),
                            ignore_errors=True,
                        )
                except Exception:
                    pass
                db.delete_case(ckey, str(v.get("reg_no", "")), current_user()[0])
                st.session_state["del_notice"] = f"Deleted {v.get('reg_no')}."
                st.session_state.pop("del_reg", None)
                st.rerun()

        if st.session_state.get("del_notice"):
            st.success(st.session_state.pop("del_notice"))


elif selected_page == "Settings":

    st.title("Settings")

    tab_account = st.container()

    with tab_account:
        st.subheader("Change password")
        render_password_form(forced=False)