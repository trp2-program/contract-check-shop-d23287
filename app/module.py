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


def _refund_action(order_id, refund_cents, reason):
    refund = Action(
        tool="payments_refund",
        args={
            "order_id": order_id,
            "amount": refund_cents,
            "reason": reason,
        },
        key=["refund", order_id, str(refund_cents)],
        else_on=["exceeds_remaining"],
        else_actions=[
            Action(
                tool="helpdesk_reply",
                args={
                    "ticket_id": None,
                    "text": "We could not process that refund.",
                },
                key=["reply-refused", order_id, str(refund_cents)],
            ),
        ],
    )
    return refund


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

    requested = _requested_cents(text)
    remaining = payments.get("remaining_amount", 0)

    # Step 3: no amount named — but check step 6 condition first
    # Step 6: question only, no amount, no item problem, no "can it go back"
    asks_return = bool(re.search(r"\b(can|could|may)\b.*\bgo back|return|send back", text, re.IGNORECASE))
    names_item_with_problem = bool(
        re.search(r"\b(broken|defective|damaged|faulty|wrong|missing|stopped)\b", text, re.IGNORECASE)
    )

    if requested is None:
        if asks_return or names_item_with_problem:
            # Customer asks about returning or reports a problem but named no amount.
            # Step 3: amount needed.
            return Decision(
                actions=[
                    _reply(ticket_id, "How much would you like refunded?", []),
                    _status(ticket_id, "pending"),
                ],
                summary="asked for amount",
                clauses=[],
            )
        # Step 6: question only
        return Decision(
            actions=[
                _reply(ticket_id, f"How can we help you with order {order_id}?", []),
                _status(ticket_id, "open"),
            ],
            summary="question only",
            clauses=[],
        )

    # Step 4/5: apply R1 cap
    refund_cents = min(requested, remaining)
    capped = requested > remaining

    if refund_cents == 0 and capped:
        # Step 5 refused path: nothing remains
        return Decision(
            actions=[
                _reply(ticket_id, "We could not process that refund.", []),
                _status(ticket_id, "pending"),
            ],
            summary="refund refused; nothing remains",
            clauses=["R1"],
        )

    if not capped:
        reason = "R1 refund as requested"
        reply_text = (
            f"We refunded {refund_cents} cents to your original payment method "
            f"for order {order_id}. (Rule R1.)"
        )
    else:
        reason = "R1 refund capped at remaining paid"
        reply_text = (
            f"We refunded {refund_cents} cents to your original payment method "
            f"(the amount you asked for was over what remains paid, so we refunded "
            f"the full remaining amount). (Rule R1.)"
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
                    "text": "We could not process that refund.",
                },
                key=["reply", ticket_id, "refund-refused"],
            ),
            _status(ticket_id, "pending"),
        ],
    )

    return Decision(
        actions=[
            refund,
            Action(
                tool="helpdesk_reply",
                args={"ticket_id": ticket_id, "text": reply_text},
                key=["reply", ticket_id, f"refund-{refund_cents}"],
            ),
            _status(ticket_id, "solved"),
        ],
        summary=f"refunded {refund_cents} cents",
        clauses=["R1"],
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
