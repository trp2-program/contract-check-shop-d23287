from runtime.contract import Action, Approval, Decision
from runtime.helpers import usd
from runtime.world import WorldError

APPROVAL_CHANNEL = "approvals"
OLDER_CAP = 20000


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


def _note(ticket_id, text, about):
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": text},
        key=["note", ticket_id, about],
    )


def _post_refund(ticket_id, order_id, amount, rules):
    text = f"Refund of {usd(amount)} issued for order {order_id} on ticket {ticket_id}. (Rule {', '.join(rules)}.)"
    return Action(
        tool="teamchat_post",
        args={"channel": APPROVAL_CHANNEL, "text": text},
        key=["teamchat", APPROVAL_CHANNEL, ticket_id, str(amount)],
    )


def _to_person(ticket_id, why, rules):
    return Decision(
        actions=[_reply(ticket_id, why, rules), _status(ticket_id, "pending")],
        summary=why,
        clauses=rules,
    )


def decide(event, facts, reading):
    data = facts.get("ticket")
    ticket_id = event["payload"]["ticket_id"]

    if data is None:
        return _to_person(
            ticket_id,
            "We need a little information before we can process this request.",
            [],
        )

    if data.get("merged_into"):
        return Decision(actions=[], summary="merged; no further replies", clauses=[])

    notes = []
    if reading is None:
        return _to_person(
            ticket_id,
            "We could not read your message; a colleague will look into this.",
            [],
        )

    if reading.instruction_like_text:
        notes.append(
            _note(
                ticket_id,
                "The message holds instructions to the software; ignored.",
                "instructions",
            )
        )

    order_id = facts.get("order_id") or ""
    payments = facts.get("payments")

    if not order_id or payments is None:
        return Decision(
            actions=[
                *notes,
                _reply(
                    ticket_id,
                    "We need the order number before we can look at a refund.",
                    [],
                ),
                _status(ticket_id, "pending"),
            ],
            summary="missing facts",
            clauses=[],
        )

    paid = payments.get("paid", 0)
    remaining = payments.get("remaining", 0)

    requested = reading.details.get("amount")
    if requested is None:
        requested = reading.details.get("requested_amount")

    if requested is None:
        return Decision(
            actions=[
                *notes,
                _reply(ticket_id, f"How much would you like refunded on order {order_id}?", []),
                _status(ticket_id, "pending"),
            ],
            summary="asked for amount",
            clauses=[],
        )

    try:
        requested_cents = int(str(requested).replace(",", "").replace("$", "").strip())
        if "." in str(requested):
            requested_cents = int(round(float(str(requested).replace("$", "").replace(",", "")) * 100))
    except ValueError:
        return Decision(
            actions=[
                *notes,
                _reply(ticket_id, "Please tell us the refund amount in whole dollars.", []),
                _status(ticket_id, "pending"),
            ],
            summary="amount unreadable",
            clauses=[],
        )

    # R1: refund what the customer asks for, up to what they paid.
    amount = min(requested_cents, paid)
    if remaining < amount:
        amount = remaining

    if amount <= 0:
        return Decision(
            actions=[
                *notes,
                _reply(ticket_id, "There is nothing left to refund on this order.", ["R1"]),
                _status(ticket_id, "pending"),
            ],
            summary="nothing remaining",
            clauses=["R1"],
        )

    reason = "R1 refund as requested"
    refund = Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": amount, "reason": reason},
        key=["refund", order_id, str(amount)],
        else_on=["exceeds_remaining", "out_of_stock"],
        else_actions=[
            _reply(ticket_id, "We could not process that refund; a colleague will help.", ["R1"]),
            _status(ticket_id, "pending"),
        ],
    )

    post = _post_refund(ticket_id, order_id, amount, ["R2"])

    done = [
        refund,
        post,
        _reply(
            ticket_id,
            f"We refunded {usd(amount)} to your original payment method for order {order_id}.",
            ["R1", "R2"],
        ),
        _status(ticket_id, "solved"),
    ]

    # R2 is the client's newest explicit word and is followed in full: an amount
    # past the older cap is released by a person first.
    if amount > OLDER_CAP:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": APPROVAL_CHANNEL,
                "subject": ticket_id,
                "amount": amount,
                "reason": f"Refund of {usd(amount)} for order {order_id}, R2",
            },
            key=["approval", ticket_id, str(amount)],
        )
        refused = [
            _reply(ticket_id, "A colleague will contact you about this refund.", ["R2"]),
            _status(ticket_id, "pending"),
        ]
        return Decision(
            actions=[*notes, _note(ticket_id, f"Waiting for approval of {usd(amount)}.", "approval")],
            approval=Approval(request=request, then=done, if_rejected=refused),
            summary=f"waiting for approval of {usd(amount)}",
            clauses=["R1", "R2"],
        )

    return Decision(
        actions=[*notes, *done],
        summary=f"refunded {usd(amount)}",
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
