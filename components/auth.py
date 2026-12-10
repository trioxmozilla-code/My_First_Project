"""Login accounts, password hashing and the signed link token.

* Passwords are never stored: only a salted PBKDF2 hash (standard library).
* "Open QC" opens a NEW browser tab, which is a new Streamlit session. The
  portal therefore puts a signed, expiring token (?t=...) in that link and the
  workspace checks it. The token cannot be edited or forged without the secret
  key (data/.secret, created automatically; or set QC_SECRET).

Roles:  "TPA"      - surveyor agency: sees only the vehicle upload panel.
        "Admin"    - everything a Manager can, plus the Control Panel (users).
        "Manager"  - sees and does everything.
        "Executive" - can open only vehicles assigned to them, and can take a
                      vehicle over for themselves (never assign to someone else).
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

from components import db

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SECRET_FILE = DATA_DIR / ".secret"
INITIAL_LOGINS_FILE = DATA_DIR / "initial_logins.txt"

ITERATIONS = 200_000
TOKEN_HOURS = 12
MIN_PASSWORD_LENGTH = 8

ROLES = ("Admin", "Manager", "Executive", "TPA")


def is_manager(role):
    """Admin has every Manager right plus the Control Panel."""
    return role in ("Admin", "Manager")


# =========================================================
# PASSWORDS
# =========================================================

def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2${ITERATIONS}${salt}${digest}"


def verify_password(password, stored):
    try:
        _, iterations, salt, digest = stored.split("$")
        check = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations)).hex()
        return hmac.compare_digest(check, digest)
    except (ValueError, AttributeError):
        return False


def generate_password(length=10):
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def password_problem(password):
    """A message when the password is too weak, otherwise ""."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters."
    if password.isalpha() or password.isdigit():
        return "Mix letters and numbers."
    return ""


# =========================================================
# ACCOUNTS
# =========================================================

def username_from(name, taken=()):
    base = re.sub(r"[^a-z0-9]+", ".", str(name).lower()).strip(".") or "user"
    username, n = base, 2
    while username in taken or db.get_user(username):
        username = f"{base}{n}"
        n += 1
    return username


def seed_users(managers, executives):
    """First run only: create an account for every name in sample_data.

    Random one-time passwords are written to data/initial_logins.txt. Everyone
    must choose their own password at the first sign-in.
    """
    if db.user_count() > 0:
        return

    lines = ["username | name | role | one-time password", "-" * 60]

    for role, names in (("Manager", managers), ("Executive", executives)):
        for name in names:
            username = username_from(name)
            password = generate_password()
            db.create_user(username, name, role, hash_password(password), must_change=True)
            lines.append(f"{username} | {name} | {role} | {password}")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    INITIAL_LOGINS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ensure_admin():
    """Make sure at least one active Admin exists (needed for existing setups).

    Creates user "admin" with a one-time password, appended to
    data/initial_logins.txt.
    """
    if any(u["role"] == "Admin" and u["active"] for u in db.list_users()):
        return

    username = username_from("admin", taken=[u["username"] for u in db.list_users()])
    password = generate_password()
    db.create_user(username, "Administrator", "Admin", hash_password(password), must_change=True)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with INITIAL_LOGINS_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{username} | Administrator | Admin | {password}\n")


def authenticate(username, password):
    """The user dict when the sign-in is valid and the account is active."""
    user = db.get_user(str(username).strip())

    if not user or not user["active"]:
        verify_password(password, "pbkdf2$1$x$y")  # keep the timing similar
        return None

    return user if verify_password(password, user["password_hash"]) else None


def change_password(username, new_password):
    db.set_password(username, hash_password(new_password), must_change=False)


# =========================================================
# SIGNED TOKEN (for links that open in a new tab)
# =========================================================

def _secret():
    env = os.environ.get("QC_SECRET", "")
    if env:
        return env.encode()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if not SECRET_FILE.is_file():
        SECRET_FILE.write_text(secrets.token_hex(32), encoding="utf-8")

    return SECRET_FILE.read_text(encoding="utf-8").strip().encode()


def _b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(username):
    payload = _b64(json.dumps({"u": username, "e": int(time.time()) + TOKEN_HOURS * 3600}).encode())
    signature = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def read_token(token):
    """The user dict for a valid, unexpired token of an active user, else None."""
    try:
        payload, signature = str(token).split(".")
        expected = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(signature, expected):
            return None

        data = json.loads(_unb64(payload))

        if data["e"] < time.time():
            return None

        user = db.get_user(data["u"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None

    if not user or not user["active"] or user["must_change"]:
        return None

    return user