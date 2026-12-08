"""班段复核接口：入库、补交、全批清单、幂等派发与发布。"""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.shiftreview import (
    DispatchResult,
    LateReadingInput,
    OrderDetail,
    OrderSummary,
    ReleaseResult,
    ShiftReviewOrderInput,
)
from src.services import shiftreview

router = APIRouter(prefix="/shift-review", tags=["Shift review"])


@router.post("/orders", response_model=OrderDetail, status_code=201)
def create_order(
    data: ShiftReviewOrderInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    """班段复核入库：每班段至少 4 张标准灯读数，缺数整单暂停，不从别段挪读数。"""
    if not write_allowed(f"shift-create:{user['id']}", 20):
        raise Problem(429, "shift_order_limited", "班段复核单写入配额已达上限。")
    order, _created = shiftreview.create_order(data, user["id"], key)
    return shiftreview.detail(order["id"])


@router.get("/orders", response_model=list[OrderSummary])
def list_orders(
    state: Annotated[str | None, Query(pattern=r"^(paused|ready|released)$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return shiftreview.listing(state, limit, offset)


@router.get("/orders/{order_id}", response_model=OrderDetail)
def order_detail(order_id: UUID, _user=Depends(current_user)):
    """全批复校清单 + 当前零点依据 + 版本留痕，一次查询返回，支撑 3 秒响应目标。"""
    return shiftreview.detail(order_id)


@router.post("/orders/{order_id}/late-readings", response_model=OrderDetail)
def late_readings(
    order_id: UUID,
    data: LateReadingInput,
    user=Depends(require(Role.ANALYST)),
):
    """补交班段标准灯读数并重算依据；与发布并发时行锁串行化，发布快照保持冻结。"""
    shiftreview.submit_late_readings(order_id, data, user["id"])
    return shiftreview.detail(order_id)


@router.post("/orders/{order_id}/recheck-orders", response_model=DispatchResult)
def dispatch_recheck(order_id: UUID, user=Depends(require(Role.ANALYST))):
    """派发复校单。重试不重复派发：同单同灯唯一约束 + ON CONFLICT DO NOTHING。"""
    return shiftreview.dispatch(order_id, user["id"])


@router.post("/orders/{order_id}/release", response_model=ReleaseResult)
def release(order_id: UUID, user=Depends(require(Role.REVIEWER))):
    """审核员发布当前依据快照；重复/并发发布返回同一份冻结快照。"""
    return shiftreview.release(order_id, user["id"])
