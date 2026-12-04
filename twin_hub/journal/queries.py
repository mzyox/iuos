"""Consistent SQLite WAL read transactions, independent of adapter I/O."""

from contextlib import closing, contextmanager
import sqlite3

from twin_hub.common import timestamp


@contextmanager
def read_view(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        yield Queries(db)


class Queries:
    def __init__(self, db):
        self.db = db

    def uncovered(self, at, covered, serial=None):
        """Select by visibility and source watermark, then order by the v1 protocol key."""
        rows = []
        for source, stream, ack in self.db.execute("SELECT source,stream,acked FROM offsets"):
            mark = covered.get(source, {}).get(stream, 0)
            if ack > mark:
                rows.extend(self.db.execute("""SELECT occurred,stream,seq,id,route,delta FROM events
                    WHERE source=? AND stream=? AND seq>? AND at<=? AND delta IS NOT NULL
                    AND (? IS NULL OR rowid<=?)""", (source, stream, mark, at, serial, serial)))
        return sorted(rows)

    def after_frame(self, at, cut, serial, covered):
        rows = self.db.execute("""SELECT occurred,stream,seq,id,route,delta,source FROM events
            WHERE delta IS NOT NULL AND at BETWEEN ? AND ? AND (at>? OR rowid>?)
            ORDER BY occurred,stream,seq,id""", (cut, at, cut, serial))
        for *event, source in rows:
            if event[2] > covered.get(source, {}).get(event[1], 0):
                yield tuple(event)

    def gaps(self):
        rows = self.db.execute("SELECT * FROM data_gaps ORDER BY start,source,stream,lo")
        return [dict(source_id=s, stream_id=t, from_sequence_no=lo, to_sequence_no=hi,
                     start_at=timestamp(a), end_at=timestamp(b), snapshot_id=sid)
                for s, t, lo, hi, a, b, sid in rows]

    def extent(self):
        start, end = self.db.execute("SELECT MIN(at),MAX(at) FROM frames").fetchone()
        event = self.db.execute("SELECT MAX(at) FROM events").fetchone()[0]
        return start, max(end, event or end) if end is not None else None

    def timeline(self):
        start, end = self.extent()
        frames = self.db.execute("SELECT at,snapshot_id,state_sha256 FROM frames ORDER BY at,rowid")
        anchors = self.db.execute("SELECT id,at,kind,summary FROM anchors ORDER BY at,id")
        return dict(start_at=timestamp(start) if start is not None else None,
                    end_at=timestamp(end) if end is not None else None, data_gaps=self.gaps(),
                    keyframes=[dict(at=timestamp(t), snapshot_id=s, state_sha256=h) for t, s, h in frames],
                    anchors=[dict(event_id=i, at=timestamp(t), kind=k, summary=s) for i, t, k, s in anchors])
