"""Parse a customer's reply (raw RFC 822 bytes) into what the triage needs.

Only the new text is kept: quoted history is cut so the AI reads what the
customer wrote now, not our own reminder quoted back at us.
"""
import re
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

MAX_TEXT = 8000

_QUOTE_MARKERS = (
    re.compile(r"^\s*On .{0,200}wrote:\s*$", re.I),
    re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}", re.I),
    re.compile(r"^\s*From:\s.+", re.I),
    re.compile(r"^\s*_{10,}\s*$"),
)


class _TextFromHtml(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self._skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextFromHtml()
    parser.feed(html)
    return re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts)).strip()


def strip_quoted(text: str) -> str:
    kept = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if any(p.match(line) for p in _QUOTE_MARKERS):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip()


@dataclass
class InboundEmail:
    sender: str
    sender_name: str
    recipients: list
    subject: str
    message_id: str | None
    in_reply_to: list = field(default_factory=list)
    text: str = ""
    auto_reply: bool = False
    attachments: list = field(default_factory=list)

    @property
    def sender_domain(self) -> str:
        return self.sender.rsplit("@", 1)[-1].lower() if "@" in self.sender else ""


def parse(raw: bytes) -> InboundEmail:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    name, sender = parseaddr(str(msg.get("From", "")))
    recipients = [addr.lower() for _, addr in getaddresses(
        [str(v) for v in (msg.get_all("To", []) + msg.get_all("Cc", []) + msg.get_all("Delivered-To", []))])
        if addr]
    refs = " ".join(str(msg.get(h, "")) for h in ("In-Reply-To", "References"))
    in_reply_to = re.findall(r"<[^<>\s]+>", refs)

    body = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        content = body.get_content()
        text = html_to_text(content) if body.get_content_type() == "text/html" else content
    attachments = [part.get_filename() for part in msg.iter_attachments() if part.get_filename()]

    auto_submitted = str(msg.get("Auto-Submitted", "no")).lower()
    precedence = str(msg.get("Precedence", "")).lower()
    auto_reply = (auto_submitted not in ("", "no") or precedence in ("auto_reply", "bulk", "junk")
                  or "X-Autoreply" in msg or "X-Autorespond" in msg)

    return InboundEmail(
        sender=sender.lower(), sender_name=name, recipients=recipients,
        subject=str(msg.get("Subject", ""))[:300], message_id=str(msg.get("Message-ID", "")).strip() or None,
        in_reply_to=in_reply_to, text=strip_quoted(text)[:MAX_TEXT], auto_reply=auto_reply,
        attachments=attachments,
    )
