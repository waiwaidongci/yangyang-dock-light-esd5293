"""班段复核领域逻辑单测：零点拟合、换表检测、双基准分类与整单暂停。"""
import math

import pytest

from src.domain.shiftreview.basis import (
    CHANGE_STD_FACTOR,
    MIN_STANDARD_READINGS,
    BasisError,
    classify_lamp,
    detect_meter_change,
    evaluate_order,
    evaluate_segment,
    fit_zero_basis,
)


def make_pairs(n=6, intercept=0.0, gain=1.0, seed_std=100.0, jitter=0.0):
    pairs = []
    for i in range(n):
        standard = seed_std + i * 25.0
        measured = gain * standard + intercept + (jitter if i % 2 else -jitter)
        pairs.append((standard, measured))
    return pairs


def test_fit_zero_basis_recovers_intercept_and_gain():
    pairs = make_pairs(intercept=12.5, gain=1.04)
    basis = fit_zero_basis(pairs)
    assert basis["reading_count"] == 6
    assert math.isclose(basis["intercept_lux"], 12.5, abs_tol=1e-6)
    assert math.isclose(basis["gain"], 1.04, abs_tol=1e-9)
    assert basis["r_squared"] == pytest.approx(1.0, abs=1e-9)
    assert basis["rmse_lux"] == pytest.approx(0.0, abs=1e-9)


def test_fit_zero_basis_requires_four_readings():
    with pytest.raises(BasisError) as exc:
        fit_zero_basis(make_pairs(n=3))
    assert exc.value.code == "insufficient_standard_readings"


def test_fit_zero_basis_requires_distinct_standards():
    pairs = [(100.0, 110.0)] * MIN_STANDARD_READINGS
    with pytest.raises(BasisError) as exc:
        fit_zero_basis(pairs)
    assert exc.value.code == "standard_points_collinear"


def test_detect_change_unknown_time_finds_cut_on_step():
    pre = make_pairs(n=6, intercept=0.0)
    post = make_pairs(n=6, intercept=40.0)
    pairs = pre + post
    cut, score = detect_meter_change(pairs)
    assert cut == 6
    assert score >= CHANGE_STD_FACTOR


def test_detect_change_returns_none_without_step():
    pairs = make_pairs(n=12, jitter=1.2)
    cut, score = detect_meter_change(pairs)
    assert cut is None
    assert score == 0.0


def test_detect_change_needs_four_on_each_side():
    # 样本总量不足两侧各 4 张时，根本不存在候选分界。
    pairs = make_pairs(n=4, intercept=0.0) + make_pairs(n=2, intercept=50.0)
    cut, _ = detect_meter_change(pairs)
    assert cut is None


