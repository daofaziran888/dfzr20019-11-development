"""目标平台投递委派与可核对交接队列。

按目标平台（target）与有效期给发送节点（worker）委派投递许可：
- 管理员通过 /api/dispatch/delegations 颁发、查看与收回委托；
- 节点只能领取持有有效委托的目标下的投递；
- 实际出站时再次用“指定目标发送许可”决定继续投递或交回队列；
- 收回委托后未出站的领取产生可核对的交回结果，已出站的仍可确认外部回执；
- 已撤权节点对历史单与迟到回执只能读回原结果，不能恢复已收回的领取资格；
- 同一批次（reference）按目标独立，跨目标不共享许可，且每批只有一次外部确认。

为兼容既有调用，未携带 target 的投递沿用旧的单队列语义（不做目标许可校验）。
"""
from __future__ import annotations

from app.dispatch_feature.models import (
    Delegation,
    Delivery,
    HandbackNote,
    Lease,
    Receipt,
    RevokePayload,
    RevokeResult,
)
from app.dispatch_feature.router import (
    acknowledge,
    claim,
    enqueue,
    get_job,
    jobs,
    revoke_delegation,
    router,
)

__all__ = [
    "router",
    "Delivery",
    "Delegation",
    "HandbackNote",
    "Lease",
    "Receipt",
    "RevokePayload",
    "RevokeResult",
    "enqueue",
    "claim",
    "acknowledge",
    "jobs",
    "get_job",
    "revoke_delegation",
]
