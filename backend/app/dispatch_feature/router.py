"""投递委派与交接队列的 HTTP 路由。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from app.dispatch_feature import db as dispatch_db
from app.dispatch_feature.db import (
    LEASE_SECONDS,
    active_delegation,
    can_send_to,
    database,
    new_token,
    public,
    public_delegation,
    public_handback,
    record_handback,
)
from app.dispatch_feature.models import (
    Delegation,
    Delivery,
    HandbackNote,
    Lease,
    Receipt,
    RevokePayload,
    RevokeResult,
)

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


# --------------------------------------------------------------------------- #
# 管理员：按目标与有效期委派、查看、收回发送许可
# --------------------------------------------------------------------------- #
@router.post("/delegations", status_code=201)
def grant_delegation(item: Delegation):
    now = dispatch_db.clock()
    expires_at = item.expires_at if item.expires_at is not None else now + item.ttl_seconds
    if expires_at <= now:
        raise HTTPException(422, "委托有效期必须晚于当前时间")
    with database() as conn:
        cur = conn.execute(
            "INSERT INTO delegations(target, worker, granted_at, expires_at) VALUES (?,?,?,?)",
            (item.target, item.worker, now, expires_at),
        )
        row = conn.execute("SELECT * FROM delegations WHERE id=?", (cur.lastrowid,)).fetchone()
        return public_delegation(row, now)


@router.get("/delegations")
def list_delegations(
    target: Annotated[str | None, Query()] = None,
    worker: Annotated[str | None, Query()] = None,
):
    now = dispatch_db.clock()
    clauses, params = [], []
    if target:
        clauses.append("target=?")
        params.append(target)
    if worker:
        clauses.append("worker=?")
        params.append(worker)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with database() as conn:
        rows = conn.execute(
            f"SELECT * FROM delegations{where} ORDER BY id DESC LIMIT 200", params
        ).fetchall()
        return [public_delegation(row, now) for row in rows]


@router.get("/delegations/{delegation_id}")
def get_delegation(delegation_id: int):
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM delegations WHERE id=?", (delegation_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "委托不存在")
        return public_delegation(row)


@router.post("/delegations/{delegation_id}/revoke", response_model=RevokeResult)
def revoke_delegation(
    delegation_id: int,
    payload: RevokePayload | None = None,
):
    """收回委托。

    节点尚未出站的领取被交回（产生可核对的 handback 并退回可领取队列）；
    已经出站的领取不再拦截，仍允许其确认原外部回执。
    """
    reason = (payload.reason if payload else None) or "管理员收回目标投递委托"
    now = dispatch_db.clock()
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM delegations WHERE id=?", (delegation_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "委托不存在")
        if row["revoked_at"] is not None:
            raise HTTPException(409, "该委托已收回，不能重复收回")
        conn.execute(
            "UPDATE delegations SET revoked_at=?, revoke_reason=? WHERE id=?",
            (now, reason, delegation_id),
        )

        leased = conn.execute(
            "SELECT * FROM deliveries WHERE target=? AND worker=? AND done=0 AND sent=0 "
            "AND token IS NOT NULL",
            (row["target"], row["worker"]),
        ).fetchall()
        handed_back = [
            public_handback(record_handback(conn, item, reason, now, delegation_id))
            for item in leased
        ]
        outbound = [
            public(item, now)
            for item in conn.execute(
                "SELECT * FROM deliveries WHERE target=? AND worker=? AND done=0 AND sent=1",
                (row["target"], row["worker"]),
            ).fetchall()
        ]
        updated = conn.execute(
            "SELECT * FROM delegations WHERE id=?", (delegation_id,)
        ).fetchone()
        return RevokeResult(
            delegation=public_delegation(updated, now),
            handed_back=handed_back,
            already_outbound=outbound,
        )


# --------------------------------------------------------------------------- #
# 交回结果核对
# --------------------------------------------------------------------------- #
@router.get("/handbacks", response_model=list[HandbackNote])
def list_handbacks(
    delivery_id: Annotated[int | None, Query()] = None,
    worker: Annotated[str | None, Query()] = None,
    target: Annotated[str | None, Query()] = None,
):
    clauses, params = [], []
    if delivery_id is not None:
        clauses.append("delivery_id=?")
        params.append(delivery_id)
    if worker:
        clauses.append("worker=?")
        params.append(worker)
    if target:
        clauses.append("target=?")
        params.append(target)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with database() as conn:
        rows = conn.execute(
            f"SELECT * FROM handbacks{where} ORDER BY id DESC LIMIT 200", params
        ).fetchall()
        return [HandbackNote(**public_handback(row)) for row in rows]


# --------------------------------------------------------------------------- #
# 投递入队 / 查询
# --------------------------------------------------------------------------- #
@router.post("/jobs")
def enqueue(item: Delivery):
    with database() as conn:
        # 按 (目标, 批次号) 判重；目标为 NULL 的遗留单互相判重，跨目标互不影响。
        # 旧库的 reference 单列唯一约束无法表达“按目标独立”，故在 Python 侧判定，
        # 以支持同一批次号分属不同目标平台。
        existing = next(
            (
                r
                for r in conn.execute("SELECT * FROM deliveries").fetchall()
                if r["reference"] == item.reference and r["target"] == item.target
            ),
            None,
        )
        if existing is None:
            cur = conn.execute(
                "INSERT INTO deliveries(reference, message, target) VALUES (?,?,?)",
                (item.reference, item.message, item.target),
            )
            row = conn.execute(
                "SELECT * FROM deliveries WHERE id=?", (cur.lastrowid,)
            ).fetchone()
        else:
            if existing["message"] != item.message:
                raise HTTPException(409, "该业务编号已用于另一条消息")
            row = existing  # 同编号同内容：返回原记录（幂等）
        return public(row)


@router.get("/jobs")
def jobs(
    worker: Annotated[str | None, Query()] = None,
    target: Annotated[str | None, Query()] = None,
):
    clauses, params = [], []
    if worker:
        clauses.append("worker=?")
        params.append(worker)
    if target:
        clauses.append("target=?")
        params.append(target)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with database() as conn:
        rows = conn.execute(
            f"SELECT * FROM deliveries{where} ORDER BY id DESC LIMIT 100", params
        ).fetchall()
        return [public(row) for row in rows]


@router.get("/jobs/{job_id}")
def get_job(job_id: int):
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        notes = conn.execute(
            "SELECT * FROM handbacks WHERE delivery_id=? ORDER BY id", (job_id,)
        ).fetchall()
        result = public(row)
        result["handbacks"] = [public_handback(note) for note in notes]
        return result


# --------------------------------------------------------------------------- #
# 领取：只能领取持有有效目标发送许可的投递
# --------------------------------------------------------------------------- #
@router.post("/claim")
def claim(item: Lease):
    now = dispatch_db.clock()
    with database() as conn:
        candidates = conn.execute(
            "SELECT * FROM deliveries WHERE done=0 AND sent=0 AND COALESCE(expires,0)<=? "
            "ORDER BY id LIMIT 100",
            (now,),
        ).fetchall()
        chosen = None
        for candidate in candidates:
            if can_send_to(conn, candidate["target"], item.worker, now):
                chosen = candidate
                break
        if chosen is None:
            queued = conn.execute(
                "SELECT COUNT(*) AS n FROM deliveries WHERE done=0 AND sent=0"
            ).fetchone()["n"]
            if queued:
                raise HTTPException(403, "没有该节点持有有效发送许可的目标投递可领取")
            raise HTTPException(409, "暂时没有可领取的投递")
        token = new_token()
        expiry = now + LEASE_SECONDS
        conn.execute(
            "UPDATE deliveries SET worker=?,token=?,expires=?,handed_back=0 WHERE id=?",
            (item.worker, token, expiry, chosen["id"]),
        )
        return dict(
            id=chosen["id"],
            token=token,
            expires=expiry,
            target=chosen["target"],
            reference=chosen["reference"],
        )


# --------------------------------------------------------------------------- #
# 实际出站：用指定目标发送许可决定继续投递或交回
# --------------------------------------------------------------------------- #
@router.post("/jobs/{job_id}/send")
def send(job_id: int, receipt: Receipt):
    now = dispatch_db.clock()
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["done"] or row["sent"]:
            return dict(
                id=job_id,
                state=public(row, now)["state"],
                external_ref=row["external_ref"],
                idempotent=True,
            )
        if row["token"] != receipt.token or (row["expires"] or 0) <= now:
            raise HTTPException(409, "租约已失效，重新领取后再出站")

        if not can_send_to(conn, row["target"], row["worker"], now):
            note = record_handback(
                conn, row, "出站时缺少指定目标的有效发送许可，已交回队列", now
            )
            return dict(
                id=job_id,
                state="已交回",
                handed_back=True,
                handback=public_handback(note),
            )

        external_ref = f"EXT-{job_id}-{new_token()[:12]}"
        conn.execute(
            "UPDATE deliveries SET sent=1, sent_at=?, external_ref=? WHERE id=?",
            (now, external_ref, job_id),
        )
        return dict(
            id=job_id,
            state="已出站",
            external_ref=external_ref,
            idempotent=False,
        )


# --------------------------------------------------------------------------- #
# 外部回执确认：已出站的保留确认能力；历史/迟到回执可重放原结果
# --------------------------------------------------------------------------- #
@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    now = dispatch_db.clock()
    with database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")

        if row["token"] != receipt.token:
            raise HTTPException(
                409, "回执令牌不匹配，重新领取后确认" if not row["done"]
                else "回执令牌不匹配，无法取回原结果"
            )

        # 已完成：历史单与迟到回执可幂等取回原结果，但不会恢复已收回的领取资格。
        if row["done"]:
            return dict(
                id=job_id,
                state="已完成",
                external_ref=row["external_ref"],
                idempotent=True,
            )

        # 无目标的遗留投递沿用旧租约语义：未出站概念，租约有效即可确认。
        if not row["target"]:
            if (row["expires"] or 0) <= now:
                raise HTTPException(409, "租约已失效，重新领取后确认")
            conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
            return dict(id=job_id, state="已完成")

        # 目标投递、尚未出站：已被交回（含撤权）的节点不能借此恢复领取资格。
        if not row["sent"]:
            if row["handed_back"]:
                raise HTTPException(409, "目标发送许可已收回，投递已交回，不能恢复领取")
            if (row["expires"] or 0) <= now:
                raise HTTPException(409, "租约已失效，重新领取后确认")
            raise HTTPException(409, "投递尚未出站，无外部回执可确认")

        # 已出站：即使委托随后被收回或租约到期，仍允许确认原外部回执。
        conn.execute("UPDATE deliveries SET done=1 WHERE id=?", (job_id,))
        return dict(
            id=job_id,
            state="已完成",
            external_ref=row["external_ref"],
            idempotent=False,
        )
