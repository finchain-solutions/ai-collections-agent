import datetime as dt
import hashlib
import hmac
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from arcollect.collector import Collector  # noqa: E402
from arcollect.mailer import MemoryMailer  # noqa: E402
from arcollect.policy import Policy  # noqa: E402
from arcollect.providers import StablepayUSDC, StripeCheckout  # noqa: E402
from arcollect.store import Store  # noqa: E402

MONDAY = dt.datetime(2026, 11, 2, 10, 0, tzinfo=dt.timezone.utc)
SECRET = b"k" * 32
STRIPE_WHSEC = "whsec_test_secret_value"
SP_SECRET = "stablepay-test-secret"


class Clock:
    def __init__(self, start=MONDAY):
        self.now = start.timestamp()

    def __call__(self):
        return self.now

    def at(self, days: float, hour: int = 10):
        self.now = (MONDAY + dt.timedelta(days=days, hours=hour - 10)).timestamp()


class FakeHttp:
    def __init__(self, status=200, data=None):
        self.calls, self.status, self.data = [], status, data

    def __call__(self, method, url, data, headers):
        self.calls.append({"method": method, "url": url, "data": data, "headers": headers})
        return self.status, self.data


def signed(secret: str, payload: dict, now: float):
    body = json.dumps(payload).encode()
    t = str(int(now))
    return body, f"t={t},v1=" + hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()


def make(policy=None, ai=None, **policy_kw):
    clock = Clock()
    mailer = MemoryMailer()
    stripe_http = FakeHttp(200, {"id": "cs_1", "url": "https://checkout.stripe.com/c/pay/cs_1"})
    sp_http = FakeHttp(201, {"id": "sp_1", "checkout_path": "/pay/sp_1"})
    card = StripeCheckout("sk_test_x", STRIPE_WHSEC, "https://x/ok", "https://x/cancel", http=stripe_http)
    usdc = StablepayUSDC("https://sp.example", "sp_key", SP_SECRET, 8453, http=sp_http)
    policy = policy or Policy(**policy_kw)
    c = Collector(Store(), mailer, SECRET, "Test Co", "ar@test.example", "https://pay.test.example",
                  policy, ai, card, usdc, clock)
    c.test = {"clock": clock, "mailer": mailer, "stripe_http": stripe_http, "sp_http": sp_http}
    return c


def invoice(c, number="INV-1", amount="1000.00", currency="USD", due_days=3, email="ap@cust.example",
            contact="Ann", **kw):
    found = c.store.rows("SELECT id FROM customers WHERE email=?", (email,))
    cid = found[0]["id"] if found else c.add_customer("Cust Ltd", email, contact)
    due = (MONDAY + dt.timedelta(days=due_days)).date().isoformat()
    issued = (MONDAY - dt.timedelta(days=30)).date().isoformat()
    return c.add_invoice(cid, number, currency, amount, issued, due, **kw)


def reply_to(msg, sender, text, subject=None, extra="", in_reply_to=True, to=None):
    headers = [f"From: {sender}", f"To: {to or msg['Reply-To']}", f"Subject: {subject or 'Re: ' + msg['Subject']}",
               f"Message-ID: <{os.urandom(5).hex()}@cust.example>"]
    if in_reply_to:
        headers.append(f"In-Reply-To: {msg['Message-ID']}")
    return ("\r\n".join(headers) + "\r\n" + extra + "Content-Type: text/plain; charset=utf-8\r\n\r\n"
            + text + "\r\n").encode()


def last_to(c, address):
    return [m for m in c.test["mailer"].sent if m["To"] == address][-1]


def link(msg, label="Pay by card"):
    from urllib.parse import urlsplit
    for line in msg.get_body(("plain",)).get_content().splitlines():
        if line.startswith(label + ": "):
            return urlsplit(line.split(": ", 1)[1]).path.split("/")[2]
    return None
