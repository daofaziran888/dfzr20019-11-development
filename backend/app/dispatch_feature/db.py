"""投递交接队列的持久化与领域判定。

三张表：
- deliveries：投递单，携带目标平台、领取租约、出站与完成状态；
- delegations：按目标+节点颁发的发送许可及有效期，可被管理员收回；
- handbacks：收回许可或出站被拒时产生的可核对交回记录。

时间统一走 clock()，测试可替换以便驱动有效期。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

LEASE_SECONDS = 60


def clock() -> float:
    """当前时间（秒）。集中在一处，测试可 monkeypatch 本函数。"""
    return time.time()


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        # 建表/迁移 DDL 独立提交，避免与下面的写事务嵌套。
        _create_schema(conn)
        conn.commit()
        # 业务写入统一走单一开始即持锁的事务，保证判重与状态切换原子。
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row["name"] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _migrate_legacy_deliveries(conn: sqlite3.Connection) -> None:
    """旧库 deliveries.reference 带单列 UNIQUE，无法表达“批次号按目标独立”。

    检测到该旧结构时，重建为按 (target, reference) 逻辑判重的新表并搬移数据；
    已是新结构（含 sent 列）则跳过。
    """
    if not _table_exists(conn, "deliveries"):
        return
    if _has_column(conn, "deliveries", "sent"):
        return
    conn.execute("ALTER TABLE deliveries RENAME TO deliveries_legacy")
    conn.execute(
        "CREATE TABLE deliveries ("
        "id INTEGER PRIMARY KEY, reference TEXT NOT NULL, message TEXT NOT NULL, "
        "target TEXT, worker TEXT, token TEXT, expires REAL, "
        "done INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0, "
        "sent_at REAL, external_ref TEXT, handed_back INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO deliveries(id, reference, message, target, worker, token, expires, done) "
        "SELECT id, reference, message, NULL, worker, token, expires, done FROM deliveries_legacy"
    )
    conn.execute("DROP TABLE deliveries_legacy")


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS delegations ("
        "id INTEGER PRIMARY KEY, target TEXT NOT NULL, worker TEXT NOT NULL, "
        "granted_at REAL NOT NULL, expires_at REAL NOT NULL, "
        "revoked_at REAL, revoke_reason TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS handbacks ("
        "id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL, reference TEXT NOT NULL, "
        "target TEXT, worker TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL, "
        "delegation_id INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deliveries ("
        "id INTEGER PRIMARY KEY, reference TEXT NOT NULL, message TEXT NOT NULL, "
        "target TEXT, worker TEXT, token TEXT, expires REAL, "
        "done INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0, "
        "sent_at REAL, external_ref TEXT, handed_back INTEGER NOT NULL DEFAULT 0)"
    )
    # 兼容更早期只含基础列的 deliveries：先重建去除 reference 单列唯一约束。
    _migrate_legacy_deliveries(conn)
    # 兼容旧库：补齐新增列。
    for column in ("target", "sent", "sent_at", "external_ref", "handed_back"):
        if not _has_column(conn, "deliveries", column):
            if column in ("sent", "handed_back"):
                conn.execute(f"ALTER TABLE deliveries ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            elif column == "sent_at":
                conn.execute(f"ALTER TABLE deliveries ADD COLUMN {column} REAL")
            else:
                conn.execute(f"ALTER TABLE deliveries ADD COLUMN {column} TEXT")
    # 同批次号按目标独立：跨目标不构成同一投递许可。
    # 唯一性在写入事务中按 (target, reference) 显式判定（见 router.enqueue），
    # 这里仅保留普通索引支撑按目标检索。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_deliveries_target ON deliveries(target)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_deliveries_target_reference "
        "ON deliveries(target, reference)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_delegations_lookup "
        "ON delegations(target, worker, revoked_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_handbacks_delivery ON handbacks(delivery_id)"
    )


def active_delegation(
    conn: sqlite3.Connection, target: str, worker: str, now: float | None = None
) -> sqlite3.Row | None:
    """返回该节点对指定目标当前有效（未收回且未过期）的最新委托。"""
    now = clock() if now is None else now
    return conn.execute(
        "SELECT * FROM delegations WHERE target=? AND worker=? "
        "AND revoked_at IS NULL AND expires_at>? ORDER BY id DESC LIMIT 1",
        (target, worker, now),
    ).fetchone()


def can_send_to(
    conn: sqlite3.Connection, target: str | None, worker: str, now: float | None = None
) -> bool:
    """出站许可判定：无目标的遗留投递不校验；其余必须持有有效委托。"""
    if not target:
        return True
    return active_delegation(conn, target, worker, now) is not None


def record_handback(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    reason: str,
    now: float,
    delegation_id: int | None = None,
) -> sqlite3.Row:
    """登记一条可核对的交回结果，并把投递单退回可领取队列。"""
    cur = conn.execute(
        "INSERT INTO handbacks(delivery_id, reference, target, worker, reason, at, delegation_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (row["id"], row["reference"], row["target"], row["worker"], reason, now, delegation_id),
    )
    conn.execute(
        "UPDATE deliveries SET worker=NULL, token=NULL, expires=NULL, handed_back=1 WHERE id=?",
        (row["id"],),
    )
    return conn.execute("SELECT * FROM handbacks WHERE id=?", (cur.lastrowid,)).fetchone()


def delegation_state(row: sqlite3.Row, now: float | None = None) -> str:
    now = clock() if now is None else now
    if row["revoked_at"] is not None:
        return "已收回"
    if row["expires_at"] <= now:
        return "已过期"
    return "有效"


def public_delegation(row: sqlite3.Row, now: float | None = None) -> dict:
    now = clock() if now is None else now
    return dict(
        id=row["id"],
        target=row["target"],
        worker=row["worker"],
        granted_at=row["granted_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        revoke_reason=row["revoke_reason"],
        state=delegation_state(row, now),
    )


def public_handback(row: sqlite3.Row) -> dict:
    return dict(
        id=row["id"],
        delivery_id=row["delivery_id"],
        reference=row["reference"],
        target=row["target"],
        worker=row["worker"],
        reason=row["reason"],
        at=row["at"],
        delegation_id=row["delegation_id"],
    )


def delivery_state(row: sqlite3.Row, now: float | None = None) -> str:
    if row["done"]:
        return "已完成"
    if row["sent"]:
        return "已出站"
    if (row["expires"] or 0) > (clock() if now is None else now):
        return "执行中"
    return "待领取"


def public(row: sqlite3.Row, now: float | None = None) -> dict:
    now = clock() if now is None else now
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        target=row["target"],
        state=delivery_state(row, now),
        worker=row["worker"],
        handed_back=bool(row["handed_back"]),
        external_ref=row["external_ref"],
    )


def new_token() -> str:
    return uuid4().hex
