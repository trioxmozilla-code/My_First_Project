"""Vahan / RTO lookup for the QC workspace.

    from components import vahan
    result = vahan.fetch("KL07CX0659")      # may raise VahanError

There is no free public Vahan API (parivahan.gov.in has no open API and blocks
scraping), so a licensed data provider is used. Choose it with environment
variables before starting Streamlit:

    export VAHAN_PROVIDER=attestr        # or: mock (test data only) / none
    export VAHAN_API_KEY=<your token>    # Attestr: the Basic auth token

Add another provider by writing one function that returns the neutral keys
listed in NEUTRAL_KEYS and registering it in PROVIDERS - nothing else changes.

DPDP note: owner name, address and mobile are personal data. Print / keep only
what you have consent for (the report prints the owner name and address only
if you leave them in the Vahan box).
"""

import base64
import json
import os
import urllib.error
import urllib.request
from datetime import datetime

TIMEOUT_SECONDS = 25


class VahanError(Exception):
    """Raised with a message that can be shown to the user."""


# Neutral keys every provider function may return (all optional):
#   owner, permanent_address, rto, blacklist, fitness_upto, insurer,
#   policy_no, insurance_upto, pucc_no, pucc_upto, financer, financed(bool),
#   category, vehicle_class, fuel, norms, cc, body, color, maker_model,
#   mfg_date, reg_date, chassis, engine, owner_count(int), tax_upto,
#   permit_type, permit_upto
NEUTRAL_KEYS = [
    "owner", "permanent_address", "rto", "blacklist", "fitness_upto", "insurer",
    "policy_no", "insurance_upto", "pucc_no", "pucc_upto", "financer", "financed",
    "category", "vehicle_class", "fuel", "norms", "cc", "body", "color",
    "maker_model", "mfg_date", "reg_date", "chassis", "engine", "owner_count",
    "tax_upto", "permit_type", "permit_upto",
]

# neutral key -> label of the "Vahan Details" field used by the report
VAHAN_LABELS = {
    "owner": "Owner Name",
    "permanent_address": "Owner Permanent Address",
    "rto": "Registered RTO",
    "blacklist": "RC Blacklist Status",
    "fitness_upto": "Fitness Upto",
    "insurer": "Insurer",
    "policy_no": "Policy Number",
    "insurance_upto": "Insurance Valid Upto",
    "pucc_no": "PUCC Number",
    "pucc_upto": "PUCC Valid Upto",
    "financer": "Name of Financier",
    "category": "Vehicle Category",
    "vehicle_class": "Vehicle Class",
    "norms": "Fuel Norms",
    "cc": "Engine Capacity",
    "body": "Body Type",
    "color": "Car Colour",
    "tax_upto": "RC Tax Upto",
    "permit_type": "Permit Type",
    "permit_upto": "Permit Valid Upto",
}


# =========================================================
# HELPERS
# =========================================================

def clean_text(value):
    text = str(value if value is not None else "").strip()
    return "" if text.lower() in ("none", "null", "nan", "na", "n/a", "-") else text


def clean_date(value):
    """Any date text -> DD-MM-YYYY, or "" for empty / placeholder dates."""
    text = clean_text(value)
    if not text or text.startswith("1800-01-01") or text.startswith("0001-01-01"):
        return ""
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%b-%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:len(datetime.now().strftime(fmt))], fmt).strftime("%d-%m-%Y")
        except ValueError:
            continue
    return text


def owner_count(value):
    try:
        return int(str(value).strip())
    except ValueError:
        return None


# =========================================================
# PROVIDERS
# =========================================================

