"""Build a Collector from a JSON config file. Secrets come only from environment variables."""
import json
import os

from .collector import Collector
from .mailer import FolderMailer, SmtpMailer
from .policy import Policy
from .providers import StablepayUSDC, StripeCheckout
from .store import Store

KNOWN = {"database", "company", "from_email", "public_url", "host", "port", "policy_file", "mail", "ai",
         "stripe", "stablepay", "dunning_interval_minutes"}


class ConfigError(ValueError):
    pass


def _env(name: str, required: bool = True) -> str | None:
    value = os.environ.get(name)
    if required and not value:
        raise ConfigError(f"Environment variable {name} is not set")
    return value


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    unknown = set(cfg) - KNOWN
    if unknown:
        raise ConfigError(f"Unknown config keys: {', '.join(sorted(unknown))}")
    for key in ("company", "from_email", "public_url"):
        if not cfg.get(key):
            raise ConfigError(f"Config needs {key}")
    base = os.path.dirname(os.path.abspath(path))
    if cfg.get("policy_file"):
        with open(os.path.join(base, cfg["policy_file"]), encoding="utf-8") as fh:
            cfg["policy"] = Policy.from_dict(json.load(fh))
    else:
        cfg["policy"] = Policy()
    return cfg


def build(cfg: dict) -> Collector:
    mail = cfg.get("mail") or {"mode": "folder", "folder": "outbox"}
    if mail["mode"] == "smtp":
        mailer = SmtpMailer(mail["host"], int(mail.get("port", 587)), mail.get("username"),
                            _env(mail["password_env"]) if mail.get("password_env") else None,
                            bool(mail.get("starttls", True)))
    elif mail["mode"] == "folder":
        mailer = FolderMailer(mail.get("folder", "outbox"))
    else:
        raise ConfigError("mail.mode is smtp or folder")

    ai_cfg = cfg.get("ai") or {"engine": "rules"}
    if ai_cfg.get("engine") == "claude":
        from .ai import ClaudeAI
        ai = ClaudeAI(model=ai_cfg.get("model", "claude-opus-5-5"),
                      triage_effort=ai_cfg.get("triage_effort", "medium"),
                      draft_effort=ai_cfg.get("draft_effort", "high"))
    elif ai_cfg.get("engine") == "rules":
        from .ai import RulesAI
        ai = RulesAI()
    else:
        raise ConfigError("ai.engine is claude or rules")

    card = usdc = None
    if cfg.get("stripe"):
        s = cfg["stripe"]
        card = StripeCheckout(_env(s.get("secret_key_env", "STRIPE_SECRET_KEY")),
                              _env(s.get("webhook_secret_env", "STRIPE_WEBHOOK_SECRET")),
                              s["success_url"], s["cancel_url"])
    if cfg.get("stablepay"):
        s = cfg["stablepay"]
        usdc = StablepayUSDC(s["base_url"], _env(s.get("api_key_env", "STABLEPAY_API_KEY")),
                             _env(s.get("webhook_secret_env", "STABLEPAY_WEBHOOK_SECRET")),
                             int(s["chain_id"]), s.get("token", "USDC"), tuple(s.get("currencies", ["USD"])))
    return Collector(Store(cfg.get("database", "arcollect.db")), mailer, _env("ARCOLLECT_LINK_SECRET"),
                     cfg["company"], cfg["from_email"], cfg["public_url"], cfg["policy"], ai, card, usdc)
