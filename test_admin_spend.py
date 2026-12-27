"""Verify the admin-only UTC spend window against an isolated SQLite database."""

import asyncio
import os
import sqlite3
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException, Request

from console import spend


async def main():
    day = date(2026, 12, 26)
    start = datetime(2026, 12, 26, tzinfo=UTC).timestamp()
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "traces.db"
        with sqlite3.connect(path) as sql:
            sql.execute("CREATE TABLE traces(team TEXT, ts REAL, data TEXT)")
            sql.executemany("INSERT INTO traces VALUES(?,?,?)", [
                ("higher", start + 30, '{"money":50000,"tokens":10}'),
                ("lower", start + 300, '{"money":12000,"tokens":5}'),
                ("outside", start + 86400, '{"money":100000,"tokens":50}'),
            ])
        sql.close()
        with patch.dict(os.environ, {"ADMIN_KEY": "admin-test-only", "TRACE_DB": str(path)}):
            request = Request({"type": "http", "headers": [(b"authorization", b"Bearer ci-team-only")]})
            try:
                await spend(request, day)
            except HTTPException as error:
                assert error.status_code == 403
            else:
                raise AssertionError("A team key must not read operator spending")
            operator = Request({"type": "http", "headers": [(b"authorization", b"Bearer admin-test-only")]})
            result = await spend(operator, day)
            assert result["timezone"] == "UTC"
            assert result["teams"] == [{"team": "higher", "inr": .05, "tokens": 10},
                                       {"team": "lower", "inr": .012, "tokens": 5}]
    print("Admin authorization, UTC day boundary and recorded spend ordering passed.")


if __name__ == "__main__":
    asyncio.run(main())
