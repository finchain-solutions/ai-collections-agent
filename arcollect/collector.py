"""The collections engine.

* run_dunning()    - send the next reminder for every invoice that is due one,
                     respecting the schedule, quiet hours, promises and disputes.
* handle_inbound() - read a customer's reply, let the AI classify it and draft
                     an answer, then act within policy or queue it for a person.
* start_checkout() - turn a pay-link click into a card or USDC checkout.
* record_payment() - apply a verified provider webhook to the ledger, once.
* approve()/reject() - the human side of the approval queue.

Invoice statuses: open, promised, disputed, escalated, paid, void.
Reminders go only to `open` invoices (and to `promised` ones once the promise
is broken). Disputed invoices are never chased until the dispute is resolved.
"""
import csv
import datetime as dt
import hashlib
import logging
import os
import secrets
import time

from . import inbound as inbound_mod
from . import paylinks
from .ai import AIUnavailable, RulesAI, check_draft, facts_for, validate_triage
from .mailer import build_message
from .money import fmt, plain, to_minor
from .policy import Policy
from .templates import compose, render

log = logging.getLogger(__name__)
DAY = 86400
CHASEABLE = ("open", "promised")
# On shared mailbox providers a matching domain proves nothing; require the exact address.
FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "yahoo.com", "icloud.com",
             "proton.me", "protonmail.com", "gmx.com", "gmx.net", "aol.com", "mail.com", "ukr.net", "yandex.com"}


class CollectorError(Exception):
    status = 400


class NotFound(CollectorError):
    status = 404


class Conflict(CollectorError):
    status = 409


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


