"""Collections policy: when to remind, what the AI may do alone, and what it may never say.

Everything here is a plain JSON file that finance owns. Unknown keys are an
error, so a typo never silently turns a safety rule off.
"""
from dataclasses import dataclass, field

from .templates import TEMPLATES

INTENTS = ("payment_claimed", "promise_to_pay", "dispute", "request_info", "payment_plan_request",
           "out_of_office", "wrong_contact", "unsubscribe", "other")

DEFAULT_SCHEDULE = (
    {"day": -3, "template": "upcoming"},
    {"day": 1, "template": "overdue_1"},
    {"day": 7, "template": "overdue_2"},
    {"day": 14, "template": "firm"},
    {"day": 30, "template": "final"},
)

# Words an AI-written email must never contain. Humans may still use them in
# templates they write and approve; the model may not improvise them.
DEFAULT_FORBIDDEN = (
    "lawsuit", "sue you", "legal action", "court", "attorney", "lawyer", "bailiff",
    "credit report", "credit score", "collection agency", "debt collector", "police",
    "criminal", "arrest", "fraud",
)


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Policy:
    schedule: tuple = DEFAULT_SCHEDULE
    min_days_between_messages: int = 3
    send_weekdays: tuple = (0, 1, 2, 3, 4)       # Monday = 0, in the customer's local time
    send_hours: tuple = (8, 18)                  # [start, end) local hour
    escalate_after_days: int = 45                # days overdue after the last step -> human
    promise_grace_days: int = 2
    max_promise_days: int = 30                   # promises further out go to a human
    payment_claim_pause_days: int = 5
    ooo_max_pause_days: int = 14
    review_pause_days: int = 3                   # pause chasing while a person answers the customer
    auto_send_intents: tuple = ("promise_to_pay", "payment_claimed", "request_info", "out_of_office")
    auto_send_dispute_replies: bool = False
    max_concession_pct: int = 10                 # the AI may propose credits up to this, a human approves
    max_installments: int = 3
    min_first_installment_pct: int = 30
    pay_link_ttl_days: int = 45
    usdc_currencies: tuple = ("USD",)            # invoice currencies payable 1:1 in USDC
    forbidden_phrases: tuple = DEFAULT_FORBIDDEN
    max_reply_chars: int = 2500
    extra: dict = field(default_factory=dict, compare=False)

    @classmethod
    def from_dict(cls, data: dict | None) -> "Policy":
        data = dict(data or {})
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}
        unknown = set(data) - known
        if unknown:
            raise PolicyError(f"Unknown policy keys: {', '.join(sorted(unknown))}")
        for key in ("schedule", "send_weekdays", "send_hours", "auto_send_intents",
                    "usdc_currencies", "forbidden_phrases"):
            if key in data:
                if not isinstance(data[key], (list, tuple)):
                    raise PolicyError(f"{key} must be a list")
                data[key] = tuple(data[key])
        policy = cls(**data)
        policy.validate()
        return policy

    def validate(self) -> None:
        if not self.schedule:
            raise PolicyError("schedule needs at least one step")
        days = []
        for step in self.schedule:
            if not isinstance(step, dict) or set(step) != {"day", "template"}:
                raise PolicyError("Each schedule step is {\"day\": int, \"template\": name}")
            if not isinstance(step["day"], int) or isinstance(step["day"], bool):
                raise PolicyError("schedule day must be an integer")
            if step["template"] not in TEMPLATES:
                raise PolicyError(f"Unknown template {step['template']!r}; known: {', '.join(TEMPLATES)}")
            days.append(step["day"])
        if days != sorted(days) or len(set(days)) != len(days):
            raise PolicyError("schedule days must be strictly increasing")
        if not (len(self.send_hours) == 2 and 0 <= self.send_hours[0] < self.send_hours[1] <= 24):
            raise PolicyError("send_hours is [start, end) with 0 <= start < end <= 24")
        if not self.send_weekdays or any(d not in range(7) for d in self.send_weekdays):
            raise PolicyError("send_weekdays are 0 (Monday) .. 6 (Sunday)")
        for name in ("min_days_between_messages", "escalate_after_days", "promise_grace_days",
                     "max_promise_days", "payment_claim_pause_days", "ooo_max_pause_days", "review_pause_days",
                     "pay_link_ttl_days", "max_installments", "max_reply_chars"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise PolicyError(f"{name} must be a non-negative integer")
        if not 0 <= self.max_concession_pct <= 100 or not 0 < self.min_first_installment_pct <= 100:
            raise PolicyError("percentages must be within 0..100")
        bad = set(self.auto_send_intents) - set(INTENTS)
        if bad:
            raise PolicyError(f"Unknown intents in auto_send_intents: {', '.join(sorted(bad))}")
        if "dispute" in self.auto_send_intents:
            raise PolicyError("Use auto_send_dispute_replies to auto-send dispute answers")
        if self.pay_link_ttl_days < 1:
            raise PolicyError("pay_link_ttl_days must be at least 1")
