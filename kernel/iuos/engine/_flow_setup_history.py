"""Use recorded line settings when quarantined work is omitted from a dispatch."""

def history_state(line, before, after, previous, end):
    events = line.get("isolated_setup_history", ())
    actuals = {uid: start for start, _, uid, _, _ in events}
    if not events or before is not None and before not in actuals:
        return previous, end, None
    relevant = [e for e in events if after not in actuals or e[1] <= actuals[after]]
    if not relevant:
        return previous, end, None
    _, ended, _, setting, _ = relevant[-1]
    # Count the contiguous suffix of the setting left on this physical line.
    streak = 0
    for row in reversed(relevant):
        if row[3] != setting:
            break
        streak += 1
    return setting, ended, streak
