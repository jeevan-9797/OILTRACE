"""Isolated in-memory Supabase adapter for tests and explicit local demonstrations."""

from datetime import datetime, timezone
from unittest.mock import MagicMock
import uuid

from postgrest.exceptions import APIError


def _missing_batch_rpc() -> APIError:
    return APIError({
        "code": "PGRST202",
        "message": "Could not find the function public.persist_spill_detection_batch"
                   "(p_ai_rows, p_spill_rows) in the schema cache",
    })


class _StatefulQuery:
    def __init__(self, store, table_name: str):
        self._store = store
        self._table = table_name
        self._op = "select"
        self._filters = []
        self._in_filters = []
        self._order = []
        self._limit = None
        self._range = None
        self._payload = None
        self._on_conflict = None

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(self, payload, on_conflict=None):
        self._op = "upsert"
        self._payload = payload
        self._on_conflict = on_conflict
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def gte(self, col, val):
        self._filters.append(("gte", col, val))
        return self

    def lte(self, col, val):
        self._filters.append(("lte", col, val))
        return self

    def in_(self, col, vals):
        self._in_filters.append((col, set(vals)))
        return self

    def order(self, col, desc=False):
        self._order.append((col, desc))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def execute(self):
        if self._table in self._store.fail_on_op and self._op == self._store.fail_on_op[self._table]:
            raise RuntimeError(f"Simulated DB {self._op} failure on {self._table}")

        rows = self._store.tables[self._table]

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted = []
            for item in items:
                rec = dict(item)
                if self._table in ("satellite_images", "ai_detections", "spills") and "id" not in rec:
                    rec["id"] = str(uuid.uuid4())
                elif self._table in ("vessel_positions", "spill_drift_points", "attribution_scores", "weather_ocean_data") and "id" not in rec:
                    self._store._seq[self._table] += 1
                    rec["id"] = self._store._seq[self._table]
                if self._table in ("satellite_images", "ai_detections", "spills", "attribution_scores") and "created_at" not in rec:
                    rec["created_at"] = datetime.now(timezone.utc).isoformat()
                rows.append(rec)
                inserted.append(dict(rec))
            return MagicMock(data=inserted)

        if self._op == "upsert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            upserted = []
            for item in items:
                rec = dict(item)
                if self._table == "attribution_scores":
                    rows[:] = [
                        r for r in rows
                        if not (r.get("spill_id") == rec.get("spill_id") and str(r.get("mmsi")) == str(rec.get("mmsi")))
                    ]
                if "id" not in rec:
                    self._store._seq[self._table] += 1
                    rec["id"] = self._store._seq[self._table]
                rows.append(rec)
                upserted.append(dict(rec))
            return MagicMock(data=upserted)

        if self._op == "delete":
            kept = []
            deleted = []
            for r in rows:
                if self._matches(r):
                    deleted.append(r)
                else:
                    kept.append(r)
            self._store.tables[self._table] = kept
            return MagicMock(data=deleted)

        # select
        matched = [dict(r) for r in rows if self._matches(r)]
        for col, desc in reversed(self._order):
            def _sort_key(r, c=col):
                v = r.get(c)
                if v is None:
                    return (2, 0, "")
                if isinstance(v, (int, float)):
                    return (0, float(v), "")
                return (1, 0, str(v))
            matched.sort(key=_sort_key, reverse=desc)
        if self._range is not None:
            s, e = self._range
            matched = matched[s : e + 1]
        elif self._limit is not None:
            matched = matched[: self._limit]
        return MagicMock(data=matched)

    def _matches(self, row: dict) -> bool:
        for op, col, val in self._filters:
            rv = row.get(col)
            if op == "eq" and str(rv) != str(val):
                return False
            if op == "gte" and (rv is None or str(rv) < str(val)):
                return False
            if op == "lte" and (rv is None or str(rv) > str(val)):
                return False
        for col, vals in self._in_filters:
            if row.get(col) not in vals:
                return False
        return True


class InMemorySupabaseStore:
    def rpc(self, name, params):
        raise _missing_batch_rpc()

    def __init__(self):
        self.tables = {
            "satellite_images": [],
            "ai_detections": [],
            "spills": [],
            "vessels": [],
            "vessel_positions": [],
            "spill_drift_points": [],
            "attribution_scores": [],
            "weather_ocean_data": [],
        }
        self._seq = {k: 0 for k in self.tables}
        self.fail_on_op = {}

    def table(self, name: str):
        return _StatefulQuery(self, name)
