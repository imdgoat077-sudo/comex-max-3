"""Out-of-process integrity probe for the Comex graph database.

Why a separate process: Kuzu 0.11 index damage (the documented unclean-shutdown
defect) surfaces as an *uncatchable* SIGSEGV. A probe running inside the service
would therefore kill the service instead of diagnosing it. Run as a child, a
crash is just a non-zero exit code and the caller can quarantine the file.

The probe exercises the exact fragile paths — a CREATE into an FTS-indexed table,
an UPDATE of that row, an FTS query, and a DELETE — then checkpoints.

Exit codes: **0 = sound**, **1 = unsound**, **3 = busy** (another process holds the
Kuzu file lock; that is *not* corruption and must never trigger a repair).

`--repair` first drops and recreates every full-text index; that is the documented
repair for a database left dirty by an unclean exit.

usage: python -m graph.probe <db_path> [--repair]
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import kuzu

from .schema import run_migrations

SENTINEL_PREFIX = "__comex_probe__"


class DatabaseBusy(RuntimeError):
    """Another process holds the Kuzu file lock. Distinguishes contention from damage."""


def _open(db_path: str):
    try:
        return kuzu.Database(
            db_path,
            buffer_pool_size=256 * 1024 * 1024,
            max_db_size=4 * 1024 * 1024 * 1024,
            max_num_threads=1,
        )
    except Exception as exc:  # noqa: BLE001 - classified below
        if "lock" in str(exc).lower():
            raise DatabaseBusy(str(exc)) from exc
        raise



def _drop_and_rebuild_fts(conn) -> int:
    dropped = 0
    res = conn.execute("CALL SHOW_INDEXES() RETURN *")
    while res.has_next():
        row = res.get_next()
        if "FTS" in str(row[2]).upper():
            conn.execute(f"CALL DROP_FTS_INDEX('{row[0]}', '{row[1]}')")
            dropped += 1
    run_migrations(conn)  # recreates the full-text indexes
    return dropped


def probe(db_path: str, repair: bool = False) -> tuple[bool, str]:
    db = _open(db_path)
    conn = kuzu.Connection(db, num_threads=1)
    try:
        run_migrations(conn)
        repaired = _drop_and_rebuild_fts(conn) if repair else 0

        sid = f"{SENTINEL_PREFIX}{os.getpid()}"
        conn.execute(
            "CREATE (a:Artifact {id:$id, artifact_type:'probe', title:$t, content:$c, "
            "created_at:$n, source_agent_id:''})",
            {"id": sid, "t": sid, "c": f"{SENTINEL_PREFIX} body {sid}", "n": datetime.now(timezone.utc)},
        )
        # UPDATE of an FTS-covered row: the documented crash path after a WAL replay.
        conn.execute(
            "MATCH (a:Artifact {id:$id}) SET a.content = $c",
            {"id": sid, "c": f"{SENTINEL_PREFIX} updated {sid}"},
        )
        res = conn.execute(
            "CALL QUERY_FTS_INDEX('Artifact','Artifact_FTS',$q) YIELD node, score RETURN node, score",
            {"q": SENTINEL_PREFIX},
        )
        hits = 0
        while res.has_next():
            res.get_next()
            hits += 1
        conn.execute("MATCH (a:Artifact {id:$id}) DELETE a", {"id": sid})
        conn.execute("CHECKPOINT")
        return True, f"probe ok (fts_hits={hits}, repaired_fts={repaired})"
    finally:
        for obj in (conn, db):
            try:
                obj.close()
            except Exception:
                pass


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: python -m graph.probe <db_path> [--repair]", file=sys.stderr)
        return 2
    db_path = argv[1]
    repair = "--repair" in argv[2:]
    try:
        ok, why = probe(db_path, repair)
    except DatabaseBusy as exc:
        print(f"busy: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 - any other failure means "unsound"
        print(f"probe error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(why)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
