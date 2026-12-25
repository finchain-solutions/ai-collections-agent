"""Payment providers behind the "Pay by card" and "Pay with USDC" buttons.

* StripeCheckout - card payments through a Stripe Checkout Session; payment is
  confirmed only by a signed `checkout.session.completed` webhook.
* StablepayUSDC  - USDC/USDT through FinChain's open-source stablecoin gateway
  (github.com/finchain-solutions/stablecoin-payment-gateway); confirmed by its
  signed `invoice.paid` webhook after on-chain confirmations.

Both use only the standard library. A redirect back to a "success" page is
never treated as payment: only verified webhooks move money in the ledger.
"""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from .money import exponent, plain, to_minor


class ProviderError(RuntimeError):
    pass


class WebhookError(ValueError):
    pass


@dataclass(frozen=True)
class PaymentEvent:
    provider: str
    provider_ref: str     # unique per payment at the provider: makes webhooks idempotent
    invoice_id: str
    amount: int           # minor units of `currency`
    currency: str
    note: str = ""
    partial: bool = False  # money arrived but the checkout was not completed: a person matches it


def http_json(method: str, url: str, data: bytes | None, headers: dict, timeout: float = 20.0):
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"Provider unreachable: {exc}") from None


def _signed_header_ok(secret: str, body: bytes, header: str, tolerance: float, now: float,
                      sig_key: str = "v1") -> bool:
    """Shared check for `t=<unix>,v1=<hex hmac of "t.body">` style headers (Stripe and Stablepay)."""
    timestamp, candidates = None, []
    for item in (header or "").split(","):
        key, _, value = item.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == sig_key:
            candidates.append(value)
    if not timestamp or not (timestamp.isascii() and timestamp.isdigit()) or not candidates:
        return False
    if abs(now - int(timestamp)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected.encode(), c.encode()) for c in candidates)


class StripeCheckout:
    name = "stripe"
    API = "https://api.stripe.com/v1/checkout/sessions"

    def __init__(self, secret_key: str, webhook_secret: str, success_url: str, cancel_url: str,
                 http=http_json, tolerance: float = 300):
        if not secret_key or not webhook_secret:
            raise ValueError("Stripe needs a secret key and a webhook signing secret")
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret
        self.success_url = success_url
        self.cancel_url = cancel_url
        self.http = http
        self.tolerance = tolerance

    def supports(self, currency: str) -> bool:
        return exponent(currency) <= 3 and currency.upper() not in ("USDC", "USDT")

    def create_checkout(self, invoice: dict, amount: int, idempotency_key: str) -> str:
        form = {
            "mode": "payment",
            "success_url": self.success_url,
            "cancel_url": self.cancel_url,
            "client_reference_id": invoice["id"],
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": invoice["currency"].lower(),
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][price_data][product_data][name]": f"Invoice {invoice['number']}",
            "metadata[invoice_id]": invoice["id"],
            "payment_intent_data[metadata][invoice_id]": invoice["id"],
        }
        status, data = self.http("POST", self.API, urllib.parse.urlencode(form).encode(), {
            "Authorization": f"Bearer {self.secret_key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Idempotency-Key": idempotency_key,
        })
        if status != 200 or not data.get("url"):
            message = (data.get("error") or {}).get("message", "") if isinstance(data, dict) else ""
            raise ProviderError(f"Stripe returned {status}: {message}".strip())
        return data["url"]

    def parse_webhook(self, body: bytes, headers: dict, now: float | None = None):
        now = time.time() if now is None else now
        if not _signed_header_ok(self.webhook_secret, body, headers.get("Stripe-Signature", ""),
                                 self.tolerance, now):
            raise WebhookError("Bad Stripe signature")
        event = json.loads(body)
        if event.get("type") not in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            return None
        session = event["data"]["object"]
        if session.get("payment_status") != "paid":
            return None   # e.g. bank debits: wait for async_payment_succeeded
        invoice_id = (session.get("metadata") or {}).get("invoice_id") or session.get("client_reference_id")
        if not invoice_id:
            return None
        return PaymentEvent("stripe", session["id"], invoice_id, int(session["amount_total"]),
                            session["currency"].upper())


class StablepayUSDC:
    name = "stablepay"

    def __init__(self, base_url: str, api_key: str, webhook_secret: str, chain_id: int,
                 token: str = "USDC", currencies=("USD",), http=http_json, tolerance: float = 300):
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("Stablepay base_url must be http(s)")
        if not api_key or not webhook_secret:
            raise ValueError("Stablepay needs an API key and a webhook secret")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.chain_id = int(chain_id)
        self.token = token.upper()
        self.currencies = {c.upper() for c in currencies}
        self.http = http
        self.tolerance = tolerance

    def supports(self, currency: str) -> bool:
        """USDC/USDT are dollars: only USD-denominated invoices can be paid 1:1."""
        return currency.upper() in self.currencies

    def create_checkout(self, invoice: dict, amount: int, idempotency_key: str) -> str:
        body = json.dumps({
            "amount": plain(amount, invoice["currency"]),
            "token": self.token,
            "chain_id": self.chain_id,
            "order_id": f"{invoice['id']}:{idempotency_key}",
            "metadata": {"ar_invoice_id": invoice["id"], "ar_invoice_number": invoice["number"]},
        }).encode()
        status, data = self.http("POST", f"{self.base_url}/v1/invoices", body, {
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"})
        if status != 201 or not data.get("checkout_path"):
            raise ProviderError(f"Stablepay returned {status}: {data.get('error', '')}".strip())
        return self.base_url + data["checkout_path"]

    def parse_webhook(self, body: bytes, headers: dict, now: float | None = None):
        now = time.time() if now is None else now
        if not _signed_header_ok(self.webhook_secret, body, headers.get("Stablepay-Signature", ""),
                                 self.tolerance, now):
            raise WebhookError("Bad Stablepay signature")
        event = json.loads(body)
        if event.get("type") not in ("invoice.paid", "invoice.overpaid", "invoice.underpaid"):
            return None
        data = event["data"]
        invoice_id = (data.get("metadata") or {}).get("ar_invoice_id")
        if not invoice_id:
            return None
        currency = next(iter(sorted(self.currencies)))
        # Credit what was asked for; an overpayment's excess is flagged for a refund, not credited.
        partial = event["type"] == "invoice.underpaid"
        received = Decimal(str(data["received_confirmed" if partial else "amount_requested"]))
        amount = to_minor(str(received.quantize(Decimal(1).scaleb(-exponent(currency)), rounding=ROUND_DOWN)), currency)
        if amount <= 0:
            return None
        note = f"overpaid by {data.get('excess')} {data.get('token')}" if event["type"] == "invoice.overpaid" else ""
        return PaymentEvent("stablepay", data["id"], invoice_id, amount, currency, note, partial)
