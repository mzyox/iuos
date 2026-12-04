"""Recompute signed stock movements in second order, receipts before issues."""


def ledger(item, timeline, cutoff, violations):
    events = []
    balance = minimum = opening = arrivals = consumed = 0
    historical = expected = 0
    for time_s, rank, delta, event_id, document, state in sorted(timeline, key=lambda e: (e[0], e[1], e[3])):
        balance += delta
        minimum = min(minimum, balance)
        event = {"time_s": time_s, "id": event_id, "quantity": abs(delta), "balance": balance}
        if rank == 0:
            event.update(kind="arrival", source_doc=document)
            if time_s == 0:
                opening += delta
            else:
                arrivals += delta
            if time_s > cutoff:
                expected += delta
        else:
            event.update(kind="consumption", order_id=document, execution_state=state)
            consumed -= delta
            if state in ("completed", "running"):
                historical -= delta
            if balance < 0:
                violations.append(f"material {item} shortage at {time_s}s for {event_id}: balance {balance}")
        events.append(event)
    return dict(opening_balance=opening, total_arrivals=arrivals, total_consumed=consumed,
                historical_issued=historical, expected_arrivals=expected, pending_demand=consumed - historical,
                available_for_pending=opening + arrivals - expected - historical,
                min_balance=minimum, closing_balance=balance, events=events)
