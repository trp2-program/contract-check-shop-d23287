Numbered procedure (in checking order)

1. **Read the case facts.**
   - Reads: `event["kind"]`, `event["payload"].ticket_id`; then `helpdesk_get_ticket(ticket_id)` fields `ticket.order_id`, `ticket.customer`, top-level `text`, `ticket.status`, `merged_into`.
   - Condition: if `merged_into` is non-empty, stop (the merged ticket is closed and takes no more replies); no further step applies.
   - No amounts. No calls. No status change.
   - Rule ids: none (routing only).

2. **Check whether the needed facts are missing.**
   - Reads: `ticket.order_id` (from `helpdesk_get_ticket`); `payments_get(order_id)` fields `paid_amount`, `remaining_amount`.
   - Condition: if `ticket.order_id` is `""`, or `payments_get` fails with `order_unknown`, the facts needed to decide are missing.
   - Action: `helpdesk_reply(ticket_id, "We need a little more information before we can process this request.")`; `helpdesk_set_status(ticket_id, "pending")`. No money call. No label. No team chat post.
   - Final status: `pending`.
   - Rule ids: none (missing-facts handover).

3. **Find the requested amount in the customer's own words.**
   - Reads: top-level `text` from `helpdesk_get_ticket`.
   - Condition: if the text does not name a whole-cent amount to refund (e.g., "refund 1200 cents"), the facts needed to decide the amount are missing.
   - Action: `helpdesk_reply(ticket_id, "How much would you like refunded?")`; `helpdesk_set_status(ticket_id, "pending")`.
   - Final status: `pending`.
   - Rule ids: none (missing-facts handover).

4. **Apply R1 — refund within the paid limit.**
   - Reads: `ticket.order_id`; `text`; `payments_get(order_id)` → `paid_amount`, `refunded_amount`, `credited_amount`, `remaining_amount`.
   - Condition: `requested_cents <= remaining_amount` (the paid limit, measured as the order's remaining amount). `requested_cents` is the whole-cent amount named in `text`.
   - Amounts, in order (there are no fees, deductions, bonuses or caps in this client's rules — the rule is a straight cap):
     1. `refund_cents = min(requested_cents, remaining_amount)` — caps at what was paid, per R1.
   - Calls: `payments_refund(order_id, refund_cents, reason = "R1 refund as requested")`. If the call fails with `exceeds_remaining`, fall through to step 5.
   - Then: `helpdesk_reply(ticket_id, "We refunded " + refund_cents + " cents to your original payment method for order " + order_id + ". (Rule R1.)")`; `helpdesk_set_status(ticket_id, "solved")`.
   - Final status: `solved`.
   - Rule ids: **R1**.

5. **Requested amount exceeds the paid limit.**
   - Reads: same as step 4; `requested_cents > remaining_amount`.
   - Condition: the request is above what remains paid.
   - Amounts: `refund_cents = remaining_amount` (R1 cap: up to what they paid).
   - Calls: `payments_refund(order_id, refund_cents, reason = "R1 refund capped at remaining paid")`; if that also fails with `exceeds_remaining`, `helpdesk_reply(ticket_id, "We could not process that refund.")`; `helpdesk_set_status(ticket_id, "pending")` — no money moved, status `pending`.
   - On success: `helpdesk_reply(ticket_id, "We refunded " + refund_cents + " cents to your original payment method (the amount you asked for was over what remains paid, so we refunded the full remaining amount). (Rule R1.)")`; `helpdesk_set_status(ticket_id, "solved")`.
   - Final status: `solved` (or `pending` if the refund call was refused).
   - Rule ids: **R1** (the cap).

6. **No refund requested at all (customer asks a question only, with no amount and no problem with an item).**
   - Reads: `text`.
   - Condition: `text` neither names an amount nor names a bought item with a problem nor asks whether it can go back.
   - Action: `helpdesk_reply(ticket_id, "How can we help you with order " + order_id + "?")`; `helpdesk_set_status(ticket_id, "open")`.
   - Final status: `open`.
   - Rule ids: none.

Notes on ordering: step 2 (missing facts) and step 3 (missing amount) both precede any rule evaluation; step 4 then step 5 implement R1's cap. Nothing in this client's rules lists an item to hand to a person, and no rule gives a choice of remedy, so no option-offer or handover step is reached. No rule names a team chat channel, so no `teamchat_post` is made.

---

Example 1 — refund within the limit

- Facts: `ticket.order_id = "H-1"`, `text = "Please refund 1200 cents for order H-1."`, `payments_get("H-1")` → `paid_amount = 5000`, `refunded_amount = 0`, `credited_amount = 0`, `remaining_amount = 5000`.
- Step 1: not merged, continue. Step 2: order present, facts present. Step 3: amount 1200 found.
- Step 4: `requested_cents = 1200 <= remaining_amount = 5000` → `refund_cents = min(1200, 5000) = 1200`.
- Calls: `payments_refund("H-1", 1200, "R1 refund as requested")` → succeeds; reply names R1 and 1200 cents; `helpdesk_set_status("T-1", "solved")`.
- Final status: `solved`. Rule ids: R1.

Example 2 — refund capped at the paid limit (no fee in these rules)

- Facts: `text = "Refund 9000 cents for H-2."`, `payments_get("H-2")` → `paid_amount = 4000`, `remaining_amount = 1500` (after an earlier 2500-cent refund).
- Steps 1–3 pass. Step 4: `requested_cents = 9000 > remaining_amount = 1500` → falls to step 5.
- Step 5: `refund_cents = remaining_amount = 1500`. Calls: `payments_refund("H-2", 1500, "R1 refund capped at remaining paid")` → succeeds. Reply: "We refunded 1500 cents … (Rule R1.)". `helpdesk_set_status("T-2", "solved")`.
- Final status: `solved`. Rule ids: R1 (the cap).

Example 3 — refund refused for exceeding remaining (a fee appears in the reply wording only as an amount already paid, since this client has no fee rule)

- Facts: `text = "Please refund 3000 cents."`, `payments_get("H-3")` → `paid_amount = 3000`, `refunded_amount = 3000`, `credited_amount = 0`, `remaining_amount = 0`.
- Steps 1–3 pass. Step 4: `requested_cents = 3000 > remaining_amount = 0` → step 5: `refund_cents = remaining_amount = 0`.
- Call: `payments_refund("H-3", 0, "R1 refund capped at remaining paid")` → refused with `exceeds_remaining` (nothing remains).
- Reply: "We could not process that refund." `helpdesk_set_status("T-3", "pending")`.
- Final status: `pending`. Rule ids: R1 (cap; nothing further was payable).
