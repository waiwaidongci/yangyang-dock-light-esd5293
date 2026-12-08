"""端到端测试：入库暂停/补交、零点依据、16 盏分类、幂等派发、发布冻结与并发性能。"""
import threading
import time
import uuid

from tests.factories import build_payload


def _unique_name(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_intake_pauses_when_segment_short_then_late_readings_resume(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("paused"), short_segment=True)
    created = client.post("/api/shift-review/orders", json=payload, headers=headers)
    assert created.status_code == 201, created.text
    order = created.json()
    assert order["state"] == "paused"
    assert len(order["blockers"]) == 1
    assert order["blockers"][0]["segment_code"] == "S2"
    order_id = order["id"]

    # 暂停单不能派发，也不能发布。
    blocked_dispatch = client.post(f"/api/shift-review/orders/{order_id}/recheck-orders", headers=headers)
    assert blocked_dispatch.status_code == 409
    assert blocked_dispatch.json()["code"] == "order_paused"
    blocked_release = client.post(f"/api/shift-review/orders/{order_id}/release", headers=auth_headers("reviewer"))
    assert blocked_release.status_code == 409

    # 补交 S2 读数（补足 4 张），整单恢复 ready，且读数只进 S2，没有跨段挪用。
    late = {
        "segment_code": "S2",
        "readings": [
            {"reading_index": 3, "phase": "unknown", "standard_lux": 175.0, "measured_lux": 177.0},
        ],
    }
    resumed = client.post(
        f"/api/shift-review/orders/{order_id}/late-readings", json=late, headers=headers,
    )
    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["state"] == "ready"
    assert body["blockers"] == []
    assert body["current_basis_version"] == 2
    events = body["basis_events"]
    assert [event["trigger"] for event in events] == ["intake", "late_submission"]
    # S2 读数数量从 3 变为 4，其他班段不受影响。
    counts = {row["segment_code"]: row["reading_count"] for row in body["segments"]}
    assert counts == {"S1": 4, "S2": 4, "S3": 4, "S4": 12}


def test_full_batch_manifest_zero_basis_and_sixteen_lamp_classification(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("full"))
    response = client.post("/api/shift-review/orders", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    order = response.json()
    assert order["state"] == "ready"

    # 本批零点依据：换表段同时给出 pre/post 两套截距与增益。
    s4 = next(row for row in order["segments"] if row["segment_code"] == "S4")
    assert s4["status"] == "dual_basis"
    bases = s4["basis"]["bases"]
    assert abs(bases["pre"]["intercept_lux"]) < 1e-6
    assert abs(bases["post"]["intercept_lux"] - 30.0) < 1e-6
    assert bases["change_point"]["detected"] is True
    assert bases["change_point"]["reading_index"] == 6

    manifest = {row["lamp_id"]: row for row in order["manifest"]}
    # 全批 28 盏（三段各 4 + 末班 16）；末班 16 盏分类满足业务口径。
    assert order["totals"]["lamps"] == 28
    for i in range(6):
        row = manifest[f"fault-{i}"]
        assert row["classification"] == "confirmed_fault"
        assert row["dispatch_recheck"] is True
    for i in range(9):
        row = manifest[f"normal-{i}"]
        assert row["classification"] == "pre_change_only"
        assert row["dispatch_recheck"] is False
        assert row["pre_relative_error_pct"] > 8.0
        assert abs(row["post_relative_error_pct"]) < 1e-6
    dim = manifest["dim-1"]
    assert dim["classification"] == "post_change_dimming"
    assert dim["dispatch_recheck"] is True
    assert dim["post_relative_error_pct"] <= -8.0
    # 复校总数 = 6 故障 + 1 变暗 = 7；10 盏“白跑”被豁免（9 正常 + 0 额外，口径见断言）。
    assert order["totals"]["recheck"] == 7
    assert order["totals"]["confirmed_fault"] == 6
    assert order["totals"]["post_change_dimming"] == 1
    assert order["totals"]["pre_change_only"] == 9


def test_dispatch_is_idempotent_and_never_duplicates(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("dispatch"))
    order_id = client.post(
        "/api/shift-review/orders", json=payload, headers=headers,
    ).json()["id"]

    first = client.post(f"/api/shift-review/orders/{order_id}/recheck-orders", headers=headers)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["dispatched"] == 7
    assert first_body["already_existed"] == 0

    # 重试：不重复派发，返回同一批复校单。
    second = client.post(f"/api/shift-review/orders/{order_id}/recheck-orders", headers=headers)
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["dispatched"] == 0
    assert second_body["already_existed"] == 7
    first_ids = {row["id"] for row in first_body["recheck_orders"]}
    second_ids = {row["id"] for row in second_body["recheck_orders"]}
    assert first_ids == second_ids


def test_idempotency_key_reuses_order(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("idempotent"))
    key = uuid.uuid4().hex
    first = client.post(
        "/api/shift-review/orders", json=payload, headers={**headers, "Idempotency-Key": key},
    )
    second = client.post(
        "/api/shift-review/orders", json=payload, headers={**headers, "Idempotency-Key": key},
    )
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]


def test_release_freezes_snapshot_and_concurrent_late_submission_keeps_it(client, auth_headers):
    analyst = auth_headers("analyst")
    reviewer = auth_headers("reviewer")
    payload = build_payload(_unique_name("release"))
    order_id = client.post("/api/shift-review/orders", json=payload, headers=analyst).json()["id"]

    release_body = client.post(f"/api/shift-review/orders/{order_id}/release", headers=reviewer)
    assert release_body.status_code == 200, release_body.text
    released = release_body.json()
    frozen_version = released["basis_version"]
    frozen_checksum = released["dataset_sha256"]
    assert len(frozen_checksum) == 64

    # 发布后补交：行锁串行化，冻结快照不变，新版本只追加留痕。
    late = {"segment_code": "S1", "readings": [
        {"reading_index": 90, "phase": "unknown", "standard_lux": 300.0, "measured_lux": 302.0}]}
    after = client.post(
        f"/api/shift-review/orders/{order_id}/late-readings", json=late, headers=analyst,
    ).json()
    assert after["state"] == "released"
    assert after["current_basis_version"] == frozen_version + 1

    again = client.post(f"/api/shift-review/orders/{order_id}/release", headers=reviewer).json()
    assert again["basis_version"] == frozen_version
    assert again["dataset_sha256"] == frozen_checksum
    # 原单按当时依据可查：依据事件保留 intake/补交，发布动作在 audit_events 留痕。
    triggers = [event["trigger"] for event in after["basis_events"]]
    assert triggers == ["intake", "late_submission"]
    audit_rows = client.get("/api/audit", headers=reviewer).json()
    assert any(row["action"] == "shift_review.released" and row["resource"] == order_id
               for row in audit_rows)

    # 冻结后禁止再派发，避免按新依据重复生成复校单。
    forbidden = client.post(f"/api/shift-review/orders/{order_id}/recheck-orders", headers=analyst)
    assert forbidden.status_code == 409
    assert forbidden.json()["code"] == "order_released"


def test_role_guard_on_release(client, auth_headers):
    analyst = auth_headers("analyst")
    payload = build_payload(_unique_name("rbac"))
    order_id = client.post("/api/shift-review/orders", json=payload, headers=analyst).json()["id"]
    denied = client.post(f"/api/shift-review/orders/{order_id}/release", headers=analyst)
    assert denied.status_code == 403


def test_request_validation_rejects_unknown_fault_and_duplicate_lamp(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("invalid-fault"))
    payload["confirmed_fault_ids"] = ["ghost-lamp"]
    response = client.post("/api/shift-review/orders", json=payload, headers=headers)
    assert response.status_code == 422

    payload = build_payload(_unique_name("duplicate-lamp"))
    payload["segments"][1]["lamps"][0]["lamp_id"] = payload["segments"][0]["lamps"][0]["lamp_id"]
    response = client.post("/api/shift-review/orders", json=payload, headers=headers)
    assert response.status_code == 422


def test_labeled_pre_post_readings_bypass_detection_and_still_build_dual_basis(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("labeled"), label_phases=True)
    order = client.post("/api/shift-review/orders", json=payload, headers=headers).json()
    assert order["state"] == "ready"
    s4 = next(row for row in order["segments"] if row["segment_code"] == "S4")
    assert s4["status"] == "dual_basis"
    # 已标注前后时直接分组标定，不再写自动检测结果。
    assert "change_point" not in s4["basis"]["bases"]
    assert abs(s4["basis"]["bases"]["pre"]["intercept_lux"]) < 1e-6
    assert abs(s4["basis"]["bases"]["post"]["intercept_lux"] - 30.0) < 1e-6


def test_concurrent_late_submission_and_release_serialize_without_losing_snapshot(client, auth_headers):
    analyst = auth_headers("analyst")
    reviewer = auth_headers("reviewer")
    payload = build_payload(_unique_name("concurrent"))
    order_id = client.post("/api/shift-review/orders", json=payload, headers=analyst).json()["id"]
    errors, versions = [], []

    def submit_late():
        try:
            response = client.post(
                f"/api/shift-review/orders/{order_id}/late-readings",
                json={"segment_code": "S1", "readings": [
                    {"reading_index": 91, "phase": "unknown",
                     "standard_lux": 320.0, "measured_lux": 322.5}]},
                headers=analyst,
            )
            versions.append(("late", response.status_code, response.json().get("current_basis_version")))
        except Exception as exc:  # pragma: no cover - 并发失败需要显式暴露
            errors.append(exc)

    def publish():
        try:
            response = client.post(f"/api/shift-review/orders/{order_id}/release", headers=reviewer)
            body = response.json()
            versions.append(("release", response.status_code, body.get("basis_version")))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=submit_late), threading.Thread(target=publish)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert all(status == 200 for _, status, _ in versions)
    detail = client.get(f"/api/shift-review/orders/{order_id}", headers=analyst).json()
    # 无论谁先拿到锁，最终都同时满足：发布快照冻结、补交依据版本可查。
    assert detail["state"] == "released"
    assert detail["current_basis_version"] >= 2
    release_body = client.post(f"/api/shift-review/orders/{order_id}/release", headers=reviewer).json()
    assert release_body["basis_version"] <= detail["current_basis_version"]
    assert len(release_body["dataset_sha256"]) == 64


def test_manifest_endpoint_under_three_seconds_with_four_concurrent_segments(client, auth_headers):
    headers = auth_headers("analyst")
    payload = build_payload(_unique_name("perf"))
    order_id = client.post("/api/shift-review/orders", json=payload, headers=headers).json()["id"]

    results = []
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait()
        start = time.perf_counter()
        response = client.get(f"/api/shift-review/orders/{order_id}", headers=headers)
        elapsed = time.perf_counter() - start
        results.append((response.status_code, elapsed, len(response.json()["manifest"])))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 4
    assert all(status == 200 for status, _, _ in results)
    assert all(rows == 28 for _, _, rows in results)
    worst = max(elapsed for _, elapsed, _ in results)
    assert worst < 3.0, f"四个班段并发清单响应 {worst:.3f}s 超过 3 秒"
