"""Safaricom Daraja M-Pesa Express (STK push): send a payment prompt and check its result."""
import base64
import json
import re
import urllib.error
import urllib.request

import db

HOSTS = {"Sandbox (testing)": "https://sandbox.safaricom.co.ke", "Live": "https://api.safaricom.co.ke"}


class Rejected(ValueError):
    """Safaricom answered and refused: no prompt was sent."""


class Unknown(ValueError):
    """No clear answer: the prompt may or may not have been sent."""


def config():
    return db.get_settings("mpesa_")


def ready():
    c = config()
    return all(c.get(k) for k in ("shortcode", "key", "secret", "passkey", "callback")) \
        and (c.get("type") != "Till (Buy Goods)" or bool(c.get("till")))


def normalise_phone(phone):
    p = re.sub(r"[\s\-+()]", "", phone)
    if p.startswith("0"):
        p = "254" + p[1:]
    if not re.fullmatch(r"254[17]\d{8}", p):
        raise ValueError("Enter a Safaricom number like 0712 345 678.")
    return p


def _call(url, headers, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={**headers, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _session():
    c = config()
    host = HOSTS[c.get("env", "Sandbox (testing)")]
    basic = base64.b64encode(f"{c['key']}:{c['secret']}".encode()).decode()
    try:
        token = _call(host + "/oauth/v1/generate?grant_type=client_credentials",
                      {"Authorization": "Basic " + basic})["access_token"]
    except (OSError, ValueError, KeyError) as e:
        raise Rejected(f"Could not sign in to M-Pesa. Check the keys and internet connection. ({e})")
    ts = db.now().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode((c["shortcode"] + c["passkey"] + ts).encode()).decode()
    auth = {"BusinessShortCode": c["shortcode"], "Password": password, "Timestamp": ts}
    return c, host, {"Authorization": "Bearer " + token}, auth


def _send(phone, amount, order_id):
    c, host, headers, auth = _session()
    till = c.get("type") == "Till (Buy Goods)"
    body = {**auth, "TransactionType": "CustomerBuyGoodsOnline" if till else "CustomerPayBillOnline",
            "Amount": amount, "PartyA": phone, "PartyB": c["till"] if till else c["shortcode"],
            "PhoneNumber": phone, "CallBackURL": c["callback"],
            "AccountReference": f"ORDER{order_id}"[:12], "TransactionDesc": "Food bill"}
    try:
        r = _call(host + "/mpesa/stkpush/v1/processrequest", headers, body)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="ignore")[:200]
        if e.code < 500:
            raise Rejected("M-Pesa refused the request: " + detail)
        raise Unknown("M-Pesa returned an error: " + detail)
    except (OSError, ValueError) as e:
        raise Unknown(f"No reply from M-Pesa ({e}).")
    if str(r.get("ResponseCode")) != "0" or not r.get("CheckoutRequestID"):
        raise Rejected(r.get("errorMessage") or r.get("ResponseDescription") or "M-Pesa refused the request.")
    return r["CheckoutRequestID"]


def prompt(order_id, phone):
    phone = normalise_phone(phone)
    if not ready():
        raise ValueError("M-Pesa is not set up yet. A manager can add the keys under Settings.")
    payment_id, amount = db.start_prompt(order_id, phone)   # reserves the order first
    try:
        checkout = _send(phone, amount, order_id)
    except Unknown as e:
        db.prompt_note(payment_id, str(e))
        raise ValueError(f"{e} Ask the customer whether a prompt arrived before trying again.")
    except ValueError as e:
        db.fail_prompt(payment_id, str(e))
        raise
    db.prompt_sent(payment_id, checkout)


def check(payment):
    """Ask Safaricom about one pending prompt. Returns 'success', 'failed' or 'pending'."""
    if not payment["checkout_id"]:
        return "pending"
    db.prompt_checked(payment["id"])
    try:
        c, host, headers, auth = _session()
        r = _call(host + "/mpesa/stkpushquery/v1/query", headers,
                  {**auth, "CheckoutRequestID": payment["checkout_id"]})
    except (OSError, ValueError):
        return "pending"            # includes "still being processed"; never guess a result
    code = str(r.get("ResultCode", ""))
    if code == "0":
        db.confirm_prompt(payment["id"])
        return "success"
    if code in ("", "4999"):
        return "pending"
    db.fail_prompt(payment["id"], r.get("ResultDesc") or f"Failed (code {code})")
    return "failed"
