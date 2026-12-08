"""班段复核业务服务：入库、补交、依据重算、幂等派发与发布快照。"""
import hashlib
import json
from uuid import uuid4

from psycopg.errors import UniqueViolation

from src.database import pool
from src.domain.shiftreview import basis as domain
from src.errors import Problem
from src.models import audit, shiftreview as model


def _segments_input(conn, order_id):
    """从存储还原 evaluate_order 所需的班段输入。

    标准灯严格按 segment_id 隔离读取，任何统计都只使用本班段读数，绝不跨段挪用。
    """
    result = []
    for segment in model.load_segments(conn, order_id):
        readings = [dict(row) for row in model.load_standard_readings(conn, segment["id"])]
        lamps = [dict(row) for row in model.load_lamps(conn, segment["id"])]
        result.append({
            "segment_code": segment["segment_code"],
            "meter_changed": segment["meter_changed"],
            "readings": readings,
            "lamps": lamps,
        })
    return result


def _recompute(conn, order, trigger, actor):
    """重算零点依据与全批清单，写入新依据版本；任何班段不足则整单 paused。

    已发布单补交时冻结状态不回退：order.state 保持 released，新版本是否可用只记录
    在依据事件自身的 state 中，发布快照仍指向当时版本。
    """
    segments_input = _segments_input(conn, order["id"])
    evaluation = domain.evaluate_order(
        segments_input,
        float(order["recheck_threshold_pct"]),
        list(order["confirmed_fault_ids"]),
        order["current_basis_version"] + 1,
    )
    stored_segments = {row["segment_code"]: row for row in model.load_segments(conn, order["id"])}
    for item in evaluation.segments:
        model.update_segment_basis(
            conn, stored_segments[item.segment_code]["id"],
            item.status, item.reading_count, item.basis,
        )

    snapshot = {
        "basis_version": evaluation.basis_version,
        "threshold_pct": evaluation.threshold_pct,
        "state": evaluation.state,
        "blockers": evaluation.blockers,
        "segments": [
            {"segment_code": item.segment_code, "meter_changed": item.meter_changed,
             "status": item.status, "reading_count": item.reading_count, "basis": item.basis}
            for item in evaluation.segments
        ],
        "manifest": evaluation.manifest,
        "totals": evaluation.totals,
    }
    model.insert_basis_event(
        conn, order["id"], evaluation.basis_version, trigger, evaluation.state, snapshot, actor,
    )
    effective_state = "released" if order["state"] == "released" else evaluation.state
    model.update_order_state(conn, order["id"], effective_state, evaluation.basis_version)
    return evaluation, snapshot


def create_order(data, actor_id, request_key):
    order_id = uuid4()
    with pool.connection() as conn:
        try:
            inserted = model.insert_order(
                conn, order_id, data.name, data.recheck_threshold_pct,
                data.confirmed_fault_ids, actor_id, request_key,
            )
        except UniqueViolation as error:
            # request_key 冲突已被 ON CONFLICT DO NOTHING 吞掉，能抛到这里的只有名称冲突。
            constraint = getattr(error.diag, "constraint_name", "") or ""
            detail = ("该班段复核单名称已存在。" if "name" in constraint
                      else "入库单唯一性约束冲突，请更换名称或 Idempotency-Key。")
            raise Problem(409, "order_name_conflict", detail) from None
        if inserted is None:
            # Idempotency-Key 命中：返回原单，不重建。
            existing = model.find_by_request_key(conn, actor_id, request_key)
            return existing, False
        order = model.lock_order(conn, order_id)
        for segment in data.segments:
            segment_id = model.upsert_segment(
                conn, order_id, segment.segment_code, segment.meter_changed,
            )["id"]
            model.replace_segment_rows(
                conn, segment_id,
                [row.model_dump() for row in segment.standard_readings],
                [row.model_dump() for row in segment.lamps],
            )
        # 首版依据：缺标准灯的班段直接形成 blockers，整单 paused，不挪用别段读数。
        evaluation, _snapshot = _recompute(conn, order, "intake", actor_id)
        audit.record(conn, actor_id, "shift_review.created", order_id, {
            "segments": len(data.segments), "state": evaluation.state,
            "blockers": len(evaluation.blockers),
        })
        order = model.get_order(conn, order_id)
    return order, True


def submit_late_readings(order_id, data, actor_id):
    """补交标准灯读数。

    与发布并发时靠 SELECT ... FOR UPDATE 行锁串行化：已发布单只追加新依据版本，
    冻结的发布快照不变，原单仍可按当时依据查询（shift_basis_events 全量留痕）。
    """
    with pool.connection() as conn:
        order = model.lock_order(conn, order_id)
        if order is None:
            raise Problem(404, "shift_order_missing", "班段复核单不存在。")
        segment = model.get_segment(conn, order_id, data.segment_code, lock=True)
        if segment is None:
            raise Problem(404, "segment_missing", "该入库单内没有此班段。")
        try:
            model.append_standard_readings(
                conn, segment["id"], [row.model_dump() for row in data.readings],
            )
        except UniqueViolation:
            raise Problem(409, "reading_index_conflict", "补交读数的 reading_index 与已有读数冲突。") from None
        evaluation, snapshot = _recompute(conn, order, "late_submission", actor_id)
        audit.record(conn, actor_id, "shift_review.late_readings", order_id, {
            "segment": data.segment_code, "added": len(data.readings),
            "basis_version": evaluation.basis_version, "state": evaluation.state,
        })
        was_released = order["state"] == "released"
        order = model.get_order(conn, order_id)
    return order, snapshot, was_released


