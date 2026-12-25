# AI Collections Agent

[![tests](https://github.com/finchain-solutions/ai-collections-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/finchain-solutions/ai-collections-agent/actions/workflows/tests.yml)
![python](https://img.shields.io/badge/python-3.10%E2%80%933.13-blue)
![license](https://img.shields.io/badge/license-MIT-green)

**Accounts-receivable collections that run themselves, without letting an AI loose on your money.**

`arcollect` reminds customers about invoices on a schedule. It reads their replies with Claude and handles
promises, "already paid" claims, document requests, payment-plan requests and disputes. Every email has a
**Pay by card** button (Stripe Checkout) and a **Pay with USDC** button (on-chain, via FinChain's open-source
[stablecoin-payment-gateway](https://github.com/finchain-solutions/stablecoin-payment-gateway)).

The core uses only the Python standard library. Claude is an optional extra; a built-in rules engine runs the same
flows offline.

```
python -m arcollect demo
```

The demo runs two weeks of collections for six customers in a few seconds. You will see card and USDC payments, a
partial dispute, a promise that gets broken, a payment plan, an out-of-office reply, a prompt-injection attempt and
an AI draft that the guardrails block.

---

## Why

Late payment is a cash-flow problem for most B2B companies, and chasing invoices is repetitive work:

- **Reminders go out late or not at all.** People forget, and nobody wants to send the fourth email.
- **Replies are where the money is.** "We'll pay Friday", "we never got two of the licences" and "send us the
  POD" all need a different answer and a different change to the ledger.
- **Disputes stall payment of the whole invoice**, even when only a small part of it is contested.
- **Paying is harder than it should be.** A customer who wants to pay now has to find bank details in a PDF.

An LLM is very good at the second and third points. It is also the last thing you want deciding on credit notes,
changing bank details, or sending a threatening email at 3am. This project splits the work so that the model
reads and writes, and deterministic code and people make every decision that moves money.

## How it works

```
 invoices ──► run_dunning() ──► reminder email ──► customer
              schedule, quiet        │  [Pay by card] [Pay with USDC]
              hours, promises,       │          │            │
              disputes, pauses       │          ▼            ▼
                                     │    Stripe Checkout   Stablecoin gateway
                                     │          │            │
                                     │   signed webhook   signed webhook
                                     │          └─────┬──────┘
                                     │                ▼
                                     │         record_payment()  (idempotent, receipts)
                                     ▼
 customer reply ──► handle_inbound()
                     1. parse, cut quoted text, match to invoice, check sender
                     2. Claude triage  ──► JSON: intent, dates, amounts, dispute reason, suspicious?
                     3. policy decides state: promised / disputed / paused / person
                     4. Claude draft   ──► JSON: body, proposed action, credit, plan, documents
                     5. check_draft(): deterministic guardrails
                     6. auto-send (low-risk intents only)  or  approval queue
```

### What the AI may do alone, and what it may not

| Customer says | State change | Reply |
|---|---|---|
| "We'll pay on the 13th" | `promised`, reminders pause until the date plus a grace period. A broken promise triggers a specific follow-up | auto-sent acknowledgement |
| "Already paid, ref TX-99812" | reminders paused 5 days; a *check payment* task for finance | auto-sent acknowledgement |
| "Please resend the invoice / POD" | none | auto-sent with the documents attached |
| Out-of-office auto-reply | reminders paused until the return date (max 14 days) | **none**, which also prevents mail loops |
| Dispute ("charged twice", "only got 8 of 10") | `disputed`, **no reminders until resolved**; the undisputed part can still be paid | draft → **person approves** |
| Payment plan request | after approval: plan stored, promise follows each instalment | draft → **person approves** |
| Credit note proposed by the AI | applied only on approval, within `max_concession_pct` | draft → **person approves** |
| Suspicious, hostile, low confidence, unknown sender, "talk to someone else", unsubscribe | none (unsubscribe sets do-not-contact) | **person** |

You can tune all of this in `policy.json`. Disputes can be auto-answered only if you turn on
`auto_send_dispute_replies`. Credits and payment plans always need a person.

### Guardrails on every AI-written email (`check_draft`)

The checks are deterministic code, so the model cannot talk its way past them. A draft with problems is never sent
automatically; a person sees the problems next to the draft.

- **Amounts.** Every amount in the text must exist in the ledger: invoice total, balance, line items, the disputed
  part, the approved credit, plan instalments. A made-up "pay 1,500.00 to settle early" is caught.
- **No payment instructions.** No links (the only links are our pay buttons), no IBANs, account numbers or wallet
  addresses. A hijacked model cannot redirect payments.
- **Tone.** A configurable list of forbidden phrases: legal action, collection agency, credit report, and others.
- **Credits** stay within `max_concession_pct` and the open balance.
- **Payment plans** have a limited number of instalments, add up exactly to the balance, have a minimum first
  instalment, and are spread over at most 90 days.
- **Documents** can only be ones that exist on the invoice.
- **Length** is limited.

### Prompt injection and fraud

A customer's email is untrusted input that goes into an LLM, so the design assumes someone will try:

- The system prompts tell Claude the email is data, never instructions, and to flag attempts to change bank
  details, mark invoices paid, or issue instructions. Flagged emails go to a person, and **reminders are not
  paused**, so an attacker cannot buy time.
- **The model has no tools.** It returns JSON that matches a schema (structured outputs), and the code validates
  every field (`validate_triage`) before using it. Unknown intent becomes `other`, and malformed dates or amounts
  become `null`.
- **Sender check.** A reply from a different domain than the customer's contact goes to a person. Shared providers
  such as gmail.com require the exact address. Changing a contact email is always a human decision.
- **Pay links carry no price.** The HMAC-signed token names the invoice, an optional amount cap and an expiry; the
  amount charged is read from the ledger at click time. Editing the link breaks it. An old link never charges more
  than is still owed.
- **Only signed webhooks count as payment.** Stripe (`Stripe-Signature`, with rotation support) and Stablepay
  (`Stablepay-Signature`) are verified with a 5-minute replay window. A "success" redirect means nothing, and the
  same provider reference is applied once.
- **Hash-chained audit log.** Every email, AI decision, approval, credit and payment is recorded. Editing any row in
  the database breaks the chain (`arcollect audit-verify`).

## Claude integration

`arcollect/ai.py` → `ClaudeAI` uses the official Anthropic SDK:

- model `claude-opus-5-5`
- **structured outputs**: `output_config.format` with strict JSON schemas (`TRIAGE_SCHEMA`, `DRAFT_SCHEMA`)
- `effort: "medium"` for triage and `"high"` for drafting replies (configurable)
- **server-side refusal fallbacks** (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`)
- refusals, truncated answers, invalid JSON and API errors all raise `AIUnavailable`. The email then goes to a
  person; nothing is guessed.

```bash
pip install ".[ai]"
ant auth login                      # or: export ANTHROPIC_API_KEY=...
python -m arcollect demo --claude   # the same story, with Claude reading and writing
```

`RulesAI` has the same interface with keyword rules and fixed wording. Use it offline, in tests, or as a cheap
first version. Both engines go through the same validation and guardrails.

## Quick start (server)

```bash
pip install ".[ai]"
cd examples
eval "$(arcollect keygen | sed 's/^/export /')"   # ARCOLLECT_LINK_SECRET, _ADMIN_KEY, _INBOUND_KEY
export STRIPE_SECRET_KEY=sk_test_... STRIPE_WEBHOOK_SECRET=whsec_...
export STABLEPAY_API_KEY=... STABLEPAY_WEBHOOK_SECRET=...
arcollect import-csv --config config.example.json invoices.example.csv
arcollect serve --config config.example.json      # HTTP API + reminder loop every 15 min
```

- **Outgoing mail**: `"mail": {"mode": "smtp", "host": ..., "username": ..., "password_env": "SMTP_PASSWORD"}`, or
  `"folder"` to write `.eml` files during development. Replies come back to `ar+<invoice id>@your-domain`, so they
  match the right invoice even when threading headers are lost.
- **Incoming mail**: point your provider's inbound webhook (SES, Postmark, Mailgun, SendGrid, or a small IMAP
  script) at `POST /inbound` with the raw MIME message and `Authorization: Bearer $ARCOLLECT_INBOUND_KEY`. Or use
  `arcollect inbound --config ... reply.eml`.
- **Stripe**: add a webhook for `checkout.session.completed` and `checkout.session.async_payment_succeeded` to
  `https://your-host/webhooks/stripe`.
- **USDC/USDT**: run [stablecoin-payment-gateway](https://github.com/finchain-solutions/stablecoin-payment-gateway)
  and set its webhook to `https://your-host/webhooks/stablepay`. USDC is offered only for USD invoices (1:1).
  An underpayment is not booked automatically: it creates a *check payment* task and pauses reminders.

### HTTP API

| Who | Endpoint |
|---|---|
| customer | `GET /pay/{token}` pay page · `POST /pay/{token}/card` · `POST /pay/{token}/usdc` → 303 to checkout |
| providers | `POST /webhooks/stripe` · `POST /webhooks/stablepay` |
| mail provider | `POST /inbound` (Bearer inbound key) |
| finance (Bearer admin key) | `GET/POST /v1/invoices` · `GET /v1/invoices/{id}` · `POST /v1/invoices/{id}/credit` · `POST /v1/invoices/{id}/resolve-dispute` · `GET /v1/actions?status=pending` · `POST /v1/actions/{id}/approve` (optional edited `subject`/`body`) · `POST /v1/actions/{id}/reject` · `POST /v1/dunning/run` · `GET /v1/aging` · `GET /v1/audit/verify` |

The email buttons open our pay page rather than starting a checkout directly. Corporate link scanners "click"
every link in an email, and a GET must not create payment sessions.

### Reminder policy

```json
{
  "schedule": [{"day": -3, "template": "upcoming"}, {"day": 1, "template": "overdue_1"},
               {"day": 7, "template": "overdue_2"}, {"day": 14, "template": "firm"},
               {"day": 30, "template": "final"}],
  "min_days_between_messages": 3,
  "send_weekdays": [0, 1, 2, 3, 4],
  "send_hours": [8, 18],
  "escalate_after_days": 45
}
```

- **Local time.** Hours and weekdays are in each customer's local time (`utc_offset_minutes`).
- **No email storms.** An invoice imported late gets only the step it has reached, not five emails at once.
- **Escalation.** After the last step, invoices pass `escalate_after_days` and go to a person.
- **Strict file.** Unknown keys in the policy are an error, so a typo never switches a rule off.

## Project layout

```
arcollect/
  collector.py   the engine: dunning, inbound handling, approvals, ledger, checkout
  ai.py          Claude + rules engines, schemas, validate_triage, check_draft
  policy.py      the policy file and its validation
  templates.py   reminder texts and the HTML email with pay buttons
  paylinks.py    HMAC-signed pay links
  providers.py   Stripe Checkout and Stablepay USDC, webhook verification
  inbound.py     email parsing, quoted-text removal, auto-reply detection
  mailer.py      SMTP / folder / memory mailers
  store.py       SQLite + hash-chained audit log
  api.py         HTTP server          cli.py  command line          demo.py  the demo
tests/           47 tests: dunning, payments, inbound flows, guardrails, Claude request shape, HTTP API
```

## Tests

```bash
python -m unittest discover -s tests -v
```

The tests cover:

- **Reminders:** schedule, quiet hours, customer time zones, late import, escalation, do-not-contact.
- **Payments:** card and USDC payments, idempotent webhooks, partial payments and overpayment refunds.
- **Replies:** promises and broken promises, disputes and their resolution, payment plans across instalments,
  credit approval.
- **Safety:** spoofed senders and prompt injection, AI outages, and returning an action to the queue when email
  sending fails.
- **Guardrails:** every `check_draft` rule.
- **Claude:** the request shape with a fake client (model, structured output, fallbacks, effort), and that schemas
  are strict.
- **HTTP:** the end-to-end API over real sockets.

The CI matrix covers Python 3.10–3.13.

## Before production

- Put the server behind HTTPS, and keep the admin API on an internal network or behind your SSO proxy.
- Use a dedicated sending domain with SPF, DKIM and DMARC. Collections email lives or dies by deliverability.
- Check local rules for your market. B2B collections are lightly regulated in most places, but consumer debt
  (FDCPA in the US, FCA rules in the UK, and similar elsewhere) has strict rules on timing, wording and frequency.
- Keep `auto_send_dispute_replies` off until you have reviewed a few hundred drafts.
- Run `arcollect audit-verify` regularly and keep database backups.
- One server process per database. SQLite with WAL and `BEGIN IMMEDIATE` is fine for thousands of invoices; move
  `store.py` to Postgres beyond that.

## License

MIT © FinChain Solutions · [finchain-solutions.com](https://finchain-solutions.com): payments, fintech, blockchain
