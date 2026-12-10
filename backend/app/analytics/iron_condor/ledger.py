"""Own-ledger writes only. Cold reads neither create nor migrate a database."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[3]
DEFAULT_PATH = BACKEND / "data/iron_condor_paper.db"


class CondorLedger:
    def __init__(self, path: str | None = None):
        raw_path = Path(path) if path else DEFAULT_PATH
        if raw_path.is_symlink():
            raise ValueError("Ledger symlinks are prohibited")
        self.path = raw_path.resolve()
        allowed_default = self.path == DEFAULT_PATH.resolve()
        temporary = self.path.is_relative_to(Path(tempfile.gettempdir()).resolve()) and self.path.name.startswith("ic_test_")
        if not allowed_default and not temporary:
            raise ValueError("Iron Condor ledger refuses shared or non-isolated database paths")
        if self.path.exists() and self.path.is_symlink():
            raise ValueError("Ledger symlinks are prohibited")

    @contextmanager
    def read(self):
        if not self.path.exists():
            yield None
            return
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _ensure_schema_locked(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS ic_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS ic_evaluations (scan_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload_json TEXT NOT NULL)")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(ic_packages)").fetchall()]
        if not cols:
            conn.execute("""
                CREATE TABLE ic_packages (
                    package_id TEXT PRIMARY KEY,
                    entry_day TEXT NOT NULL,
                    sleeve_id TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entered_at TEXT NOT NULL,
                    exited_at TEXT,
                    net_pnl REAL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(entry_day, sleeve_id)
                )
            """)
        elif "sleeve_id" not in cols or "expiry" not in cols:
            # Atomic V1 -> V2 Dual-Sleeve schema migration inside the caller's BEGIN IMMEDIATE transaction
            old_rows = conn.execute(
                "SELECT package_id, entry_day, status, entered_at, exited_at, net_pnl, payload_json FROM ic_packages"
            ).fetchall()
            conn.execute("ALTER TABLE ic_packages RENAME TO _ic_packages_v1_migr")
            conn.execute("""
                CREATE TABLE ic_packages (
                    package_id TEXT PRIMARY KEY,
                    entry_day TEXT NOT NULL,
                    sleeve_id TEXT NOT NULL,
                    expiry TEXT NOT NULL,
                    status TEXT NOT NULL,
                    entered_at TEXT NOT NULL,
                    exited_at TEXT,
                    net_pnl REAL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(entry_day, sleeve_id)
                )
            """)
            for row in old_rows:
                payload = json.loads(row["payload_json"])
                sid = str(payload.get("sleeve_id") or "LEGACY_V1")
                exp = str(payload.get("expiry") or row["entry_day"])[:10]
                payload.setdefault("sleeve_id", sid)
                payload.setdefault("expiry", exp)
                conn.execute(
                    "INSERT INTO ic_packages VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        row["package_id"],
                        row["entry_day"],
                        sid,
                        exp,
                        row["status"],
                        row["entered_at"],
                        row["exited_at"],
                        row["net_pnl"],
                        json.dumps(payload, allow_nan=False),
                    ),
                )
            conn.execute("DROP TABLE _ic_packages_v1_migr")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ic_open_per_sleeve ON ic_packages(sleeve_id) WHERE status != 'CLOSED'"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_ic_multiday_expiry ON ic_packages(sleeve_id, expiry) WHERE sleeve_id = 'MULTIDAY_THETA_HOLD'"
        )

    @contextmanager
    def write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_schema_locked(conn)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def state(conn, key, default=None):
        if conn is None:
            return default
        row = conn.execute("SELECT value_json FROM ic_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def set_state(conn, key, value):
        conn.execute(
            "INSERT INTO ic_state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
            (key, json.dumps(value, allow_nan=False)),
        )

    @staticmethod
    def _normalize_package(payload: dict) -> dict:
        if "sleeve_id" not in payload:
            payload["sleeve_id"] = "LEGACY_V1"
        if "expiry" not in payload:
            payload["expiry"] = payload.get("entry_day")
        return payload

    def overview(self) -> dict:
        with self.read() as conn:
            if conn is None:
                return {"entries_enabled": True, "assessment": None, "packages": [], "evaluations": [], "totals": [0, 0, 0]}
            packages = [
                self._normalize_package(json.loads(r[0]))
                for r in conn.execute("SELECT payload_json FROM ic_packages ORDER BY entered_at DESC LIMIT 100")
            ]
            evaluations = [
                json.loads(r[0])
                for r in conn.execute("SELECT payload_json FROM ic_evaluations ORDER BY observed_at DESC LIMIT 30")
            ]
            totals = list(
                conn.execute(
                    "SELECT count(*),COALESCE(sum(net_pnl),0),COALESCE(sum(net_pnl>0),0) FROM ic_packages WHERE status='CLOSED'"
                ).fetchone()
            )
            return {
                "entries_enabled": self.state(conn, "entries_enabled", True),
                "assessment": self.state(conn, "assessment"),
                "packages": packages,
                "evaluations": evaluations,
                "totals": totals,
            }

    def set_entries_enabled(self, value: bool):
        if type(value) is not bool:
            raise ValueError("entries_enabled must be a boolean")
        with self.write() as conn:
            self.set_state(conn, "entries_enabled", value)

    @staticmethod
    def prune_evaluations(conn: sqlite3.Connection, keep: int = 500) -> None:
        conn.execute(
            "DELETE FROM ic_evaluations WHERE scan_id NOT IN (SELECT scan_id FROM ic_evaluations ORDER BY observed_at DESC LIMIT ?)",
            (int(keep),),
        )

    @staticmethod
    def save_package(conn, package):
        sid = str(package.get("sleeve_id") or "LEGACY_V1")
        exp = str(package.get("expiry") or package["entry_day"])[:10]
        package["sleeve_id"] = sid
        package["expiry"] = exp
        conn.execute(
            """INSERT INTO ic_packages VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(package_id) DO UPDATE SET status=excluded.status,
                exited_at=excluded.exited_at,net_pnl=excluded.net_pnl,payload_json=excluded.payload_json
            """,
            (
                package["package_id"],
                package["entry_day"],
                sid,
                exp,
                package["status"],
                package["entered_at"],
                package.get("exited_at"),
                package.get("net_pnl"),
                json.dumps(package, allow_nan=False),
            ),
        )