def dispatch(order_id, actor_id):
    """依据当前版本清单派发复校单；重试幂等，不重复派发。"""
    with pool.connection() as conn:
        order = model.lock_order(conn, order_id)
        if order is None:
            raise Problem(404, "shift_order_missing", "班段复核单不存在。")
        if order["state"] == "paused":
            raise Problem(409, "order_paused", "标准灯读数不足，整单暂停；补交后再派发复校单。")
        if order["state"] == "released":
            raise Problem(409, "order_released", "发布快照已冻结，不能再派发复校单；如需重发请新建入库单。")
        event = conn.execute(
            "SELECT basis FROM shift_basis_events WHERE shift_order_id=%s AND basis_version=%s",
            (order_id, order["current_basis_version"]),
        ).fetchone()
        manifest = event["basis"]["manifest"]
        dispatched, existing = model.dispatch_recheck(
            conn, order_id, manifest, order["current_basis_version"], actor_id,
        )
        audit.record(conn, actor_id, "shift_review.dispatched", order_id, {
            "dispatched": len(dispatched), "already_existed": existing,
            "basis_version": order["current_basis_version"],
        })
        recheck = model.list_recheck_orders(conn, order_id)
    return {
        "shift_order_id": order_id,
        "basis_version": order["current_basis_version"],
        "state": order["state"],
        "dispatched": len(dispatched),
        "already_existed": existing,
        "recheck_orders": recheck,
    }


def _checksum(snapshot):
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                         default=str).encode()
    return hashlib.sha256(payload).hexdigest()


def release(order_id, actor_id):
    """发布当前依据快照并冻结。

    并发补交在行锁后进入，只产生更新的依据版本，不改动已发布内容；重复发布直接
    返回同一冻结快照，保证“原单按当时依据可查”。
    """
    with pool.connection() as conn:
        order = model.lock_order(conn, order_id)
        if order is None:
            raise Problem(404, "shift_order_missing", "班段复核单不存在。")
        if order["state"] == "paused":
            raise Problem(409, "order_paused", "依据不足的暂停单不能发布；先补交标准灯读数。")
        if order["state"] == "released":
            snapshot = order["released_basis"]
            return _release_payload(order, snapshot)
        event = conn.execute(
            "SELECT basis FROM shift_basis_events WHERE shift_order_id=%s AND basis_version=%s",
            (order_id, order["current_basis_version"]),
        ).fetchone()
        snapshot = dict(event["basis"])
        snapshot["dataset_sha256"] = _checksum(snapshot)
        model.mark_released(conn, order_id, snapshot)
        # 发布不产生新依据版本：冻结快照即当前版本，留痕走 audit_events，
        # shift_basis_events 仍完整保留 intake/late_submission 的每次依据变化。
        audit.record(conn, actor_id, "shift_review.released", order_id, {
            "basis_version": order["current_basis_version"],
            "dataset_sha256": snapshot["dataset_sha256"],
        })
        order = model.get_order(conn, order_id)
    return _release_payload(order, snapshot)


def _release_payload(order, snapshot):
    return {
        "release_id": order["id"],
        "state": "released",
        "released_at": order["released_at"],
        "basis_version": snapshot["basis_version"],
        "dataset_sha256": snapshot["dataset_sha256"],
        "basis_snapshot": snapshot,
        "manifest": snapshot["manifest"],
        "totals": snapshot["totals"],
    }


def detail(order_id):
    with pool.connection() as conn:
        order = model.get_order(conn, order_id)
        if order is None:
            raise Problem(404, "shift_order_missing", "班段复核单不存在。")
        segments = model.load_segments(conn, order_id)
        events = model.list_basis_events(conn, order_id)
        recheck = model.list_recheck_orders(conn, order_id)
        event = conn.execute(
            "SELECT basis FROM shift_basis_events WHERE shift_order_id=%s AND basis_version=%s",
            (order_id, order["current_basis_version"]),
        ).fetchone()
        # 清单与依据已在计算时预计算并冻结为 JSONB 快照，读取路径无逐行计算，
        # 四个班段并发查询也只命中少量索引行，保证 3 秒响应目标。
        current = event["basis"] if event else {"manifest": [], "totals": {}, "blockers": []}
    return {
        **{key: order[key] for key in (
            "id", "name", "state", "recheck_threshold_pct", "confirmed_fault_ids",
            "current_basis_version", "created_at", "updated_at", "released_at")},
        "blockers": current.get("blockers", []),
        "segments": [
            {"segment_code": row["segment_code"], "meter_changed": row["meter_changed"],
             "status": row["status"], "reading_count": row["reading_count"], "basis": row["basis"]}
            for row in segments
        ],
        "manifest": current.get("manifest", []),
        "totals": current.get("totals", {}),
        "basis_events": [dict(row) for row in events],
        "recheck_orders": [dict(row) for row in recheck],
    }


def listing(state, limit, offset):
    with pool.connection() as conn:
        return model.list_orders(conn, state, limit, offset)
