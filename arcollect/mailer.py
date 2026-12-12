"""Outgoing email: SMTP for production, a folder of .eml files for development,
and an in-memory list for tests and the demo.

Every message gets a unique Message-ID and a Reply-To of
`<local>+<invoice id>@<domain>`, so replies can be matched to the invoice even
when the customer's mail client drops the threading headers.
"""
import os
import secrets
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


def build_message(sender: str, to: str, reply_to: str, subject: str, text: str, html: str | None,
                  invoice_id: str, in_reply_to: str | None = None, attachments=()) -> EmailMessage:
    domain = sender.rsplit("@", 1)[-1]
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Reply-To"] = reply_to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(idstring=f"ar-{invoice_id}-{secrets.token_hex(4)}", domain=domain)
    msg["X-AR-Invoice"] = invoice_id
    msg["Auto-Submitted"] = "auto-generated"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    for path in attachments:
        with open(path, "rb") as fh:
            msg.add_attachment(fh.read(), maintype="application", subtype="octet-stream",
                               filename=os.path.basename(path))
    return msg


class MemoryMailer:
    def __init__(self):
        self.sent: list[EmailMessage] = []

    def send(self, msg: EmailMessage) -> None:
        self.sent.append(msg)


class FolderMailer:
    """Writes each email to <folder>/<n>-<invoice>.eml: open them in any mail client."""

    def __init__(self, folder: str):
        os.makedirs(folder, exist_ok=True)
        self.folder = folder

    def send(self, msg: EmailMessage) -> None:
        count = len([f for f in os.listdir(self.folder) if f.endswith(".eml")])
        name = f"{count + 1:05d}-{msg['X-AR-Invoice']}.eml"
        with open(os.path.join(self.folder, name), "wb") as fh:
            fh.write(bytes(msg))


class SmtpMailer:
    def __init__(self, host: str, port: int = 587, username: str | None = None, password: str | None = None,
                 starttls: bool = True, timeout: float = 30.0):
        self.host, self.port, self.username, self.password = host, port, username, password
        self.starttls, self.timeout = starttls, timeout

    def send(self, msg: EmailMessage) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
            if self.starttls:
                smtp.starttls()
            if self.username:
                smtp.login(self.username, self.password or "")
            smtp.send_message(msg)
