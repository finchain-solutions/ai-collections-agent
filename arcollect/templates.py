"""Reminder emails: plain text plus HTML with "Pay by card" and "Pay with USDC" buttons.

Tone rises step by step but never threatens. Every email invites the customer
to reply if something is wrong: an early dispute is cheaper than a late one.
"""
from html import escape

TEMPLATES = {
    "upcoming": (
        "Invoice {number} is due on {due_on}",
        "This is a friendly heads-up that invoice {number} for {balance} is due on {due_on}.",
    ),
    "overdue_1": (
        "Invoice {number} is now overdue",
        "Our records show invoice {number} for {balance} was due on {due_on} and is still open. "
        "If you have already paid, thank you, and please ignore this message.",
    ),
    "overdue_2": (
        "Reminder: invoice {number} is {days_overdue} days overdue",
        "Invoice {number} for {balance} is now {days_overdue} days past its due date of {due_on}. "
        "Could you let us know when we can expect payment?",
    ),
    "firm": (
        "Action needed: invoice {number} ({balance}) is {days_overdue} days overdue",
        "Invoice {number} for {balance} remains unpaid {days_overdue} days after the due date. "
        "Please arrange payment this week, or reply and tell us what is holding it up.",
    ),
    "final": (
        "Final reminder: invoice {number} ({balance})",
        "This is our final automated reminder for invoice {number} ({balance}, due {due_on}). "
        "After this, your account manager will contact you directly to resolve the balance.",
    ),
    "broken_promise": (
        "Invoice {number}: payment expected on {promised_on} has not arrived",
        "You let us know invoice {number} would be paid by {promised_on}, but we have not received "
        "the payment yet. The open balance is {balance}.",
    ),
}

CLOSING = ("Pay securely online with the button below. If anything about this invoice looks "
           "wrong, just reply to this email and we will sort it out.")


def render(name: str, ctx: dict) -> tuple[str, str, str]:
    """Return (subject, text, html) for a reminder template."""
    subject_tpl, lead_tpl = TEMPLATES[name]
    subject = subject_tpl.format(**ctx)
    lead = lead_tpl.format(**ctx)
    return subject, *compose(lead, ctx)


def compose(lead: str, ctx: dict, closing: str = CLOSING) -> tuple[str, str]:
    """Wrap a message body (from a template, a rule or the AI) with greeting, pay buttons and signature."""
    greeting = f"Hello {ctx['contact_name']}," if ctx.get("contact_name") else "Hello,"
    buttons = [("Pay by card", ctx.get("card_url"))]
    if ctx.get("usdc_url"):
        buttons.append(("Pay with USDC", ctx["usdc_url"]))
    buttons = [(label, url) for label, url in buttons if url]

    text_parts = [greeting, "", lead.strip(), ""]
    if buttons:
        text_parts += [closing, ""] + [f"{label}: {url}" for label, url in buttons] + [""]
    text_parts += [f"Invoice: {ctx['number']}  |  Open balance: {ctx['balance']}  |  Due: {ctx['due_on']}",
                   "", "Kind regards,", ctx["company"]]
    text = "\n".join(text_parts) + "\n"

    paragraphs = "".join(f'<p style="margin:0 0 14px">{escape(p)}</p>'
                         for p in lead.strip().split("\n\n") if p.strip())
    button_html = "".join(
        f'<a href="{escape(url, quote=True)}" style="display:inline-block;margin:0 8px 8px 0;'
        f'padding:12px 22px;border-radius:6px;background:{"#1a56db" if i == 0 else "#0e9f6e"};'
        f'color:#ffffff;text-decoration:none;font-weight:600">{escape(label)}</a>'
        for i, (label, url) in enumerate(buttons))
    html = (
        '<!doctype html><html><body style="margin:0;background:#f4f5f7;font-family:Arial,sans-serif;color:#1f2937">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">'
        '<table role="presentation" width="560" cellpadding="0" cellspacing="0" '
        'style="background:#ffffff;margin:24px 0;border-radius:8px;padding:28px">'
        f'<tr><td><p style="margin:0 0 14px">{escape(greeting)}</p>{paragraphs}'
        + (f'<p style="margin:0 0 14px">{escape(closing)}</p><div style="margin:8px 0 18px">{button_html}</div>'
           if buttons else "")
        + '<table role="presentation" cellpadding="6" style="border-top:1px solid #e5e7eb;width:100%;'
          'font-size:14px;margin-top:6px">'
        f'<tr><td>Invoice</td><td align="right"><b>{escape(ctx["number"])}</b></td></tr>'
        f'<tr><td>Open balance</td><td align="right"><b>{escape(ctx["balance"])}</b></td></tr>'
        f'<tr><td>Due date</td><td align="right">{escape(ctx["due_on"])}</td></tr></table>'
        f'<p style="margin:18px 0 0">Kind regards,<br>{escape(ctx["company"])}</p>'
        '</td></tr></table></td></tr></table></body></html>'
    )
    return text, html
