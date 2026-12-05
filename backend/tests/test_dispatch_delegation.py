"""目标平台投递委派与可核对交接队列的业务契约测试。

覆盖：按目标+有效期委派、领取许可门槛、P8/P9 许可独立、撤权后未出站交回、
已出站仍可确认回执、历史单与迟到回执的幂等取回、撤权后不可恢复领取、
出站时许可校验、W2 接手与单一外部确认、跨目标同批次独立、委托有效期。
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.dispatch_feature import (
    Delivery,
    Delegation,
    Lease,
    Receipt,
    RevokePayload,
    acknowledge,
    claim,
    enqueue,
    get_job,
)
from app.dispatch_feature import db as dispatch_db
from app.dispatch_feature.router import (
    get_delegation,
    grant_delegation,
    list_delegations,
    list_handbacks,
    jobs,
    revoke_delegation,
    send,
)


class FakeClock:
    """可控时钟：替换 dispatch_db.clock 后，所有时间判定随之推进。"""

    def __init__(self, start: float = 1_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class DelegationDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "dispatch.db")})
        )
        self.clock = FakeClock()
        self.enterContext(patch.object(dispatch_db, "clock", self.clock))

    # -- 工具 ------------------------------------------------------------- #
    def grant(self, target, worker, ttl=600):
        return grant_delegation(Delegation(target=target, worker=worker, ttl_seconds=ttl))

    def enqueue(self, reference, target, message="批次内容"):
        return enqueue(Delivery(reference=reference, message=message, target=target))

    # -- 1. 委托颁发与领取许可门槛 ---------------------------------------- #
    def test_claim_requires_target_permission(self):
        self.enqueue("T1", "P8")
        # 没有任何委托：队列里有单，但节点无许可 -> 403（而非 409 的空队列）
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 403)

        self.grant("P8", "W1")
        lease = claim(Lease(worker="W1"))
        self.assertEqual(lease["target"], "P8")
        self.assertEqual(lease["reference"], "T1")

    def test_empty_queue_still_returns_conflict(self):
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 409)

    def test_grant_requires_validity_window(self):
        with self.assertRaises(Exception):
            Delegation(target="P8", worker="W1")
        # 显式到期时间也合法
        d = grant_delegation(
            Delegation(target="P8", worker="W1", expires_at=self.clock() + 30)
        )
        self.assertEqual(d["state"], "有效")
        self.assertEqual(d["target"], "P8")

    def test_expired_delegation_does_not_authorize(self):
        d = self.grant("P8", "W1", ttl=10)
        self.enqueue("T1", "P8")
        self.clock.advance(11)
        self.assertEqual(get_delegation(d["id"])["state"], "已过期")
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 403)

    # -- 2. 撤权：未出站交回，已出站保留确认 ------------------------------ #
    def test_revoke_hands_back_unleased_claim_with_verifiable_record(self):
        d = self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        lease = claim(Lease(worker="W1"))
        self.assertEqual(lease["id"], job["id"])

        result = revoke_delegation(d["id"], RevokePayload(reason="节点出站前收回"))
        self.assertEqual(result.delegation["state"], "已收回")
        self.assertEqual(len(result.handed_back), 1)
        note = result.handed_back[0]
        self.assertEqual(note["delivery_id"], job["id"])
        self.assertEqual(note["worker"], "W1")
        self.assertEqual(note["target"], "P8")
        self.assertEqual(note["reason"], "节点出站前收回")

        # 交回结果可核对：队列回到待领取，原 worker 已清空
        detail = get_job(job["id"])
        self.assertEqual(detail["state"], "待领取")
        self.assertIsNone(detail["worker"])
        self.assertTrue(detail["handed_back"])
        self.assertEqual(len(detail["handbacks"]), 1)
        self.assertEqual(list_handbacks(delivery_id=job["id"])[0].id, note["id"])

        # 撤权节点不能凭旧令牌恢复已收回的领取资格
        with self.assertRaises(HTTPException) as err:
            acknowledge(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(err.exception.status_code, 409)
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 403)

    def test_revoke_keeps_outbound_delivery_acknowledgable(self):
        d = self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        lease = claim(Lease(worker="W1"))
        sent = send(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(sent["state"], "已出站")
        external_ref = sent["external_ref"]

        # 出站后撤权：不产生交回，标记为已出站、仍可确认
        result = revoke_delegation(d["id"], RevokePayload())
        self.assertEqual(result.handed_back, [])
        self.assertEqual(len(result.already_outbound), 1)

        ack = acknowledge(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(ack["state"], "已完成")
        self.assertEqual(ack["external_ref"], external_ref)

    # -- 3. P8 / P9 许可独立 ---------------------------------------------- #
    def test_target_permissions_are_independent(self):
        self.grant("P8", "W1")
        self.grant("P9", "W1")
        p8 = self.enqueue("T8", "P8")
        p9 = self.enqueue("T9", "P9")

        first = claim(Lease(worker="W1"))
        self.assertEqual(first["id"], p8["id"])  # 按入队顺序先领 P8
        p8_delegation = next(
            x for x in list_delegations(target="P8", worker="W1") if x["state"] == "有效"
        )
        revoke_delegation(p8_delegation["id"], RevokePayload())

        # P8 单已交回；W1 对 P9 的许可不受影响，仍可领取 P9
        self.assertEqual(get_job(p8["id"])["state"], "待领取")
        second = claim(Lease(worker="W1"))
        self.assertEqual(second["id"], p9["id"])
        self.assertEqual(second["target"], "P9")

        delegations = list_delegations(worker="W1")
        states = {(x["target"], x["state"]) for x in delegations}
        self.assertIn(("P8", "已收回"), states)
        self.assertIn(("P9", "有效"), states)

    def test_same_batch_number_is_not_cross_target_permission(self):
        # 相同批次号 T9 分属 P8、P9，是两条独立投递
        a = self.enqueue("T9", "P8", message="发往P8")
        b = self.enqueue("T9", "P9", message="发往P9")
        self.assertNotEqual(a["id"], b["id"])
        self.grant("P8", "W1")  # 只有 P8 许可
        lease = claim(Lease(worker="W1"))
        self.assertEqual(lease["id"], a["id"])
        # P9 那条仍在队列，但 W1 无权领取
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 403)

    # -- 4. 出站时许可校验与交回 ------------------------------------------ #
    def test_send_without_permission_hands_back_at_dispatch_time(self):
        # 委托有效期短于租约（60s）：租约仍有效、但出站时已无目标发送许可
        self.grant("P8", "W1", ttl=30)
        job = self.enqueue("T9", "P8")
        lease = claim(Lease(worker="W1"))
        self.clock.advance(31)
        self.assertGreater(31, 30)  # 委托已过期
        self.assertLess(31, 60)     # 租约仍有效

        outcome = send(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(outcome["state"], "已交回")
        self.assertTrue(outcome["handed_back"])
        self.assertEqual(outcome["handback"]["delivery_id"], job["id"])
        self.assertEqual(get_job(job["id"])["state"], "待领取")
        self.assertEqual(len(list_handbacks(delivery_id=job["id"])), 1)

    def test_send_requires_valid_lease_token(self):
        self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        claim(Lease(worker="W1"))
        with self.assertRaises(HTTPException) as err:
            send(job["id"], Receipt(token="bad-token"))
        self.assertEqual(err.exception.status_code, 409)

    # -- 5. W2 接手与单一外部确认 ----------------------------------------- #
    def test_w2_takes_over_and_single_external_confirmation(self):
        d1 = self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        w1_lease = claim(Lease(worker="W1"))
        revoke_delegation(d1["id"], RevokePayload())  # W1 出站前被收回
        self.assertEqual(get_job(job["id"])["state"], "待领取")

        # 新委托的 W2 接手尚未发送的这一笔
        self.grant("P8", "W2")
        w2_lease = claim(Lease(worker="W2"))
        self.assertEqual(w2_lease["id"], job["id"])

        sent = send(job["id"], Receipt(token=w2_lease["token"]))
        first_ref = sent["external_ref"]
        self.assertEqual(sent["state"], "已出站")

        # 重复出站是幂等重放，不会产生第二个外部确认
        replay = send(job["id"], Receipt(token=w2_lease["token"]))
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["external_ref"], first_ref)

        ack = acknowledge(job["id"], Receipt(token=w2_lease["token"]))
        self.assertEqual(ack["state"], "已完成")
        # 完成后再次确认仍取回同一原结果
        again = acknowledge(job["id"], Receipt(token=w2_lease["token"]))
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["external_ref"], first_ref)

        # W1 的迟到回执令牌已失效，无法取回，更不能恢复资格
        with self.assertRaises(HTTPException) as err:
            acknowledge(job["id"], Receipt(token=w1_lease["token"]))
        self.assertEqual(err.exception.status_code, 409)

    # -- 6. 历史单与迟到回执 ---------------------------------------------- #
    def test_late_receipt_after_expiry_reads_back_original_result(self):
        self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        lease = claim(Lease(worker="W1"))
        sent = send(job["id"], Receipt(token=lease["token"]))
        ref = sent["external_ref"]
        # 租约到期、委托也过期后才提交回执（迟到回执）
        self.clock.advance(601)
        ack = acknowledge(job["id"], Receipt(token=lease["token"]))
        self.assertEqual(ack["state"], "已完成")
        self.assertEqual(ack["external_ref"], ref)

    def test_revoked_worker_keeps_read_only_history(self):
        self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        lease = claim(Lease(worker="W1"))
        ref = send(job["id"], Receipt(token=lease["token"]))["external_ref"]
        delegation = next(
            x for x in list_delegations(target="P8", worker="W1") if x["state"] == "有效"
        )
        revoke_delegation(delegation["id"], RevokePayload())
        acknowledge(job["id"], Receipt(token=lease["token"]))

        # 撤权后历史单仍可只读查询，且外部确认号与出站时一致、唯一
        detail = get_job(job["id"])
        self.assertEqual(detail["state"], "已完成")
        self.assertEqual(detail["external_ref"], ref)
        self.assertEqual(len(list_handbacks(delivery_id=job["id"])), 0)

    # -- 7. 重复收回与委托查询 -------------------------------------------- #
    def test_double_revoke_rejected(self):
        d = self.grant("P8", "W1")
        revoke_delegation(d["id"], RevokePayload())
        with self.assertRaises(HTTPException) as err:
            revoke_delegation(d["id"], RevokePayload())
        self.assertEqual(err.exception.status_code, 409)

    def test_unknown_delegation_and_job_404(self):
        with self.assertRaises(HTTPException) as err:
            get_delegation(999)
        self.assertEqual(err.exception.status_code, 404)
        with self.assertRaises(HTTPException) as err:
            get_job(999)
        self.assertEqual(err.exception.status_code, 404)

    # -- 8. 入队幂等与冲突 ------------------------------------------------ #
    def test_enqueue_idempotent_same_target(self):
        first = self.enqueue("T9", "P8", message="同一内容")
        second = self.enqueue("T9", "P8", message="同一内容")
        self.assertEqual(first["id"], second["id"])
        with self.assertRaises(HTTPException) as err:
            self.enqueue("T9", "P8", message="不同内容")
        self.assertEqual(err.exception.status_code, 409)

    def test_conflict_rolls_back_and_database_stays_usable(self):
        self.enqueue("T9", "P8", message="原内容")
        # 同编号不同内容触发 409，事务必须回滚，后续连接仍可正常写入。
        with self.assertRaises(HTTPException) as err:
            self.enqueue("T9", "P8", message="冲突内容")
        self.assertEqual(err.exception.status_code, 409)
        follow_up = self.enqueue("T10", "P8", message="后续内容")
        self.assertEqual(follow_up["reference"], "T10")
        self.assertEqual(len(jobs()), 2)

    def test_revoked_then_regranted_delegation_restores_claim(self):
        # 收回后再颁发新委托可恢复领取能力（针对新委托，而非恢复旧资格）。
        first = self.grant("P8", "W1")
        job = self.enqueue("T9", "P8")
        revoke_delegation(first["id"], RevokePayload())
        with self.assertRaises(HTTPException) as err:
            claim(Lease(worker="W1"))
        self.assertEqual(err.exception.status_code, 403)
        self.grant("P8", "W1", ttl=120)
        lease = claim(Lease(worker="W1"))
        self.assertEqual(lease["id"], job["id"])
        self.assertEqual(lease["target"], "P8")


if __name__ == "__main__":
    unittest.main()
