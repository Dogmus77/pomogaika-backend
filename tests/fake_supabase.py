"""
In-memory stand-in for the supabase-py client: the subset of the PostgREST query
builder that prices.py, price_alerts.py, push_notifications.py and usage.py use.

Semantics follow PostgREST: NULL never matches eq/lt/in, upsert updates only the
columns it is given, ignore_duplicates returns only the inserted rows, update and
delete return the affected rows. Every executed request is logged in `db.log`.
"""

import itertools
from collections import defaultdict
from typing import Any, Callable, Optional

PRIMARY_KEYS = {
    "catalog_prices": ("id",),
    "price_history": ("id",),
    "device_favorites": ("device_id", "wine_id"),
    "app_state": ("key",),
    "device_tokens": ("device_id",),
    "usage_events": ("id",),
    "articles": ("id",),
    "article_views": ("id",),
    "experts": ("id",),
}


class FakeAPIError(Exception):
    pass


class Result:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class FakeSupabase:
    def __init__(self, now: str = "2026-12-17T09:00:00+00:00"):
        self.tables: dict[str, list[dict]] = defaultdict(list)
        self.log: list[tuple[str, str, list]] = []
        self.clock = now                      # value for DEFAULT NOW()
        self._ids = itertools.count(1)
        self._failures: dict[tuple[str, str], list] = defaultdict(list)
        self.hooks: dict[tuple[str, str], Callable[["FakeSupabase"], None]] = {}

    # --- test helpers ---
    def fail_on(self, table: str, op: str, times: int = 1, exc: Optional[Exception] = None):
        self._failures[(table, op)].extend([exc or FakeAPIError(f"{op} {table} failed")] * times)

    def rows(self, table: str) -> list[dict]:
        return self.tables[table]

    def ops(self, op: Optional[str] = None, table: Optional[str] = None) -> list:
        return [e for e in self.log if (op is None or e[1] == op) and (table is None or e[0] == table)]

    def writes(self) -> list:
        return [e for e in self.log if e[1] != "select"]

    def defaults(self, table: str) -> dict:
        now = self.clock
        return {
            "catalog_prices": lambda: {"first_seen_at": now, "last_seen_at": now, "brand": None,
                                       "discount_price": None, "discount_percent": None},
            "price_history": lambda: {"id": next(self._ids), "seen_at": now},
            "device_favorites": lambda: {"reference_price": None, "added_at": now,
                                         "last_notified_at": None, "last_notified_price": None},
            "app_state": lambda: {"value": {}, "updated_at": now},
            "device_tokens": lambda: {"price_alerts": True, "language": "ru",
                                      "created_at": now, "updated_at": now},
            "usage_events": lambda: {"id": next(self._ids), "ts": now, "params": {}, "app_build": None,
                                     "lang": None, "visitor": None, "device_id": None, "text": None,
                                     "result_count": None, "latency_ms": None},
            "articles": lambda: {"id": f"art-{next(self._ids)}", "translations": {}, "is_published": False,
                                 "created_at": now, "refreshed_at": now},
            "article_views": lambda: {"id": next(self._ids), "viewed_at": now},
        }.get(table, dict)()

    # --- supabase-py surface ---
    def table(self, name: str) -> "FakeQuery":
        return FakeQuery(self, name)


def _value(row: dict, column: str) -> Any:
    if "->>" in column:
        base, key = column.split("->>", 1)
        v = (row.get(base) or {}).get(key)
        return None if v is None else str(v)
    return row.get(column)


def _num(v):
    if isinstance(v, bool):
        return v
    try:
        return float(v)
    except (TypeError, ValueError):
        return v


def _matches(row: dict, op: str, column: str, arg: Any) -> bool:
    v = _value(row, column)
    if op.startswith("not."):
        # SQL NOT: a NULL comparison stays NULL (no match); only `is` sees NULLs
        inner = op[4:]
        if inner != "is" and v is None:
            return False
        return not _matches(row, inner, column, arg)
    if op == "is":
        if arg in (None, "null"):
            return v is None
        return v is (arg in (True, "true"))
    if v is None:
        return False
    if op == "eq":
        if isinstance(v, bool) or isinstance(arg, bool):
            return str(v).lower() == str(arg).lower()
        return _num(v) == _num(arg)
    if op == "neq":
        return _num(v) != _num(arg)
    if op == "in":
        return v in arg
    if op == "lt":
        return _num(v) < _num(arg)
    if op == "lte":
        return _num(v) <= _num(arg)
    if op == "gt":
        return _num(v) > _num(arg)
    if op == "gte":
        return _num(v) >= _num(arg)
    raise NotImplementedError(op)


