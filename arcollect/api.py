"""HTTP server (standard library).

Public (customers and providers):
    GET  /pay/{token}                  pay page with "Pay by card" / "Pay with USDC"
    POST /pay/{token}/{card|usdc}      start checkout, 303 to the provider
    POST /webhooks/stripe              Stripe-Signature verified
    POST /webhooks/stablepay           Stablepay-Signature verified
    POST /inbound                      raw RFC 822 email from your mail provider (Bearer inbound key)

Finance team (Bearer admin key):
    GET  /v1/invoices[?status=]        POST /v1/invoices
    GET  /v1/invoices/{id}             POST /v1/invoices/{id}/credit
    POST /v1/invoices/{id}/resolve-dispute
    GET  /v1/actions[?status=pending]  POST /v1/actions/{id}/approve | /reject
    POST /v1/dunning/run               GET  /v1/aging      GET /v1/audit/verify
"""
import hmac
import json
import logging
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from .collector import CollectorError
from .money import fmt
from .paylinks import LinkError
from .providers import ProviderError, WebhookError

log = logging.getLogger(__name__)
MAX_JSON = 1_000_000
MAX_EMAIL = 15_000_000


def _page(title: str, body: str) -> bytes:
    return ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
            "content='width=device-width,initial-scale=1'><meta name='robots' content='noindex'>"
            f"<title>{escape(title)}</title><style>body{{font-family:Arial,sans-serif;background:#f4f5f7;"
            "color:#1f2937;margin:0}main{max-width:440px;margin:48px auto;background:#fff;border-radius:10px;"
            "padding:28px}h1{font-size:20px;margin:0 0 6px}.amount{font-size:30px;font-weight:700;margin:18px 0}"
            "button{display:block;width:100%;padding:14px;margin:10px 0;border:0;border-radius:6px;font-size:16px;"
            "font-weight:600;color:#fff;cursor:pointer}.card{background:#1a56db}.usdc{background:#0e9f6e}"
            ".pick{outline:3px solid #f59e0b}.muted{color:#6b7280;font-size:13px}</style></head>"
            f"<body><main>{body}</main></body></html>").encode()


