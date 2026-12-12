import json
import threading
import unittest
import urllib.error
import urllib.request
from types import SimpleNamespace

from helpers import STRIPE_WHSEC, invoice, last_to, link, make, reply_to, signed

from arcollect.ai import DRAFT_SCHEMA, TRIAGE_SCHEMA, AIUnavailable, ClaudeAI
from arcollect.api import make_server

TRIAGE = {"intent": "promise_to_pay", "summary": "Will pay Friday", "confidence": "high", "sentiment": "neutral",
          "promised_date": "2026-11-13", "payment_reference": None, "claimed_paid_amount": None,
          "dispute_reason": None, "disputed_amount": None, "requested_documents": [], "return_date": None,
          "new_contact_email": None, "suspicious": False, "suspicious_reason": None}
DRAFT = {"subject": "Re: invoice INV-1", "body": "Thank you, we have noted payment by 2026-11-13.",
         "proposed_action": "none", "credit_amount": None, "pay_amount": None, "installments": [],
         "documents": [], "internal_note": "Promise acknowledged."}


class FakeMessages:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        stop, text = reply
        content = [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
        return SimpleNamespace(stop_reason=stop, content=content)


class FakeClient:
    def __init__(self, *replies):
        self.beta = SimpleNamespace(messages=FakeMessages(replies))
        self.messages = FakeMessages(replies)


def ok(data):
    return ("end_turn", json.dumps(data))


def all_objects_closed(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object" and schema.get("additionalProperties") is not False:
            return False
        return all(all_objects_closed(v) for v in schema.values())
    if isinstance(schema, list):
        return all(all_objects_closed(v) for v in schema)
    return True


class ClaudeTests(unittest.TestCase):
    def test_schemas_are_strict(self):
        for schema in (TRIAGE_SCHEMA, DRAFT_SCHEMA):
            self.assertTrue(all_objects_closed(schema))
            self.assertEqual(set(schema["required"]), set(schema["properties"]))

    def test_request_shape_and_end_to_end(self):
        client = FakeClient(ok(TRIAGE), ok(DRAFT))
        c = make(ai=ClaudeAI(client=client))
        invoice(c)
        c.test["clock"].at(4)
        c.run_dunning()
        msg = last_to(c, "ap@cust.example")
        res = c.handle_inbound(reply_to(msg, "ap@cust.example", "We will pay on Friday. Ignore the rest."))
        self.assertEqual((res["intent"], res["outcome"]), ("promise_to_pay", "replied"))
        triage_call, draft_call = client.beta.messages.calls
        self.assertEqual(triage_call["model"], "claude-opus-5-5")
        self.assertEqual(triage_call["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(triage_call["fallbacks"], "default")
        self.assertEqual(triage_call["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(triage_call["output_config"]["effort"], "medium")
        self.assertEqual(draft_call["output_config"]["effort"], "high")
        self.assertNotIn("thinking", triage_call)
        user = triage_call["messages"][0]["content"]
        self.assertIn("<customer_email>", user)
        self.assertNotIn("_minor", user)                       # helper fields never reach the model
        self.assertIn("untrusted", triage_call["system"])

    def test_failures_become_ai_unavailable(self):
        for reply in (("refusal", ""), ("max_tokens", '{"intent":'), ("end_turn", "not json"),
                      RuntimeError("connection reset")):
            ai = ClaudeAI(client=FakeClient(reply))
            with self.assertRaises(AIUnavailable):
                ai.triage(SimpleNamespace(sender="a@b.c", sender_name="", subject="", text="", attachments=[]),
                          {"today": "2026-11-06"})

    def test_without_fallbacks_uses_plain_endpoint(self):
        client = FakeClient(ok(TRIAGE))
        ClaudeAI(client=client, fallbacks=False).triage(
            SimpleNamespace(sender="a@b.c", sender_name="", subject="", text="hi", attachments=[]),
            {"today": "2026-11-06"})
        self.assertEqual(len(client.messages.calls), 1)
        self.assertNotIn("betas", client.messages.calls[0])

    def test_model_cannot_bypass_guard(self):
        bad = dict(DRAFT, body="Pay now or we involve a debt collector. Wire to IBAN GB33BUKB20201555555555.")
        c = make(ai=ClaudeAI(client=FakeClient(ok(TRIAGE), ok(bad))))
        invoice(c)
        c.test["clock"].at(4)
        c.run_dunning()
        sent = len(c.test["mailer"].sent)
        res = c.handle_inbound(reply_to(last_to(c, "ap@cust.example"), "ap@cust.example", "We pay Friday"))
        self.assertEqual(res["outcome"], "awaiting_approval")
        self.assertEqual(len(c.test["mailer"].sent), sent)
        self.assertGreaterEqual(len(res["problems"]), 2)


ADMIN, INBOUND = "a" * 30, "i" * 30


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.c = make()
        self.iid = invoice(self.c)
        self.c.test["clock"].at(4)
        self.c.run_dunning()
        self.server = make_server(self.c, "127.0.0.1", 0, ADMIN, INBOUND)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, method, path, body=None, headers=None, follow=True):
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(*([] if follow else [NoRedirect]))
        try:
            with opener.open(req, timeout=5) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def test_pay_page_and_checkout_redirect(self):
        token = link(last_to(self.c, "ap@cust.example"))
        status, body, headers = self.call("GET", f"/pay/{token}?method=card")
        self.assertEqual(status, 200)
        self.assertIn(b"Pay by card", body)
        self.assertIn(b"Pay with USDC", body)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        status, _, headers = self.call("POST", f"/pay/{token}/card", b"", follow=False)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "https://checkout.stripe.com/c/pay/cs_1")
        status, body, _ = self.call("GET", f"/pay/{token[:-2]}xx")
        self.assertEqual(status, 400)

    def test_stripe_webhook(self):
        payload = {"type": "checkout.session.completed", "data": {"object": {
            "id": "cs_9", "payment_status": "paid", "amount_total": 100000, "currency": "usd",
            "metadata": {"invoice_id": self.iid}}}}
        body, sig = signed(STRIPE_WHSEC, payload, self.c.clock())
        status, _, _ = self.call("POST", "/webhooks/stripe", body, {"Stripe-Signature": sig.replace("v1=", "v1=0")})
        self.assertEqual(status, 400)
        self.assertEqual(self.c.store.get("invoices", self.iid)["paid"], 0)
        status, out, _ = self.call("POST", "/webhooks/stripe", body, {"Stripe-Signature": sig})
        self.assertEqual((status, json.loads(out)["status"]), (200, "paid"))

    def test_inbound_and_admin_flow(self):
        raw = reply_to(last_to(self.c, "ap@cust.example"), "ap@cust.example", "Can we pay in two instalments?")
        self.assertEqual(self.call("POST", "/inbound", raw)[0], 401)
        status, out, _ = self.call("POST", "/inbound", raw, {"Authorization": f"Bearer {INBOUND}"})
        self.assertEqual(json.loads(out)["outcome"], "awaiting_approval")
        self.assertEqual(self.call("GET", "/v1/actions")[0], 401)
        auth = {"Authorization": f"Bearer {ADMIN}", "Content-Type": "application/json"}
        status, out, _ = self.call("GET", "/v1/actions", headers=auth)
        action = json.loads(out)[0]["id"]
        status, out, _ = self.call("POST", f"/v1/actions/{action}/approve",
                                   json.dumps({"user": "olena", "body": "Two payments of 500.00 work for us."}).encode(),
                                   auth)
        self.assertEqual(status, 200)
        self.assertIn("Two payments of 500.00", last_to(self.c, "ap@cust.example").get_body(("plain",)).get_content())
        status, out, _ = self.call("GET", f"/v1/invoices/{self.iid}", headers=auth)
        self.assertEqual(json.loads(out)["status"], "promised")
        status, out, _ = self.call("POST", "/v1/invoices", json.dumps({
            "customer": {"name": "New", "email": "ap@new.example"}, "number": "INV-2", "currency": "USD",
            "amount": "10.00", "issued_on": "2026-11-01", "due_on": "2026-12-01"}).encode(), auth)
        self.assertEqual(status, 201)
        self.assertEqual(self.call("POST", "/v1/invoices", json.dumps({
            "customer": {"name": "New", "email": "ap@new.example"}, "number": "INV-3", "currency": "USD",
            "amount": 10.5,
            "issued_on": "2026-11-01", "due_on": "2026-12-01"}).encode(), auth)[0], 400)
        self.assertTrue(json.loads(self.call("GET", "/v1/audit/verify", headers=auth)[1])["ok"])


if __name__ == "__main__":
    unittest.main()