class FakeQuery:
    def __init__(self, db: FakeSupabase, table: str):
        self.db, self.t = db, table
        self.op = "select"
        self.columns: Optional[list[str]] = None
        self.payload: Any = None
        self.opts: dict = {}
        self.filters: list[tuple[str, str, Any]] = []
        self.order_by: list[tuple[str, bool]] = []
        self.rng: Optional[tuple[int, int]] = None
        self.negate = False
        self.count_method = None
        self.count = None

    # operations
    def select(self, columns: str = "*", count=None, **_):
        self.op = "select"
        self.count_method = count
        self.columns = None if columns.strip() == "*" else [c.strip() for c in columns.split(",")]
        return self

    def insert(self, rows, **opts):
        self.op, self.payload, self.opts = "insert", rows, opts
        return self

    def upsert(self, rows, **opts):
        self.op, self.payload, self.opts = "upsert", rows, opts
        return self

    def update(self, values: dict, **opts):
        self.op, self.payload, self.opts = "update", values, opts
        return self

    def delete(self, **opts):
        self.op, self.opts = "delete", opts
        return self

    # filters & modifiers
    def _f(self, op, column, arg):
        if self.negate:
            op, self.negate = f"not.{op}", False
        self.filters.append((op, column, arg))
        return self

    @property
    def not_(self):
        self.negate = True
        return self

    def eq(self, c, v): return self._f("eq", c, v)
    def neq(self, c, v): return self._f("neq", c, v)
    def lt(self, c, v): return self._f("lt", c, v)
    def lte(self, c, v): return self._f("lte", c, v)
    def gt(self, c, v): return self._f("gt", c, v)
    def gte(self, c, v): return self._f("gte", c, v)
    def is_(self, c, v): return self._f("is", c, v)
    def in_(self, c, values): return self._f("in", c, list(values))

    def order(self, column: str, desc: bool = False, **_):
        self.order_by.append((column, desc))
        return self

    def range(self, start: int, end: int, **_):
        self.rng = (start, end)
        return self

    # execution
    def _where(self) -> list[dict]:
        return [r for r in self.db.tables[self.t]
                if all(_matches(r, op, c, a) for op, c, a in self.filters)]

    def _returning(self, rows: list[dict]) -> list[dict]:
        returning = self.opts.get("returning")
        if returning is not None and getattr(returning, "value", returning) == "minimal":
            return []
        return [dict(r) for r in rows]

    def execute(self) -> Result:
        self.db.log.append((self.t, self.op, list(self.filters)))
        hook = self.db.hooks.get((self.t, self.op))
        if hook:
            hook(self.db)
        failures = self.db._failures.get((self.t, self.op))
        if failures:
            raise failures.pop(0)
        data = getattr(self, f"_do_{self.op}")()
        return Result(data, self.count)

    def _do_select(self):
        rows = self._where()
        for column, desc in reversed(self.order_by):
            rows = sorted(rows, key=lambda r: (r.get(column) is None, r.get(column)), reverse=desc)
        if self.count_method:
            self.count = len(rows)
        if self.rng:
            rows = rows[self.rng[0]:self.rng[1] + 1]
        if self.columns is None:
            return [dict(r) for r in rows]
        return [{c: r.get(c) for c in self.columns} for r in rows]

    def _key(self, row: dict, columns: tuple) -> tuple:
        return tuple(row.get(c) for c in columns)

    def _do_insert(self):
        rows = self.payload if isinstance(self.payload, list) else [self.payload]
        pk = PRIMARY_KEYS.get(self.t)
        existing = {self._key(r, pk) for r in self.db.tables[self.t]} if pk else set()
        out = []
        for row in rows:
            new = {**self.db.defaults(self.t), **row}
            if pk:
                k = self._key(new, pk)
                if k in existing:
                    raise FakeAPIError(f"duplicate key {k} in {self.t}")
                existing.add(k)
            self.db.tables[self.t].append(new)
            out.append(new)
        return self._returning(out)

    def _do_upsert(self):
        rows = self.payload if isinstance(self.payload, list) else [self.payload]
        conflict = tuple(c.strip() for c in (self.opts.get("on_conflict") or "").split(",") if c.strip()) \
            or PRIMARY_KEYS[self.t]
        out = []
        for row in rows:
            match = next((r for r in self.db.tables[self.t]
                          if self._key(r, conflict) == self._key(row, conflict)), None)
            if match is None:
                new = {**self.db.defaults(self.t), **row}
                self.db.tables[self.t].append(new)
                out.append(new)
            elif not self.opts.get("ignore_duplicates"):
                match.update(row)
                out.append(match)
        return self._returning(out)

    def _do_update(self):
        rows = self._where()
        for r in rows:
            r.update(self.payload)
        return self._returning(rows)

    def _do_delete(self):
        rows = self._where()
        ids = {id(r) for r in rows}
        self.db.tables[self.t] = [r for r in self.db.tables[self.t] if id(r) not in ids]
        return self._returning(rows)