def build_handler(collector, admin_key: str, inbound_key: str):
    if len(admin_key or "") < 24 or len(inbound_key or "") < 24:
        raise ValueError("Admin and inbound keys must be at least 24 characters")

    class Handler(BaseHTTPRequestHandler):
        server_version = "arcollect"

        def log_message(self, fmt_, *args):
            log.info("%s %s", self.address_string(), fmt_ % args)

        # -------------------------------------------------- plumbing
        def _send(self, status: int, body, content_type="application/json", headers=None):
            data = body if isinstance(body, bytes) else json.dumps(body, indent=1).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                                                            "form-action 'self'")
                self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _body(self, limit: int) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > limit:
                self._send(413, {"error": "Body too large or invalid length"})
                return None
            return self.rfile.read(length)

        def _json(self) -> dict | None:
            raw = self._body(MAX_JSON)
            if raw is None:
                return None
            try:
                data = json.loads(raw or b"{}")
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": "Body must be JSON"})
                return None
            if not isinstance(data, dict):
                self._send(400, {"error": "Body must be a JSON object"})
                return None
            return data

        def _bearer(self, key: str) -> bool:
            header = self.headers.get("Authorization", "")
            given = header[7:] if header.startswith("Bearer ") else ""
            if given and hmac.compare_digest(given.encode(), key.encode()):
                return True
            self._send(401, {"error": "Unauthorized"})
            return False

        def _guard(self, fn):
            try:
                return fn()
            except LinkError as exc:
                return self._send(400, _page("Link problem", f"<h1>{escape(str(exc))}</h1><p class='muted'>"
                                                            "Reply to our email and we will send a new link.</p>"),
                                  "text/html; charset=utf-8")
            except CollectorError as exc:
                return self._send(exc.status, {"error": str(exc)})
            except ProviderError as exc:
                log.warning("provider error: %s", exc)
                return self._send(502, {"error": "Payment provider unavailable, please try again"})
            except (KeyError, TypeError, ValueError) as exc:
                return self._send(400, {"error": f"Bad request: {exc}"})

        # -------------------------------------------------- GET
        def do_GET(self):
            parts = urlsplit(self.path)
            path, query = parts.path.rstrip("/"), parse_qs(parts.query)
            if path == "/health":
                return self._send(200, {"ok": True})
            if path.startswith("/pay/") and path.count("/") == 2:
                return self._guard(lambda: self._pay_page(path[5:], (query.get("method") or [""])[0]))
            if not path.startswith("/v1/") or not self._bearer(admin_key):
                return None if path.startswith("/v1/") else self._send(404, {"error": "Not found"})
            c = collector
            if path == "/v1/invoices":
                status = (query.get("status") or [None])[0]
                return self._send(200, [c._view(i) for i in c.store.invoices(status=status)])
            if path.startswith("/v1/invoices/") and path.count("/") == 3:
                return self._guard(lambda: self._send(200, c.invoice_view(path.rsplit("/", 1)[1])))
            if path == "/v1/actions":
                status = (query.get("status") or ["pending"])[0]
                return self._send(200, c.store.actions(status=status))
            if path == "/v1/aging":
                return self._send(200, c.aging())
            if path == "/v1/audit/verify":
                return self._send(200, c.store.verify_audit())
            return self._send(404, {"error": "Not found"})

        def _pay_page(self, token: str, method: str):
            page = collector.checkout_page(token)
            inv, amount = page["invoice"], page["amount"]
            head = f"<p class='muted'>{escape(collector.company)}</p><h1>Invoice {escape(inv['number'])}</h1>"
            if inv["status"] in ("paid", "void") or amount <= 0:
                return self._send(200, _page("Paid", head + "<p>Nothing left to pay on this invoice. Thank you!</p>"),
                                  "text/html; charset=utf-8")
            buttons = ""
            for m, label in (("card", "Pay by card"), ("usdc", "Pay with USDC")):
                if m in page["methods"]:
                    pick = " pick" if m == method else ""
                    buttons += (f"<form method='post' action='/pay/{escape(token, quote=True)}/{m}'>"
                                f"<button class='{m}{pick}' type='submit'>{label}</button></form>")
            if not buttons:
                buttons = "<p>Online payment is not available for this invoice. Please reply to our email.</p>"
            body = (head + f"<div class='amount'>{escape(fmt(amount, inv['currency']))}</div>{buttons}"
                    "<p class='muted'>You will be taken to our payment provider. Card payments are handled by "
                    "Stripe; USDC payments are confirmed on-chain.</p>")
            return self._send(200, _page(f"Pay invoice {inv['number']}", body), "text/html; charset=utf-8")

        # -------------------------------------------------- POST
        def do_POST(self):
            path = urlsplit(self.path).path.rstrip("/")
            c = collector
            if path.startswith("/pay/") and path.count("/") == 3:
                _, _, token, method = path.split("/")
                self._body(MAX_JSON)  # drain the form body
                return self._guard(lambda: self._send(303, b"", "text/plain",
                                                      {"Location": c.start_checkout(token, method)}))
            if path in ("/webhooks/stripe", "/webhooks/stablepay"):
                return self._webhook(c.card if path.endswith("stripe") else c.usdc)
            if path == "/inbound":
                if not self._bearer(inbound_key):
                    return None
                raw = self._body(MAX_EMAIL)
                if raw is None:
                    return None
                return self._guard(lambda: self._send(200, c.handle_inbound(raw)))
            if not path.startswith("/v1/"):
                return self._send(404, {"error": "Not found"})
            if not self._bearer(admin_key):
                return None
            data = self._json()
            if data is None:
                return None
            segments = path.split("/")
            if path == "/v1/invoices":
                return self._guard(lambda: self._create_invoice(data))
            if path == "/v1/dunning/run":
                return self._guard(lambda: self._send(200, {"sent": c.run_dunning()}))
            if len(segments) == 5 and segments[2] == "invoices":
                iid, verb = segments[3], segments[4]
                if verb == "credit":
                    return self._guard(lambda: self._send(200, c.apply_credit(
                        iid, data["amount"], data["user"], data.get("note", ""))))
                if verb == "resolve-dispute":
                    return self._guard(lambda: self._send(200, c.resolve_dispute(iid, data["user"], data["resolution"])))
            if len(segments) == 5 and segments[2] == "actions":
                aid, verb = segments[3], segments[4]
                if verb == "approve":
                    edits = {k: data[k] for k in ("subject", "body") if k in data}
                    return self._guard(lambda: self._send(200, c.approve(aid, data["user"], edits or None)))
                if verb == "reject":
                    return self._guard(lambda: self._send(200, c.reject(aid, data["user"], data.get("note", ""))))
            return self._send(404, {"error": "Not found"})

        def _create_invoice(self, data: dict):
            c = collector
            cid = data.get("customer_id")
            if not cid:
                cust = data["customer"]
                found = c.store.rows("SELECT id FROM customers WHERE email=?", (cust["email"].strip().lower(),))
                cid = found[0]["id"] if found else c.add_customer(
                    cust["name"], cust["email"], cust.get("contact_name"), cust.get("utc_offset_minutes", 0))
            iid = c.add_invoice(cid, data["number"], data["currency"], data["amount"], data["issued_on"],
                                data["due_on"], data.get("lines") or (), data.get("documents") or ())
            return self._send(201, c.invoice_view(iid))

        def _webhook(self, provider):
            if provider is None:
                return self._send(404, {"error": "Provider not configured"})
            raw = self._body(MAX_JSON)
            if raw is None:
                return None
            try:
                event = provider.parse_webhook(raw, self.headers, collector.clock())  # headers: case-insensitive
            except WebhookError as exc:
                return self._send(400, {"error": str(exc)})
            except (ValueError, KeyError, TypeError):
                return self._send(400, {"error": "Malformed event"})
            if event is None:
                return self._send(200, {"outcome": "ignored"})
            return self._guard(lambda: self._send(200, collector.record_payment(event)))

    return Handler


def make_server(collector, host: str, port: int, admin_key: str, inbound_key: str) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), build_handler(collector, admin_key, inbound_key))
