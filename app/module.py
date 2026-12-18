import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import usd
from runtime.world import WorldError


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return None
    return ticket.get("text") or None


def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    try:
        data = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return {"ticket": None, "order_id": "", "payments": None}

    ticket = data.get("ticket") or {}
    order_id = ticket.get("order_id") or ""

    payments = None
    if order_id:
        try:
            payments = read("payments_get", order_id=order_id)
        except WorldError:
            payments = None

    return {
        "ticket": data,
        "order_id": order_id,
        "payments": payments,
    }


def _reply(ticket_id, text, rules):
    suffix = f" (Rule {', '.join(rules)}.)" if rules else ""
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text}{suffix}"},
        key=["reply", ticket_id, text],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _requested_cents(text):
    if not text:
        return None
    m = re.search(r"(\d+)\s*cents?\b", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def _asks_to_return_or_reports_problem(text):
    """A message about a bought item going back, or a problem with it, is a case for the rules."""
    if not text:
        return False
    return bool(
        re.search(
            r"\b(refund|return|send back|sent back|exchange|replacement|replace|credit|"
            r"broken|stopped working|stopped|defective|faulty|damaged|wrong|missing|"
            r"not working|doesn'?t work|does not work|unused)\b",
            text,
            re.IGNORECASE,
        )
    )


def _looks_informational(text):
    """True when the message reads as a plain question with no amount asked for."""
    if not text:
        return True
    return bool(
        re.search(
            r"\b(where|when|how|why|what|which|who|can|could|may|would|is|are|do|does|did)\b",
            text,
            re.IGNORECASE,
        )
    )


def decide(event, facts, reading):
    data = facts.get("ticket")
    ticket_id = event["payload"]["ticket_id"]

    if data is None:
        return Decision(
            actions=[
                _reply(
                    ticket_id,
                    "We need a little more information before we can process this request.",
                    [],
                ),
                _status(ticket_id, "pending"),
            ],
            summary="ticket not found",
            clauses=[],
        )

    if data.get("merged_into"):
        return Decision(actions=[], summary="merged; no further replies", clauses=[])

    order_id = facts.get("order_id") or ""
    payments = facts.get("payments")
    text = data.get("text") or ""

    # Step 2: missing facts
    if not order_id or payments is None:
        return Decision(
            actions=[
                _reply(
                    ticket_id,
                    "We need a little more information before we can process this request.",
                    [],
                ),
                _status(ticket_id, "pending"),
            ],
            summary="missing facts",
            clauses=[],
        )

    remaining = payments.get("remaining_amount", 0)
    requested = _requested_cents(text)

    # Step 6: a plain question with no amount and no item problem is not a refund case.
    # Anything that names an item going back, or a problem with it, is a case for R1.
    if requested is None:
        if _asks_to_return_or_reports_problem(text) or not _looks_informational(text):
            return Decision(
                actions=[
                    _reply(ticket_id, "How much would you like refunded?", []),
                    _status(ticket_id, "pending"),
                ],
                summary="asked for amount",
                clauses=[],
            )
        return Decision(
            actions=[
                _reply(ticket_id, f"How can we help you with order {order_id}?", []),
                _status(ticket_id, "open"),
            ],
            summary="question only",
            clauses=[],
        )

    # Step 4/5: apply R1 cap — the rule is a straight cap at remaining paid.
    refund_cents = min(requested, remaining)
    capped = requested > remaining

    if capped:
        reason = "R1 refund capped at remaining paid"
        reply_text = (
            f"We refunded {usd(refund_cents)} to your original payment method "
            f"(the amount you asked for was over what remains paid, so we refunded "
            f"the full remaining amount)."
        )
    else:
        reason = "R1 refund as requested"
        reply_text = (
            f"We refunded {usd(refund_cents)} to your original payment method "
            f"for order {order_id}."
        )

    # Nothing remains payable: report what is left and leave the case open for a person.
    if refund_cents <= 0:
        return Decision(
            actions=[
                _reply(
                    ticket_id,
                    f"Nothing remains to refund on order {order_id}, so we refunded {usd(0)}. "
                    f"A colleague will review your request.",
                    ["R1"],
                ),
                _status(ticket_id, "pending"),
            ],
            summary="refund refused; nothing remains",
            clauses=["R1"],
        )

    refund = Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": refund_cents, "reason": reason},
        key=["refund", order_id, str(refund_cents)],
        else_on=["exceeds_remaining"],
        else_actions=[
            Action(
                tool="helpdesk_reply",
                args={
                    "ticket_id": ticket_id,
                    "text": "We could not process that refund. (Rule R1.)",
                },
                key=["reply", ticket_id, "refund-refused"],
            ),
            _status(ticket_id, "pending"),
        ],
    )

    return Decision(
        actions=[
            refund,
            _reply(ticket_id, reply_text, ["R1"]),
            _status(ticket_id, "solved"),
        ],
        summary=f"refunded {usd(refund_cents)}",
        clauses=["R1"],
    )


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return Decision(
        actions=[
            _reply(
                ticket_id,
                "We need a little more information before we can process this request.",
                [],
            ),
            _status(ticket_id, "pending"),
        ],
        summary=f"error: {message}",
        clauses=[],
    )