def test_changed_segment_pauses_when_true_cut_leaves_short_side():
    # 真实换表点左侧只有 3 张：候选窗口的最早分界也在 4，统计漂移无法落在合法位置，
    # 双基准不成立 -> 整单暂停等待补交，而不是用凑出来的分界强行标定。
    readings = [
        {"reading_index": i, "phase": "unknown", "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(make_pairs(n=3, intercept=0.0) + make_pairs(n=5, intercept=50.0))
    ]
    lamps = [{"lamp_id": "L1", "reference_lux": 150.0, "measured_lux": 151.0}]
    evaluation = evaluate_segment("last-shift", True, readings, lamps)
    assert evaluation.status == "insufficient"
    assert evaluation.blockers
    assert evaluation.blockers[0]["code"] == "meter_change_point_unknown"


def test_evaluate_changed_segment_dual_basis_classifies_sixteen_lamps():
    # 换表前仪表零位 0，换表后零位 +30 lux（整体抬升），时刻未标注。
    readings = [
        {"reading_index": i, "phase": "unknown",
         "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(make_pairs(n=6, intercept=0.0) + make_pairs(n=6, intercept=30.0))
    ]
    lamps = []
    # 6 盏已确认故障：残差在两基准下都严重超差。
    for i in range(6):
        ref = 150.0 + i * 10
        lamps.append({"lamp_id": f"fault-{i}", "reference_lux": ref, "measured_lux": ref * 1.30})
    # 9 盏正常灯：按换表后仪表读数会整体偏高，按换表前基准看“超差”。
    for i in range(9):
        ref = 160.0 + i * 8
        lamps.append({"lamp_id": f"normal-{i}", "reference_lux": ref, "measured_lux": ref + 30.0})
    # 1 盏换表后变暗：只在后基准超差（-8.5%），前基准 -7% 在门槛内。
    lamps.append({"lamp_id": "dim-1", "reference_lux": 200.0, "measured_lux": 200.0 + 30.0 - 17.0})

    evaluation = evaluate_segment("last-shift", True, readings, lamps)
    assert evaluation.status == "dual_basis"
    assert evaluation.basis["bases"]["change_point"]["detected"] is True
    assert evaluation.basis["bases"]["pre"]["intercept_lux"] == pytest.approx(0.0, abs=1e-6)
    assert evaluation.basis["bases"]["post"]["intercept_lux"] == pytest.approx(30.0, abs=1e-6)

    by_id = {row["lamp_id"]: row for row in evaluation.lamps}
    # 正常灯：前基准残差显著超差，后基准残差≈0。
    normal = by_id["normal-0"]
    assert normal["pre_relative_error_pct"] > 8.0
    assert abs(normal["post_relative_error_pct"]) < 1e-6
    # 变暗灯：后基准残差为负且超差，前基准正常。
    dim = by_id["dim-1"]
    assert dim["post_relative_error_pct"] < -8.0
    assert abs(dim["pre_relative_error_pct"]) < 8.0


def test_classify_lamp_matrix():
    faults = {"fault-0"}
    threshold = 8.0
    cases = [
        # lamp_id, pre_err, post_err, expected, dispatch
        ("fault-0", 50.0, 40.0, "confirmed_fault", True),
        ("dual", 20.0, -15.0, "dual_basis_outlier", True),
        ("pre-only", 18.75, 0.0, "pre_change_only", False),
        ("dim", 1.0, -9.0, "post_change_dimming", True),
        ("ok", 2.0, -1.0, "normal", False),
    ]
    for lamp_id, pre_err, post_err, expected, dispatch in cases:
        verdict = classify_lamp(
            "last-shift",
            {"lamp_id": lamp_id, "pre_relative_error_pct": pre_err,
             "post_relative_error_pct": post_err},
            threshold, faults, True,
        )
        assert verdict.classification == expected
        assert verdict.dispatch_recheck == dispatch


def test_changed_segment_rejects_mixed_labeled_and_unknown_phases():
    readings = [
        {"reading_index": i, "phase": ("pre" if i < 6 else "unknown"),
         "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(make_pairs(n=6, intercept=0.0) + make_pairs(n=6, intercept=30.0))
    ]
    lamps = [{"lamp_id": "L1", "reference_lux": 150.0, "measured_lux": 151.0}]
    evaluation = evaluate_segment("last-shift", True, readings, lamps)
    assert evaluation.status == "insufficient"
    assert evaluation.blockers[0]["code"] == "phase_mixed_with_unknown"


def test_evaluate_order_pauses_when_one_segment_short_and_never_borrows():
    good_readings = [
        {"reading_index": i, "phase": "unknown", "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(make_pairs(n=5))
    ]
    short_readings = [
        {"reading_index": i, "phase": "unknown", "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(make_pairs(n=3))
    ]
    lamps = [{"lamp_id": "L1", "reference_lux": 120.0, "measured_lux": 121.0}]
    segments = [
        {"segment_code": "S1", "meter_changed": False, "readings": good_readings, "lamps": lamps},
        {"segment_code": "S2", "meter_changed": False, "readings": short_readings, "lamps": lamps},
    ]
    result = evaluate_order(segments, 8.0, [], 1)
    assert result.state == "paused"
    assert len(result.blockers) == 1
    assert result.blockers[0]["segment_code"] == "S2"
    assert result.blockers[0]["code"] == "insufficient_standard_readings"
    # 暂停单不生成任何派发项。
    assert result.totals["recheck"] == 0


def test_evaluate_order_ready_with_four_segments_and_full_manifest():
    segments = []
    for code in ("A", "B", "C", "D"):
        readings = [
            {"reading_index": i, "phase": "unknown", "standard_lux": std, "measured_lux": meas}
            for i, (std, meas) in enumerate(make_pairs(n=4))
        ]
        lamps = [{"lamp_id": f"{code}-L{i}", "reference_lux": 150.0, "measured_lux": 150.5 + i}
                 for i in range(4)]
        segments.append({"segment_code": code, "meter_changed": False,
                         "readings": readings, "lamps": lamps})
    result = evaluate_order(segments, 8.0, [], 1)
    assert result.state == "ready"
    assert result.blockers == []
    assert result.totals["lamps"] == 16
    assert all(row["classification"] == "normal" for row in result.manifest)
