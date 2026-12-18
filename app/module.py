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


def _post_refund(ticket_id, order_id, amount, rules):
    text = f"Refund of {usd(amount)} issued for order {order_id} on ticket {ticket_id}. (Rule {', '.join(rules)}.)"
    return Action(
        tool="teamchat_post",
        args={"channel": "approvals", "text": text},
        key=["teamchat", "approvals", ticket_id, str(amount)],
    )


def _requested_cents(text):
    if not text:
        return None
    m = re.search(r"\$?\s*([\d,]+(?:\.\d{1,2})?)\s*(?:dollars|usd)?", text, re.IGNORECASE)
    m2 = re.search(r"(\d+)\s*cents?\b", text, re.IGNORECASE)
    if m2:
        return int(m2.group(1))
    if m:
        raw = m.group(1).replace(",", "")
        try:
            if "." in raw:
                return int(round(float(raw) * 100))
            val = int(raw)
            return val * 100
        except ValueError:
            return None
    return None


def decide(event, facts, reading):
    data = facts.get("ticket")
    ticket_id = event["payload"]["ticket_id"]

    if data is None:
        return Decision(
            actions=[
                Action(
                    tool="helpdesk_reply",
                    args={
                        "ticket_id": ticket_id,
                        "text": "We need a little information before we can process this request.",
                    },
                    key=["reply", ticket_id, "missing-info"],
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

    requested = _requested_cents(text)
    remaining = payments.get("remaining", 0)

    asks_return = bool(re.search(r"\b(can|could|may)\b.*\b(go back|return|send back)", text, re.IGNORECASE))
    names_item_with_problem = bool(
        re.search(r"\b(broken|defective|damaged|faulty|wrong|missing|stopped)\b", text, re.IGNORECASE)
    )

    if requested is None:
        if asks_return or names_item_with_problem:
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

    # R1: refund the requested amount, capped at paid (remaining on the line).
    capped_amount = min(requested, remaining)
    capped = requested > remaining

    if capped_amount == 0 and capped:
        return Decision(
            actions=[
                _reply(ticket_id, "We could not process that refund.", ["R1"]),
                _status(ticket_id, "pending"),
            ],
            summary="refund refused; nothing remains",
            clauses=["R1"],
        )

    reason = "R1 refund as requested" if not capped else "R1 refund capped at remaining paid"

    # R2 (newer words): post every refund in #approvals; newer words win and
    # give more than the older cap, so the post stands in full.
    post = _post_refund(ticket_id, order_id, capped_amount, ["R2"])

    refund = Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": capped_amount, "reason": reason},
        key=["refund", order_id, str(capped_amount)],
        else_on=["exceeds_remaining"],
        else_actions=[
            Action(
                tool="helpdesk_reply",
                args={
                    "ticket_id": ticket_id,
                    "text": "We could not process that refund.",
                },
                key=["reply", ticket_id, "refund-refused"],
            ),
            _status(ticket_id, "pending"),
        ],
    )

    if not capped:
        reply_text = (
            f"We refunded {usd(capped_amount)} to your original payment method "
            f"for order {order_id}, and posted it in #approvals."
        )
    else:
        reply_text = (
            f"We refunded the full remaining amount of {usd(capped_amount)} on order {order_id} "
            f"(you asked for more than remains paid), and posted it in #approvals."
        )

    return Decision(
        actions=[
            refund,
            post,
            Action(
                tool="helpdesk_reply",
                args={"ticket_id": ticket_id, "text": reply_text},
                key=["reply", ticket_id, f"refund-{capped_amount}"],
            ),
            _status(ticket_id, "solved"),
        ],
        summary=f"refunded {usd(capped_amount)} and posted in #approvals",
        clauses=["R1", "R2"],
    )


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return Decision(
        actions=[
            Action(
                tool="helpdesk_reply",
                args={
                    "ticket_id": ticket_id,
                    "text": "We need a little information before we can process this request.",
                },
                key=["reply", ticket_id, "error"],
            ),
            _status(ticket_id, "pending"),
        ],
        summary=f"error: {message}",
        clauses=[],
    )
