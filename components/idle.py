"""Browser-side inactivity timer (the server-side check is db.session_expired)."""

import streamlit as st

# Runs inside the page itself (not the small frame that carries it), so it can send the browser
# back to the sign-in page, and it keeps working after the frame is replaced.
_SCRIPT = """
(function () {
  var ms = %d * 60000;
  var events = ['click', 'keydown', 'touchstart'];
  var KEY = 'qc_last_activity';

  function save(t) { try { localStorage.setItem(KEY, String(t)); } catch (e) {} }
  function last() {
    try { return parseInt(localStorage.getItem(KEY) || '0', 10) || window.__idleLast || Date.now(); }
    catch (e) { return window.__idleLast || Date.now(); }
  }

  if (window.__idleHandler) {
    events.forEach(function (e) { document.removeEventListener(e, window.__idleHandler, true); });
    clearInterval(window.__idleTicker);
    document.removeEventListener('visibilitychange', window.__idleCheck);
    window.removeEventListener('focus', window.__idleCheck);
  }

  // a click or key press in ANY open portal tab counts as use
  window.__idleHandler = function () { window.__idleLast = Date.now(); save(window.__idleLast); };

  // checked every 15 seconds and when the tab wakes up, so a sleeping tab or computer cannot miss it
  window.__idleCheck = function () {
    if (Date.now() - last() > ms) {
      window.location.href = window.location.origin + window.location.pathname;
    }
  };

  events.forEach(function (e) { document.addEventListener(e, window.__idleHandler, true); });
  document.addEventListener('visibilitychange', window.__idleCheck);
  window.addEventListener('focus', window.__idleCheck);
  window.__idleTicker = setInterval(window.__idleCheck, 15000);
  window.__idleHandler();
})();
"""


def idle_watch(minutes):
    """After `minutes` without a click or key press the page reloads without the sign-in token,
    which shows the sign-in page."""
    if minutes <= 0:
        return

    try:   # newer Streamlit runs the script in the page itself
        st.html(f"<script>{_SCRIPT % minutes}</script>", unsafe_allow_javascript=True)
    except TypeError:   # older Streamlit: a small frame that runs it in the page
        code = (_SCRIPT % minutes).replace("\\", "\\\\").replace("`", "\\`")
        st.components.v1.html(f"<script>window.parent.eval(`{code}`);</script>", height=0)