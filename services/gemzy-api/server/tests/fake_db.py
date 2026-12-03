"""In-memory stand-in for the subset of supabase-py used by server.business.

Supports table().select/insert/update/upsert/delete with eq/neq/in_/is_/gte/
lte/lt/gt/order/limit/range filters, ``count="exact"``, unique constraints
(raising like PostgREST) and registered RPC handlers.
"""

from __future__ import annotations

import copy
from typing import Any, Callable


class FakeAPIError(Exception):
    def __init__(self, message: str, code: str = "23505") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class _Resp:
    def __init__(self, data: Any, count: int | None = None) -> None:
        self.data = data
        self.count = count


class _Query:
    def __init__(self, db: "FakeDB", table: str) -> None:
        self.db = db
        self.table = table
        self.op = "select"
        self.payload: Any = None
        self.filters: list[Callable[[dict], bool]] = []
        self.orders: list[tuple[str, bool]] = []
        self._limit: int | None = None
        self._offset = 0
        self.count_mode: str | None = None
        self.on_conflict: str | None = None

    # -- operations -----------------------------------------------------
    def select(self, _cols: str = "*", count: str | None = None) -> "_Query":
        self.op = "select"
        self.count_mode = count
        return self

    def insert(self, rows: Any) -> "_Query":
        self.op, self.payload = "insert", rows
        return self

    def upsert(self, rows: Any, on_conflict: str | None = None) -> "_Query":
        self.op, self.payload, self.on_conflict = "upsert", rows, on_conflict
        return self

    def update(self, values: dict, count: str | None = None) -> "_Query":
        self.op, self.payload, self.count_mode = "update", values, count
        return self

    def delete(self) -> "_Query":
        self.op = "delete"
        return self

    # -- filters --------------------------------------------------------
    def eq(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def neq(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) != val)
        return self

    def in_(self, col: str, vals: list) -> "_Query":
        vals = list(vals)
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def is_(self, col: str, val: Any) -> "_Query":
        target = None if val in (None, "null") else val
        self.filters.append(lambda r: r.get(col) is target)
        return self

    def gte(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) >= val)
        return self

    def lte(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) <= val)
        return self

    def gt(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) > val)
        return self

    def lt(self, col: str, val: Any) -> "_Query":
        self.filters.append(lambda r: r.get(col) is not None and r.get(col) < val)
        return self

    def or_(self, expr: str) -> "_Query":
        """PostgREST ``or`` with ``col.like.pattern`` / ``col.eq.value`` terms."""

        import fnmatch

        terms = []
        for term in expr.split(","):
            col, op, value = term.split(".", 2)
            terms.append((col, op, value))

        def match(r: dict) -> bool:
            for col, op, value in terms:
                current = str(r.get(col) or "")
                if op == "like" and fnmatch.fnmatchcase(current, value.replace("%", "*")):
                    return True
                if op == "eq" and current == value:
                    return True
            return False

        self.filters.append(match)
        return self

    def order(self, col: str, desc: bool = False) -> "_Query":
        self.orders.append((col, desc))
        return self

    def limit(self, n: int) -> "_Query":
        self._limit = n
        return self

    def range(self, start: int, end: int) -> "_Query":
        self._offset, self._limit = start, end - start + 1
        return self

    # -- execution ------------------------------------------------------
    def _match(self) -> list[dict]:
        rows = self.db.tables.setdefault(self.table, [])
        return [r for r in rows if all(f(r) for f in self.filters)]

    def execute(self) -> _Resp:
        self.db.calls.append((self.table, self.op))
        if self.op == "select":
            rows = self._match()
            for col, desc in reversed(self.orders):
                rows.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
            total = len(rows)
            rows = rows[self._offset:]
            if self._limit is not None:
                rows = rows[: self._limit]
            return _Resp(copy.deepcopy(rows), total if self.count_mode else None)
        if self.op in {"insert", "upsert"}:
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            out = []
            for item in items:
                out.append(self.db._write(self.table, dict(item), upsert=self.op == "upsert", on_conflict=self.on_conflict))
            return _Resp(copy.deepcopy(out))
        if self.op == "update":
            matched = self._match()
            for row in matched:
                candidate = {**row, **self.payload}
                self.db._check_unique(self.table, candidate, exclude=row)
                row.update(copy.deepcopy(self.payload))
            return _Resp(copy.deepcopy(matched), len(matched) if self.count_mode else None)
        if self.op == "delete":
            matched = self._match()
            self.db.tables[self.table] = [r for r in self.db.tables[self.table] if r not in matched]
            return _Resp(copy.deepcopy(matched))
        raise AssertionError(self.op)


class _Rpc:
    def __init__(self, fn: Callable[[dict], Any], params: dict) -> None:
        self.fn, self.params = fn, params

    def execute(self) -> _Resp:
        return _Resp(self.fn(self.params))


class FakeDB:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict]] = {}
        self.unique: dict[str, list[tuple[str, ...]]] = {}
        self.defaults: dict[str, dict[str, Callable[[], Any]]] = {}
        self.rpcs: dict[str, Callable[[dict], Any]] = {}
        self.calls: list[tuple[str, str]] = []

    def add_unique(self, table: str, *cols: str) -> None:
        self.unique.setdefault(table, []).append(cols)

    def table(self, name: str) -> _Query:
        return _Query(self, name)

    def rpc(self, name: str, params: dict) -> _Rpc:
        if name not in self.rpcs:
            raise AssertionError(f"unexpected rpc {name}")
        return _Rpc(self.rpcs[name], params)

    def rows(self, table: str, **where: Any) -> list[dict]:
        return [r for r in self.tables.get(table, []) if all(r.get(k) == v for k, v in where.items())]

    def _check_unique(self, table: str, row: dict, exclude: dict | None = None) -> None:
        for cols in self.unique.get(table, []):
            key = tuple(row.get(c) for c in cols)
            if any(v is None for v in key):
                continue
            for other in self.tables.get(table, []):
                if other is exclude:
                    continue
                if tuple(other.get(c) for c in cols) == key:
                    raise FakeAPIError(f"duplicate key value violates unique constraint on {table}{cols}")

    def _write(self, table: str, row: dict, *, upsert: bool, on_conflict: str | None) -> dict:
        rows = self.tables.setdefault(table, [])
        for col, factory in self.defaults.get(table, {}).items():
            row.setdefault(col, factory())
        if upsert:
            keys = tuple((on_conflict or "id").split(","))
            for existing in rows:
                if all(existing.get(k) == row.get(k) for k in keys):
                    existing.update(row)
                    return existing
        self._check_unique(table, row)
        rows.append(row)
        return row