class Collector:
    def __init__(self, store, mailer, secret, company: str, from_email: str, public_url: str,
                 policy: Policy | None = None, ai=None, card=None, usdc=None, clock=time.time):
        if "@" not in from_email:
            raise ValueError("from_email must be an email address")
        paylinks.make_token(secret, "check", 0)  # validates the secret length early
        self.store = store
        self.mailer = mailer
        self.secret = secret
        self.company = company
        self.from_email = from_email
        self.public_url = public_url.rstrip("/")
        self.policy = policy or Policy()
        self.ai = ai or RulesAI()
        self.card = card
        self.usdc = usdc
        self.clock = clock

    # ------------------------------------------------------------------ setup
    def add_customer(self, name: str, email: str, contact_name: str | None = None,
                     utc_offset_minutes: int = 0) -> str:
        if "@" not in email:
            raise CollectorError("Customer email is required")
        cid = _id("cus")
        self.store.insert("customers", {"id": cid, "name": name, "email": email.strip().lower(),
                                        "contact_name": contact_name, "utc_offset_minutes": int(utc_offset_minutes),
                                        "created_at": self.clock()})
        return cid

    def add_invoice(self, customer_id: str, number: str, currency: str, amount, issued_on: str, due_on: str,
                    lines=(), documents=()) -> str:
        if not self.store.get("customers", customer_id):
            raise NotFound("Unknown customer")
        currency = currency.upper()
        minor = to_minor(amount, currency)
        if minor <= 0:
            raise CollectorError("Invoice amount must be positive")
        for day in (issued_on, due_on):
            dt.date.fromisoformat(day)
        lines = [dict(line) for line in lines]
        if lines:
            total = sum(to_minor(str(l["unit_price"]), currency) * int(l.get("quantity", 1)) for l in lines)
            if total != minor:
                raise CollectorError(f"Invoice lines add up to {fmt(total, currency)}, not {fmt(minor, currency)}")
        for doc in documents:
            if not doc.get("name"):
                raise CollectorError("Every document needs a name")
        if self.store.invoice_by_number(number):
            raise Conflict(f"Invoice {number} already exists")
        iid = _id("inv")
        now = self.clock()
        with self.store.transaction():
            self.store.insert("invoices", {
                "id": iid, "number": number, "customer_id": customer_id, "currency": currency, "amount": minor,
                "issued_on": issued_on, "due_on": due_on, "status": "open", "lines": lines,
                "documents": [dict(d) for d in documents], "created_at": now, "updated_at": now})
            self.store.audit("invoice.created", "system", {"number": number, "amount": plain(minor, currency),
                                                           "currency": currency, "due_on": due_on}, now, iid)
        return iid

    def import_csv(self, path: str) -> int:
        """Columns: customer_name, customer_email, contact_name, number, currency, amount, issued_on, due_on."""
        count = 0
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                email = row["customer_email"].strip().lower()
                found = self.store.rows("SELECT id FROM customers WHERE email=?", (email,))
                cid = found[0]["id"] if found else self.add_customer(row["customer_name"], email,
                                                                     row.get("contact_name") or None)
                if self.store.invoice_by_number(row["number"]):
                    continue
                self.add_invoice(cid, row["number"], row["currency"], row["amount"], row["issued_on"], row["due_on"])
                count += 1
        return count

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def balance(inv: dict) -> int:
        return inv["amount"] - inv["paid"] - inv["credited"]

    def _invoice(self, invoice_id: str) -> dict:
        inv = self.store.get("invoices", invoice_id)
        if not inv:
            raise NotFound("Unknown invoice")
        return inv

    def local_now(self, customer: dict, now: float | None = None) -> dt.datetime:
        now = self.clock() if now is None else now
        return (dt.datetime.fromtimestamp(now, dt.timezone.utc)
                + dt.timedelta(minutes=customer["utc_offset_minutes"])).replace(tzinfo=None)

    def _set(self, inv: dict, **fields) -> None:
        self.store.update("invoices", inv["id"], updated_at=self.clock(), **fields)
        inv.update(fields)

    def _audit(self, type_: str, data: dict, invoice_id=None, actor="system") -> None:
        self.store.audit(type_, actor, data, self.clock(), invoice_id)

    def pay_links(self, inv: dict, max_amount: int | None = None) -> dict:
        token = paylinks.make_token(self.secret, inv["id"], self.clock() + self.policy.pay_link_ttl_days * DAY,
                                    max_amount)
        base = f"{self.public_url}/pay/{token}"
        links = {"pay_url": base, "card_url": f"{base}?method=card" if self.card else None, "usdc_url": None}
        if self.usdc and self.usdc.supports(inv["currency"]):
            links["usdc_url"] = f"{base}?method=usdc"
        return links

    def _ctx(self, inv: dict, customer: dict, today: dt.date, max_amount: int | None = None) -> dict:
        due = dt.date.fromisoformat(inv["due_on"])
        return {"company": self.company, "contact_name": customer.get("contact_name"), "number": inv["number"],
                "balance": fmt(self.balance(inv), inv["currency"]), "due_on": inv["due_on"],
                "days_overdue": max(0, (today - due).days), "promised_on": inv.get("promised_on") or "",
                **self.pay_links(inv, max_amount)}

    def _reply_to(self, invoice_id: str) -> str:
        local, domain = self.from_email.split("@", 1)
        return f"{local}+{invoice_id}@{domain}"

    def _send(self, inv: dict, customer: dict, subject: str, text: str, html: str | None, kind: str,
              in_reply_to: str | None = None, attachments=(), actor="system") -> dict:
        msg = build_message(self.from_email, customer["email"], self._reply_to(inv["id"]), subject, text, html,
                            inv["id"], in_reply_to, attachments)
        self.mailer.send(msg)
        now = self.clock()
        with self.store.transaction():
            self.store.insert("messages", {
                "id": _id("msg"), "invoice_id": inv["id"], "direction": "out", "message_id": msg["Message-ID"],
                "in_reply_to": in_reply_to, "sender": self.from_email, "recipient": customer["email"],
                "subject": subject, "body": text, "kind": kind, "created_at": now})
            self._set(inv, last_contact_at=now)
            self._audit("email.sent", {"kind": kind, "subject": subject, "to": customer["email"]}, inv["id"], actor)
        return {"invoice": inv["number"], "kind": kind, "subject": subject, "to": customer["email"]}

    def _queue(self, kind: str, reason: str, invoice_id=None, payload=None) -> str:
        aid = _id("act")
        with self.store.transaction():
            self.store.insert("actions", {"id": aid, "invoice_id": invoice_id, "kind": kind, "status": "pending",
                                          "reason": reason, "payload": payload or {}, "created_at": self.clock()})
            self._audit("action.queued", {"action": aid, "kind": kind, "reason": reason}, invoice_id)
        return aid

    # ------------------------------------------------------------------ dunning
    def _in_window(self, local: dt.datetime) -> bool:
        start, end = self.policy.send_hours
        return local.weekday() in self.policy.send_weekdays and start <= local.hour < end

    def run_dunning(self) -> list:
        """One pass over chaseable invoices. Safe to run as often as you like (e.g. every 15 minutes)."""
        sent, now = [], self.clock()
        for inv in self.store.rows("SELECT * FROM invoices WHERE status IN ('open', 'promised') ORDER BY due_on"):
            customer = self.store.get("customers", inv["customer_id"])
            local = self.local_now(customer, now)
            today = local.date()
            if self.balance(inv) <= 0:
                continue
            template, broken_on = None, None
            if inv["status"] == "promised":
                deadline = dt.date.fromisoformat(inv["promised_on"]) + dt.timedelta(days=self.policy.promise_grace_days)
                if today <= deadline:
                    continue
                broken_on = inv["promised_on"]
                self._audit("promise.broken", {"promised_on": broken_on, "plan": bool(inv["plan"])}, inv["id"])
                self._set(inv, status="open", broken_promises=inv["broken_promises"] + 1, paused_until=None,
                          promised_on=None, plan=[])
                template = "broken_promise"
            if inv["paused_until"] and today < dt.date.fromisoformat(inv["paused_until"]):
                continue
            days = (today - dt.date.fromisoformat(inv["due_on"])).days
            steps = self.policy.schedule
            if template is None:
                if days >= self.policy.escalate_after_days and inv["reminder_step"] >= len(steps):
                    self._set(inv, status="escalated")
                    self._queue("escalate", f"{days} days overdue after all reminders", inv["id"],
                                {"days_overdue": days, "balance": plain(self.balance(inv), inv["currency"])})
                    continue
                due_steps = [i for i, s in enumerate(steps) if s["day"] <= days and i >= inv["reminder_step"]]
                if not due_steps:
                    continue
                step = due_steps[-1]  # an invoice imported late skips straight to the step it has reached
                template = steps[step]["template"]
            else:
                step = inv["reminder_step"] - 1
            if customer["do_not_contact"] or not self._in_window(local):
                continue
            if inv["last_contact_at"] and now - inv["last_contact_at"] < self.policy.min_days_between_messages * DAY:
                continue
            ctx = self._ctx(inv, customer, today)
            if broken_on:
                ctx["promised_on"] = broken_on
            subject, text, html = render(template, ctx)
            sent.append(self._send(inv, customer, subject, text, html, template))
            self._set(inv, reminder_step=max(inv["reminder_step"], step + 1))
        return sent

    # ------------------------------------------------------------------ inbound
    def _match_invoice(self, email) -> dict | None:
        for ref in email.in_reply_to:
            found = self.store.message_by_message_id(ref)
            if found and found["invoice_id"]:
                return self.store.get("invoices", found["invoice_id"])
        local, domain = self.from_email.split("@", 1)
        for rcpt in email.recipients:
            if rcpt.startswith(local + "+") and rcpt.endswith("@" + domain.lower()):
                inv = self.store.get("invoices", rcpt[len(local) + 1:].split("@", 1)[0])
                if inv:
                    return inv
        customers = self.store.rows("SELECT id FROM customers WHERE email=? OR email LIKE ?",
                                    (email.sender, f"%@{email.sender_domain}"))
        haystack = f"{email.subject}\n{email.text}".lower()
        for c in customers:
            for inv in self.store.invoices(customer_id=c["id"]):
                if inv["number"].lower() in haystack:
                    return inv
        return None

    def handle_inbound(self, raw: bytes) -> dict:
        email = inbound_mod.parse(raw)
        if email.message_id and self.store.message_by_message_id(email.message_id):
            return {"outcome": "duplicate"}
        inv = self._match_invoice(email)
        now = self.clock()
        self.store.insert("messages", {
            "id": _id("msg"), "invoice_id": inv["id"] if inv else None, "direction": "in",
            "message_id": email.message_id, "in_reply_to": " ".join(email.in_reply_to), "sender": email.sender,
            "recipient": ",".join(email.recipients), "subject": email.subject, "body": email.text,
            "kind": "inbound", "created_at": now, "data": {"attachments": email.attachments}})
        if inv is None:
            aid = self._queue("review_reply", "Could not match this email to an invoice", None,
                              {"from": email.sender, "subject": email.subject, "text": email.text[:2000]})
            return {"outcome": "unmatched", "action": aid}

        customer = self.store.get("customers", inv["customer_id"])
        today = self.local_now(customer, now).date()
        self._audit("email.received", {"from": email.sender, "subject": email.subject}, inv["id"])
        customer_domain = customer["email"].rsplit("@", 1)[-1]
        verified = email.sender == customer["email"] or (
            email.sender_domain == customer_domain and customer_domain not in FREE_MAIL)

        dispute = self.store.open_dispute(inv["id"])
        facts = facts_for(inv, customer, today, self.policy, self.company, dispute)
        try:
            triage = validate_triage(self.ai.triage(email, facts), inv["currency"])
        except AIUnavailable as exc:
            aid = self._queue("review_reply", str(exc), inv["id"], {"from": email.sender, "text": email.text[:2000]})
            return {"outcome": "needs_review", "invoice": inv["number"], "action": aid, "reason": str(exc)}
        if email.auto_reply:
            triage["intent"] = "out_of_office"
        self._audit("ai.triage", {"engine": self.ai.name, **{k: triage[k] for k in (
            "intent", "confidence", "sentiment", "suspicious", "dispute_reason", "promised_date")}}, inv["id"])
        result = {"invoice": inv["number"], "intent": triage["intent"], "triage": triage}

        intent = triage["intent"]
        # Only the customer's own mailbox may pause reminders; anything else falls through to a person.
        if intent == "out_of_office" and verified and not triage["suspicious"]:
            limit = today + dt.timedelta(days=self.policy.ooo_max_pause_days)
            back = dt.date.fromisoformat(triage["return_date"]) if triage["return_date"] else today + dt.timedelta(7)
            self._set(inv, paused_until=min(back, limit).isoformat())
            return {**result, "outcome": "paused", "until": inv["paused_until"]}

        review_reasons = []
        if triage["suspicious"]:
            review_reasons.append(f"Suspicious: {triage['suspicious_reason'] or 'flagged by AI'}")
        if not verified:
            review_reasons.append(f"Sender {email.sender} is not the customer's contact")
        if triage["confidence"] == "low":
            review_reasons.append("AI is not confident")
        if triage["sentiment"] == "hostile":
            review_reasons.append("Customer is upset; a person should answer")
        if inv["status"] not in ("open", "promised", "disputed"):
            review_reasons.append(f"Invoice is {inv['status']}")
        if review_reasons or intent in ("other", "unsubscribe", "wrong_contact"):
            if intent == "unsubscribe" and verified and not triage["suspicious"]:
                self.store.update("customers", customer["id"], do_not_contact=1)
                self._audit("customer.do_not_contact", {"customer": customer["id"]}, inv["id"])
            kind = "update_contact" if intent == "wrong_contact" and triage["new_contact_email"] else "review_reply"
            payload = {"from": email.sender, "text": email.text[:2000], "triage": triage,
                       "in_reply_to": email.message_id}
            if kind == "update_contact":
                payload["new_email"] = triage["new_contact_email"]
                payload["customer_id"] = customer["id"]
            aid = self._queue(kind, "; ".join(review_reasons) or f"Intent {intent} needs a person", inv["id"], payload)
            if not triage["suspicious"] and verified:
                self._pause_for_review(inv, today)
            return {**result, "outcome": "needs_review", "action": aid}

        # Intent-specific state changes, made before the reply is drafted.
        if intent == "payment_claimed":
            self._set(inv, paused_until=(today + dt.timedelta(days=self.policy.payment_claim_pause_days)).isoformat())
            self._queue("check_payment", "Customer says it is paid: match it in the bank", inv["id"],
                        {"reference": triage["payment_reference"],
                         "amount": plain(triage["claimed_paid_amount"], inv["currency"])
                         if triage["claimed_paid_amount"] else None})
        elif intent == "promise_to_pay":
            promised = triage["promised_date"]
            too_far = today + dt.timedelta(days=self.policy.max_promise_days)
            if not promised or dt.date.fromisoformat(promised) < today or dt.date.fromisoformat(promised) > too_far:
                aid = self._queue("review_reply", f"Promise date {promised or 'missing'} is outside policy",
                                  inv["id"], {"from": email.sender, "text": email.text[:2000], "triage": triage,
                                              "in_reply_to": email.message_id})
                return {**result, "outcome": "needs_review", "action": aid}
            if inv["status"] != "disputed":
                self._set(inv, status="promised", promised_on=promised)
                self._audit("promise.recorded", {"promised_on": promised}, inv["id"])
        elif intent == "dispute":
            disputed = triage["disputed_amount"]
            if disputed is not None and disputed > self.balance(inv):
                disputed = None
            if dispute is None:
                did = _id("dsp")
                self.store.insert("disputes", {"id": did, "invoice_id": inv["id"], "status": "open",
                                               "reason": triage["dispute_reason"], "disputed_amount": disputed,
                                               "summary": triage["summary"], "created_at": self.clock()})
                dispute = self.store.get("disputes", did)
                self._audit("dispute.opened", {"dispute": did, "reason": triage["dispute_reason"],
                                               "disputed_amount": plain(disputed, inv["currency"]) if disputed else None},
                            inv["id"])
            self._set(inv, status="disputed", promised_on=None)

        facts = facts_for(inv, customer, today, self.policy, self.company, dispute, triage)
        try:
            draft, problems = check_draft(self.ai.draft(email, facts), facts, self.policy)
        except AIUnavailable as exc:
            aid = self._queue("review_reply", str(exc), inv["id"], {"from": email.sender, "text": email.text[:2000],
                                                                   "triage": triage, "in_reply_to": email.message_id})
            return {**result, "outcome": "needs_review", "action": aid}

        payload = {"draft": self._printable(draft, inv["currency"]), "problems": problems, "triage": triage,
                   "in_reply_to": email.message_id, "engine": self.ai.name}
        auto = (not problems
                and draft["proposed_action"] in ("none", "send_documents", "resend_invoice")
                and (intent in self.policy.auto_send_intents
                     or (intent == "dispute" and self.policy.auto_send_dispute_replies)))
        if auto:
            sent = self._send_draft(inv, customer, draft, email.message_id, actor=f"ai:{self.ai.name}")
            return {**result, "outcome": "replied", "email": sent}
        reason = ("Draft failed checks: " + "; ".join(problems)) if problems else \
            f"{intent.replace('_', ' ')} reply ({draft['proposed_action']}) needs approval"
        aid = self._queue("send_reply", reason, inv["id"], payload)
        self._pause_for_review(inv, today)
        return {**result, "outcome": "awaiting_approval", "action": aid, "problems": problems}

    def _pause_for_review(self, inv: dict, today: dt.date) -> None:
        """The customer is waiting for our answer: do not send them a reminder in the meantime."""
        until = (today + dt.timedelta(days=self.policy.review_pause_days)).isoformat()
        if not inv["paused_until"] or inv["paused_until"] < until:
            self._set(inv, paused_until=until)

    @staticmethod
    def _printable(draft: dict, currency: str) -> dict:
        out = dict(draft)
        for key in ("credit_amount", "pay_amount"):
            out[key] = plain(out[key], currency) if out[key] is not None else None
        out["installments"] = [{"due_on": i["due_on"], "amount": plain(i["amount"], currency)}
                               for i in draft["installments"]]
        return out

    def _send_draft(self, inv: dict, customer: dict, draft: dict, in_reply_to, actor: str, credit: int = 0) -> dict:
        today = self.local_now(customer).date()
        ctx = self._ctx(inv, customer, today, draft["pay_amount"])
        if credit:
            ctx["balance"] = fmt(self.balance(inv) - credit, inv["currency"])
        text, html = compose(draft["body"], ctx)
        docs = {d["name"]: d for d in inv["documents"]}
        attachments = [docs[n]["path"] for n in draft["documents"]
                       if n in docs and docs[n].get("path") and os.path.isfile(docs[n]["path"])]
        return self._send(inv, customer, draft["subject"] or f"Re: invoice {inv['number']}", text, html,
                          "ai_reply", in_reply_to, attachments, actor)

    # ------------------------------------------------------------------ approval queue
    def pending(self) -> list:
        return self.store.actions(status="pending")

    def approve(self, action_id: str, user: str, edits: dict | None = None) -> dict:
        """Approve a queued action. `edits` may replace subject/body of a reply (the person owns the wording)."""
        if not user:
            raise CollectorError("Approver name is required")
        with self.store.transaction():
            act = self.store.get("actions", action_id)
            if not act:
                raise NotFound("Unknown action")
            if act["status"] != "pending":
                raise Conflict(f"Action is already {act['status']}")
            self.store.update("actions", action_id, status="approved", decided_at=self.clock(), decided_by=user)
            self._audit("action.approved", {"action": action_id, "kind": act["kind"], "edited": bool(edits)},
                        act["invoice_id"], f"user:{user}")
        try:
            return self._execute(act, user, edits)
        except Exception:
            # Nothing was sent: put the action back so a person can retry or reject it.
            self.store.update("actions", action_id, status="pending", decided_at=None, decided_by=None)
            self._audit("action.failed", {"action": action_id}, act["invoice_id"], f"user:{user}")
            raise

    def _execute(self, act: dict, user: str, edits: dict | None) -> dict:
        result = {"action": act["id"], "kind": act["kind"], "status": "approved"}
        if act["kind"] == "send_reply":
            inv = self._invoice(act["invoice_id"])
            customer = self.store.get("customers", inv["customer_id"])
            d = dict(act["payload"]["draft"])
            if edits:
                d.update({k: v for k, v in edits.items() if k in ("subject", "body")})
            cur = inv["currency"]
            draft = {**d, "credit_amount": to_minor(d["credit_amount"], cur) if d.get("credit_amount") else None,
                     "pay_amount": to_minor(d["pay_amount"], cur) if d.get("pay_amount") else None,
                     "installments": [{"due_on": i["due_on"], "amount": to_minor(i["amount"], cur)}
                                      for i in d.get("installments") or []]}
            credit = draft["credit_amount"] or 0
            if credit > self.balance(inv):
                raise Conflict("The proposed credit is larger than what is still owed")
            # Send first: if the email fails nothing else has changed and the action goes back to pending.
            result["email"] = self._send_draft(inv, customer, draft, act["payload"].get("in_reply_to"),
                                               actor=f"user:{user}", credit=credit)
            if credit:
                if self.store.open_dispute(inv["id"]):
                    self.resolve_dispute(inv["id"], user, f"Credit note {plain(credit, cur)} {cur}")
                self.apply_credit(inv["id"], plain(credit, cur), user, "Approved AI proposal")
                inv = self._invoice(inv["id"])
            if draft["installments"] and inv["status"] in ("open", "promised", "disputed"):
                target, plan = inv["paid"], []
                for item in draft["installments"]:
                    target += item["amount"]
                    plan.append({"due_on": item["due_on"], "amount": item["amount"], "paid_target": target})
                self._set(inv, status="promised", promised_on=plan[0]["due_on"], plan=plan)
                self._audit("payment_plan.agreed", {"installments": d["installments"]}, inv["id"], f"user:{user}")
        elif act["kind"] == "update_contact":
            self.store.update("customers", act["payload"]["customer_id"], email=act["payload"]["new_email"])
            self._audit("customer.contact_changed", {"email": act["payload"]["new_email"]}, act["invoice_id"],
                        f"user:{user}")
        return result

    def reject(self, action_id: str, user: str, note: str = "") -> dict:
        with self.store.transaction():
            act = self.store.get("actions", action_id)
            if not act:
                raise NotFound("Unknown action")
            if act["status"] != "pending":
                raise Conflict(f"Action is already {act['status']}")
            self.store.update("actions", action_id, status="rejected", decided_at=self.clock(), decided_by=user)
            self._audit("action.rejected", {"action": action_id, "note": note[:300]}, act["invoice_id"], f"user:{user}")
        return {"action": action_id, "status": "rejected"}

    # ------------------------------------------------------------------ ledger
    def apply_credit(self, invoice_id: str, amount, user: str, note: str = "") -> dict:
        with self.store.transaction():
            inv = self._invoice(invoice_id)
            minor = to_minor(amount, inv["currency"])
            if minor <= 0 or minor > self.balance(inv):
                raise CollectorError("Credit must be positive and no more than the open balance")
            self._set(inv, credited=inv["credited"] + minor)
            self._audit("credit.applied", {"amount": plain(minor, inv["currency"]), "note": note[:300]},
                        invoice_id, f"user:{user}")
            self._settle_if_done(inv)
        return self._view(inv)

    def resolve_dispute(self, invoice_id: str, user: str, resolution: str) -> dict:
        with self.store.transaction():
            inv = self._invoice(invoice_id)
            dispute = self.store.open_dispute(invoice_id)
            if not dispute:
                raise Conflict("No open dispute on this invoice")
            self.store.update("disputes", dispute["id"], status="resolved", resolved_at=self.clock(),
                              resolution=resolution[:500])
            if inv["status"] == "disputed":
                self._set(inv, status="open", paused_until=None)
            self._audit("dispute.resolved", {"dispute": dispute["id"], "resolution": resolution[:500]},
                        invoice_id, f"user:{user}")
            self._settle_if_done(inv)
        return self._view(inv)

    def _settle_if_done(self, inv: dict) -> None:
        if self.balance(inv) <= 0 and inv["status"] != "paid":
            self._set(inv, status="paid", paused_until=None)
            for d in self.store.rows("SELECT id FROM disputes WHERE invoice_id=? AND status='open'", (inv["id"],)):
                self.store.update("disputes", d["id"], status="resolved", resolved_at=self.clock(),
                                  resolution="Invoice settled")
            for a in self.store.actions(status="pending", invoice_id=inv["id"]):
                self.store.update("actions", a["id"], status="obsolete", decided_at=self.clock(), decided_by="system")
            self._audit("invoice.paid", {"paid": plain(inv["paid"], inv["currency"]),
                                         "credited": plain(inv["credited"], inv["currency"])}, inv["id"])

    def record_payment(self, event) -> dict:
        """Apply a verified provider event. Idempotent: the same provider reference is counted once."""
        if event.partial:
            return self._flag_partial(event)
        with self.store.transaction():
            if self.store.payment_exists(event.provider, event.provider_ref):
                return {"outcome": "duplicate"}
            inv = self.store.get("invoices", event.invoice_id)
            if not inv:
                raise NotFound("Payment for an unknown invoice")
            if event.currency.upper() != inv["currency"]:
                raise CollectorError(f"Payment in {event.currency}, invoice in {inv['currency']}")
            self.store.insert("payments", {"id": _id("pay"), "invoice_id": inv["id"], "provider": event.provider,
                                           "provider_ref": event.provider_ref, "amount": event.amount,
                                           "currency": inv["currency"], "received_at": self.clock()})
            self._set(inv, paid=inv["paid"] + event.amount)
            over = -self.balance(inv)
            self._audit("payment.received", {"provider": event.provider, "ref": event.provider_ref,
                                             "amount": plain(event.amount, inv["currency"]), "note": event.note,
                                             "overpaid": plain(over, inv["currency"]) if over > 0 else None},
                        inv["id"], f"provider:{event.provider}")
            nxt = next((i for i in inv["plan"] if inv["paid"] < i["paid_target"]), None)
            if nxt and inv["status"] == "promised" and nxt["due_on"] != inv["promised_on"]:
                self._set(inv, promised_on=nxt["due_on"])
                self._audit("payment_plan.instalment_paid", {"next_due": nxt["due_on"]}, inv["id"])
            self._settle_if_done(inv)
            if over > 0:  # queued after settling, so closing the invoice does not close this task
                self._queue("refund_excess", f"Overpaid by {fmt(over, inv['currency'])}", inv["id"],
                            {"amount": plain(over, inv["currency"])})
        customer = self.store.get("customers", inv["customer_id"])
        left = max(0, self.balance(inv))
        lead = (f"We have received your payment of {fmt(event.amount, inv['currency'])} for invoice {inv['number']}. "
                + ("The invoice is now fully paid. Thank you!" if left == 0 else
                   f"The remaining balance is {fmt(left, inv['currency'])}."))
        ctx = self._ctx(inv, customer, self.local_now(customer).date())
        if left == 0:
            ctx.update(card_url=None, usdc_url=None)
        text, html = compose(lead, ctx, closing="")
        self._send(inv, customer, f"Payment received for invoice {inv['number']}", text, html, "receipt")
        return {"outcome": "applied", "invoice": inv["number"], "status": inv["status"],
                "balance": plain(left, inv["currency"])}

    def _flag_partial(self, event) -> dict:
        """An underpayment is not booked (the rest may still arrive and complete the checkout).
        A person is asked to match it, and reminders pause so the customer is not chased meanwhile."""
        with self.store.transaction():
            inv = self.store.get("invoices", event.invoice_id)
            if not inv:
                raise NotFound("Payment for an unknown invoice")
            ref = f"{event.provider}:{event.provider_ref}"
            if any(a["payload"].get("ref") == ref for a in self.store.actions(invoice_id=inv["id"], limit=1000)):
                return {"outcome": "duplicate"}
            amount = fmt(event.amount, event.currency)
            self._queue("check_payment", f"Underpayment of {amount} received: match it by hand", inv["id"],
                        {"ref": ref, "amount": plain(event.amount, event.currency)})
            customer = self.store.get("customers", inv["customer_id"])
            today = self.local_now(customer).date()
            self._set(inv, paused_until=(today + dt.timedelta(days=self.policy.payment_claim_pause_days)).isoformat())
        return {"outcome": "needs_review", "invoice": inv["number"]}

    # ------------------------------------------------------------------ pay links
    def checkout_page(self, token: str) -> dict:
        claims = paylinks.read_token(self.secret, token, self.clock())
        inv = self._invoice(claims["inv"])
        owed = self.balance(inv)
        amount = min(owed, claims["max"]) if claims.get("max") else owed
        return {"invoice": inv, "amount": max(0, amount),
                "methods": [m for m, p in (("card", self.card), ("usdc", self.usdc))
                            if p and p.supports(inv["currency"])]}

    def start_checkout(self, token: str, method: str) -> str:
        page = self.checkout_page(token)
        inv, amount = page["invoice"], page["amount"]
        if inv["status"] in ("paid", "void") or amount <= 0:
            raise Conflict("This invoice has nothing left to pay")
        if method not in page["methods"]:
            raise CollectorError("This payment method is not available for this invoice")
        provider = self.card if method == "card" else self.usdc
        # Same invoice, amount and method within one hour -> same provider session (no duplicate checkouts).
        bucket = int(self.clock() // 3600)
        key = hashlib.sha256(f"{inv['id']}|{amount}|{method}|{bucket}".encode()).hexdigest()[:32]
        url = provider.create_checkout(inv, amount, key)
        self._audit("checkout.started", {"method": method, "amount": plain(amount, inv["currency"])}, inv["id"],
                    "customer")
        return url

    # ------------------------------------------------------------------ views
    def _view(self, inv: dict) -> dict:
        cur = inv["currency"]
        return {"id": inv["id"], "number": inv["number"], "status": inv["status"], "currency": cur,
                "amount": plain(inv["amount"], cur), "paid": plain(inv["paid"], cur),
                "credited": plain(inv["credited"], cur), "balance": plain(max(0, self.balance(inv)), cur),
                "due_on": inv["due_on"], "promised_on": inv["promised_on"], "paused_until": inv["paused_until"],
                "reminders_sent": inv["reminder_step"], "broken_promises": inv["broken_promises"]}

    def invoice_view(self, invoice_id: str) -> dict:
        inv = self._invoice(invoice_id)
        view = self._view(inv)
        view["dispute"] = self.store.open_dispute(invoice_id)
        view["messages"] = [{k: m[k] for k in ("direction", "kind", "subject", "created_at")}
                            for m in self.store.messages_for(invoice_id)]
        return view

    def aging(self) -> dict:
        """Open balances by currency and age bucket: the number a CFO asks for first."""
        today = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc).date()
        buckets = {}
        for inv in self.store.rows("SELECT * FROM invoices WHERE status NOT IN ('paid', 'void')"):
            days = (today - dt.date.fromisoformat(inv["due_on"])).days
            name = ("current" if days <= 0 else "1-30" if days <= 30 else "31-60" if days <= 60
                    else "61-90" if days <= 90 else "90+")
            cur = buckets.setdefault(inv["currency"], {})
            cur[name] = cur.get(name, 0) + self.balance(inv)
        return {c: {k: plain(v, c) for k, v in b.items()} for c, b in buckets.items()}