def attestr(reg_no):
    """Attestr  POST /api/v2/public/checkx/rc  (https://docs.attestr.com)."""
    token = os.environ.get("VAHAN_API_KEY", "").strip()
    if not token:
        raise VahanError("VAHAN_API_KEY is not set.")

    request = urllib.request.Request(
        "https://api.attestr.com/api/v2/public/checkx/rc",
        data=json.dumps({"reg": reg_no}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        raise VahanError(f"The Vahan service answered with an error ({error.code}).") from error
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise VahanError(f"The Vahan service could not be reached: {error}") from error

    if not data.get("valid", True):
        raise VahanError(data.get("message") or "No record found for this registration number.")

    return {
        "owner": data.get("owner"),
        "permanent_address": data.get("permanentAddress"),
        "rto": data.get("rto"),
        "blacklist": data.get("blacklistStatus"),
        "fitness_upto": data.get("fitnessUpto"),
        "insurer": data.get("insuranceProvider"),
        "policy_no": data.get("insurancePolicyNumber"),
        "insurance_upto": data.get("insuranceUpto"),
        "pucc_no": data.get("pollutionCertificateNumber"),
        "pucc_upto": data.get("pollutionCertificateUpto"),
        "financer": data.get("lender"),
        "financed": data.get("financed"),
        "category": data.get("category"),
        "fuel": data.get("fuelType"),
        "maker_model": data.get("makerModel"),
        "mfg_date": data.get("manufactured"),
        "reg_date": data.get("registered"),
        "chassis": data.get("chassisNumber"),
        "engine": data.get("engineNumber"),
        "owner_count": data.get("ownerNumber"),
        "tax_upto": data.get("taxUpto"),
        "permit_upto": data.get("permitUpto"),
    }


def mock(reg_no):
    """TEST DATA ONLY (VAHAN_PROVIDER=mock). Never use for real reports."""
    return {
        "owner": "TEST OWNER PRIVATE LIMITED",
        "permanent_address": "1 Test Street, Test City - 000000",
        "rto": "TEST RTO, Delhi",
        "blacklist": "Not blacklisted",
        "fitness_upto": "2036-10-22",
        "insurer": "Test General Insurance Co. Ltd.",
        "policy_no": "TEST-POLICY-0001",
        "insurance_upto": "2026-10-21",
        "pucc_no": "TEST-PUCC-0001",
        "pucc_upto": "2026-09-19",
        "financer": "TEST FINANCE PVT LTD",
        "financed": True,
        "category": "LMV",
        "vehicle_class": "Motor Car (LMV)",
        "fuel": "PETROL",
        "norms": "BHARAT STAGE VI",
        "cc": "1997 cc",
        "body": "Monocoque",
        "color": "Silver",
        "maker_model": "MAHINDRA SCORPIO N",
        "mfg_date": "2021-06-01",
        "reg_date": "2021-10-23",
        "chassis": "TESTCHASSIS" + reg_no[-4:],
        "engine": "TESTENGINE" + reg_no[-4:],
        "owner_count": 1,
        "tax_upto": "2036-09-30",
        "permit_upto": "",
    }


PROVIDERS = {"attestr": attestr, "mock": mock}


# =========================================================
# PUBLIC API
# =========================================================

def provider_name():
    return os.environ.get("VAHAN_PROVIDER", "none").strip().lower() or "none"


def is_configured():
    return provider_name() in PROVIDERS


def fetch(reg_no):
    """Look the vehicle up and return neutral, cleaned values.

    -> {"source": "attestr", "data": {neutral key: text}, "financed": bool|None,
        "owner_count": int|None}
    """
    name = provider_name()

    if name not in PROVIDERS:
        raise VahanError(
            "Vahan lookup is not set up yet. Set VAHAN_PROVIDER (attestr or mock) "
            "and VAHAN_API_KEY, then restart Streamlit."
        )

    reg_no = "".join(ch for ch in str(reg_no).upper() if ch.isalnum())
    if len(reg_no) < 6:
        raise VahanError("Registration number looks incomplete.")

    raw = PROVIDERS[name](reg_no)

    data = {}
    for key in NEUTRAL_KEYS:
        value = raw.get(key)
        if key in ("financed", "owner_count"):
            continue
        data[key] = (
            clean_date(value)
            if key.endswith("_upto") or key in ("mfg_date", "reg_date")
            else clean_text(value)
        )

    return {
        "source": name,
        "data": data,
        "financed": raw.get("financed") if isinstance(raw.get("financed"), bool) else None,
        "owner_count": owner_count(raw.get("owner_count")),
    }