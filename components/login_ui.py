"""Look of the sign-in page and the first-time "Choose your password" page:
a blue brand panel on the left (pure HTML/CSS, styled in style.css) and the form on the right."""

import html
import re
from datetime import datetime

import streamlit as st

_LOGO = (
    '<svg viewBox="0 0 64 64" width="28" height="28" fill="none" stroke="#fff" stroke-width="3.4" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M9 38l4-11c1-3 3-5 7-5h24c4 0 6 2 8 5l4 11"/>'
    '<path d="M6 38h52v9a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2z"/><circle cx="19" cy="49" r="5" fill="#17308a"/>'
    '<circle cx="45" cy="49" r="5" fill="#17308a"/></svg>'
)

_CAR = (
    '<svg viewBox="0 0 520 220" fill="none"><defs>'
    '<linearGradient id="bd" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fdfdff"/>'
    '<stop offset="1" stop-color="#c3cde6"/></linearGradient>'
    '<linearGradient id="gl" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#6d8fe0"/>'
    '<stop offset="1" stop-color="#1b2f7a"/></linearGradient>'
    '<linearGradient id="bm" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#ffe9a8" stop-opacity=".55"/>'
    '<stop offset="1" stop-color="#ffe9a8" stop-opacity="0"/></linearGradient></defs>'
    '<ellipse cx="260" cy="196" rx="235" ry="12" fill="#050c32" opacity=".45"/>'
    '<path d="M18 150C18 128 40 120 70 116L128 108C150 74 190 56 240 56H330C375 56 405 80 425 106L470 114'
    'C497 118 504 131 504 150V168H18Z" fill="url(#bd)"/>'
    '<path d="M146 104C162 80 192 66 234 66H284V104Z" fill="url(#gl)"/>'
    '<path d="M296 66H334C362 68 385 86 400 104H296Z" fill="url(#gl)"/>'
    '<path d="M18 150H504" stroke="#9fb0d8" stroke-width="2"/>'
    '<rect x="470" y="124" width="30" height="10" rx="5" fill="#ffe9a8"/>'
    '<rect x="20" y="126" width="16" height="9" rx="4" fill="#f04438"/>'
    '<path class="auth-beam" d="M498 124L560 108V152L498 134Z" fill="url(#bm)"/>'
    '<circle cx="120" cy="170" r="32" fill="#0a1233"/><circle cx="120" cy="170" r="21" fill="#e7ecf8"/>'
    '<circle cx="120" cy="170" r="8" fill="#9aa8cf"/>'
    '<circle cx="404" cy="170" r="32" fill="#0a1233"/><circle cx="404" cy="170" r="21" fill="#e7ecf8"/>'
    '<circle cx="404" cy="170" r="8" fill="#9aa8cf"/>'
    '<g stroke="#8fb0ff" stroke-width="2.5" stroke-linecap="round"><path d="M6 60V30Q6 18 18 18H48"/>'
    '<path d="M514 60V30Q514 18 502 18H472"/></g></svg>'
)

_LEFT = (
    '<div class="auth-left">'
    f'<div class="auth-brand"><div class="auth-mark">{_LOGO}</div>'
    '<div><div class="auth-name">INSPECTION QC</div><div class="auth-sub">VEHICLE QUALITY CONTROL</div></div></div>'
    '<div class="auth-headline">Every vehicle, <em>inspected right.</em></div>'
    '<div class="auth-text">Photos, documents, AI checks and the final QC decision, together in one workspace.</div>'
    '<div class="auth-pills"><span>AI photo checks</span><span>Damage register</span><span>PDF reports</span></div>'
    '<div class="auth-hero">'
    '<div class="auth-chip" style="left:5%;top:106px"><i></i>Rear bumper · OK</div>'
    '<div class="auth-chip warn" style="left:34%;top:44px"><i></i>Right door · scratch, minor</div>'
    '<div class="auth-chip" style="right:3%;top:92px"><i></i>Headlight · OK</div>'
    f'{_CAR}</div></div>'
)


OWNER = "Fazl"
COPYRIGHT = f"© 2026 {OWNER}. All rights reserved."   # shown on the sign-in page and in the sidebar


def shell(heading, text, tone=""):
    """Draws the page and returns the container for the form (the right-hand side).
    tone: morning / afternoon / evening colours the heading."""
    st.markdown(
        "<style>[data-testid='stSidebar'],[data-testid='stSidebarCollapsedControl']{display:none}</style>"
        + _LEFT,
        unsafe_allow_html=True,
    )

    with st.container(key="auth_page"):
        _, right = st.columns([1.12, 1])

    box = right.container(key="auth_box")
    box.markdown(
        f'<div class="auth-heading auth-{tone or "plain"}">{heading}</div><div class="auth-caption">{text}</div>',
        unsafe_allow_html=True,
    )
    return box


def greeting():
    """('Good morning', 'morning') by the clock of the machine that runs the portal."""
    hour = datetime.now().hour

    if hour < 12:
        return "Good morning", "morning"

    if hour < 17:
        return "Good afternoon", "afternoon"

    return "Good evening", "evening"


def notice(level, title, text=""):
    """The same alert card the workspace uses (styled in style.css)."""
    body = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text))
    icon = {"error": "!", "warning": "!", "success": "✓", "info": "i"}[level]
    return (
        f'<div class="notice notice-{level}"><span class="notice-icon">{icon}</span><div>'
        f'<div class="notice-title">{html.escape(title)}</div>'
        + (f'<div class="notice-text"><p>{body}</p></div>' if body else "")
        + "</div></div>"
    )


# Shows "Caps Lock is on" under the password box while Caps Lock is on and the cursor is in it.
_CAPS_SCRIPT = """
(function () {
  if (window.__capsHandler) {
    ['keydown', 'keyup'].forEach(function (e) { document.removeEventListener(e, window.__capsHandler, true); });
    document.removeEventListener('focusout', window.__capsOff, true);
  }
  window.__capsHandler = function (e) {
    var t = e.target, box = document.querySelector('.auth-caps');
    if (!box || !t || t.tagName !== 'INPUT') { return; }
    var isPassword = /password/i.test(t.getAttribute('aria-label') || '');
    var on = e.getModifierState && e.getModifierState('CapsLock');
    box.style.display = (isPassword && on) ? 'flex' : 'none';
  };
  window.__capsOff = function () {
    var box = document.querySelector('.auth-caps');
    if (box) { box.style.display = 'none'; }
  };
  ['keydown', 'keyup'].forEach(function (e) { document.addEventListener(e, window.__capsHandler, true); });
  document.addEventListener('focusout', window.__capsOff, true);
})();
"""


def caps_lock_hint():
    """Put this under the password box inside the form."""
    st.markdown('<div class="auth-caps">⚠ Caps Lock is on</div>', unsafe_allow_html=True)

    try:
        st.html(f"<script>{_CAPS_SCRIPT}</script>", unsafe_allow_javascript=True)
    except TypeError:
        code = _CAPS_SCRIPT.replace("\\", "\\\\").replace("`", "\\`")
        st.components.v1.html(f"<script>window.parent.eval(`{code}`);</script>", height=0)