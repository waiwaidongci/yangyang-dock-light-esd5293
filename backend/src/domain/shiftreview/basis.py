"""班段复核零点依据与换表双基准判定（纯函数，不接触存储）。

业务背景
--------
末班段换表后后段 16 盏照度整体抬升，其中 6 盏已确认灯体故障。换表时刻未记录：
只按换表前标准灯处理会让 10 盏正常灯白跑；只按换表后读数处理又可能漏掉变暗的灯。
因此每个班段用标准灯读数标定仪表零位（截距 b0）与增益（斜率 b1）；换表段在
读数未标注前后时检测标准化均值漂移，形成 pre/post 两套依据同时评估每一盏灯。

测量模型
--------
仪表示值 measured = b1 * true_lux + b0，标准灯的 true_lux 已知，故可拟合 b0/b1。
灯体在恒定夹具下的期望照度由 reference_lux 给出，校正示值
calibrated = (measured - b0) / b1，归一化残差
relative_error_pct = (calibrated - reference_lux) / reference_lux * 100。

依据均以版本快照落库；本模块只负责计算与分类，不含任何 IO。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from src.domain.numeric import number

# 每段至少 4 张标准灯读数，少一张整单暂停，且不从别段挪读数（统计按 segment 隔离）。
MIN_STANDARD_READINGS = 4
# 线性标定至少需要两个不同标准照度点，否则无法区分零位与增益。
MIN_DISTINCT_STANDARDS = 2
# 换表分界检测：标准化均值漂移超过该倍数才认定换表，避免把普通波动误判为换表。
CHANGE_STD_FACTOR = 3.0
# 分界点两侧都至少保留 4 张读数；不满足则换表依据不成立，整单暂停等待补交。
MIN_PHASE_READINGS = 4


class BasisError(ValueError):
    """零点依据无法成立时抛出，携带机器可读的 code 与班段编号。"""

    def __init__(self, code: str, detail: str, segment_code: str | None = None):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.segment_code = segment_code


def _finite_pairs(pairs):
    cleaned = []
    for standard, measured in pairs:
        if not (math.isfinite(standard) and math.isfinite(measured)):
            raise BasisError("non_finite_reading", "标准灯读数包含非有限数值。")
        cleaned.append((float(standard), float(measured)))
    return cleaned


def fit_zero_basis(pairs, *, phase: str | None = None):
    """用标准灯 (标准照度, 仪表示值) 做最小二乘线性标定。

    模型 measured = b1 * standard + b0。b0 即仪表零位（standard=0 时的示值），
    b1 为增益。返回零位、增益、残差统计与样本量，字段全部可追溯并入快照。
    """
    pairs = _finite_pairs(pairs)
    count = len(pairs)
    if count < MIN_STANDARD_READINGS:
        raise BasisError(
            "insufficient_standard_readings",
            f"班段标准灯读数仅 {count} 张，至少需要 {MIN_STANDARD_READINGS} 张；整单暂停，不从别段挪读数。",
        )
    standards = {standard for standard, _ in pairs}
    if len(standards) < MIN_DISTINCT_STANDARDS:
        raise BasisError(
            "standard_points_collinear",
            f"标准照度至少需要 {MIN_DISTINCT_STANDARDS} 个不同点才能标定零位与增益，当前 {len(standards)} 个。",
        )
    mean_x = sum(x for x, _ in pairs) / count
    mean_y = sum(y for _, y in pairs) / count
    sxx = sum((x - mean_x) ** 2 for x, _ in pairs)
    if sxx <= 0:
        raise BasisError("standard_points_collinear", "标准照度没有离散度，无法拟合标定线。")
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    b1 = sxy / sxx
    if not math.isfinite(b1) or abs(b1) < 1e-9:
        raise BasisError("degenerate_gain", "标定增益异常，标准灯读数无法构成有效零点依据。")
    b0 = mean_y - b1 * mean_x
    residuals = [y - (b0 + b1 * x) for x, y in pairs]
    rmse = math.sqrt(sum(r * r for r in residuals) / count)
    syy = sum((y - mean_y) ** 2 for _, y in pairs)
    r_squared = 1.0 - sum(r * r for r in residuals) / syy if syy > 0 else 0.0
    return {
        "phase": phase,
        "reading_count": count,
        "intercept_lux": number(b0),
        "gain": number(b1),
        "rmse_lux": number(rmse),
        "r_squared": number(r_squared),
        "standard_min": number(min(standards)),
        "standard_max": number(max(standards)),
    }


def detect_meter_change(pairs):
    """换表时刻未记录时，在标准灯读数序列中检测换表分界。

    直接比较示值会被标准照度本身的离散度淹没，因此先对全部读数做一次全局 OLS
    标定，取残差 r_i = measured - (b1*standard + b0)，再在残差序列上找均值阶跃。
    每个候选分界用 Welch t 统计量 |mean_r - mean_l| / sqrt(var_l/n_l + var_r/n_r)
    衡量漂移，取最大且超过 CHANGE_STD_FACTOR 的位置（纯阶跃、组内无波动时统计量
    趋于无穷，仍可检出）。两侧各需 >= MIN_PHASE_READINGS。
    返回 (分界点下标, 漂移统计量)；未检出返回 (None, 0.0)。
    """
    pairs = _finite_pairs(pairs)
    count = len(pairs)
    if count < MIN_PHASE_READINGS * 2:
        return None, 0.0
    mean_x = sum(x for x, _ in pairs) / count
    mean_y = sum(y for _, y in pairs) / count
    sxx = sum((x - mean_x) ** 2 for x, _ in pairs)
    if sxx <= 1e-12:
        return None, 0.0
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in pairs)
    b1 = sxy / sxx
    b0 = mean_y - b1 * mean_x
    residuals = [y - (b0 + b1 * x) for x, y in pairs]

    best_index, best_score = None, 0.0
    for cut in range(MIN_PHASE_READINGS, count - MIN_PHASE_READINGS + 1):
        left, right = residuals[:cut], residuals[cut:]
        n_l, n_r = len(left), len(right)
        mean_l = sum(left) / n_l
        mean_r = sum(right) / n_r
        var_l = sum((v - mean_l) ** 2 for v in left) / (n_l - 1)
        var_r = sum((v - mean_r) ** 2 for v in right) / (n_r - 1)
        se = math.sqrt(var_l / n_l + var_r / n_r)
        if se < 1e-12:
            score = float("inf") if abs(mean_r - mean_l) > 1e-9 else 0.0
        else:
            score = abs(mean_r - mean_l) / se
        if score > best_score:
            best_index, best_score = cut, score
    if best_index is not None and best_score >= CHANGE_STD_FACTOR:
        stored_score = number(best_score) if math.isfinite(best_score) else 1e9
        return best_index, stored_score
    return None, 0.0


def calibrated_lux(basis, measured_lux):
    """依据零点依据把仪表示值校正为估计真值。"""
    value = (float(measured_lux) - basis["intercept_lux"]) / basis["gain"]
    return number(value) if math.isfinite(value) else None


def relative_error_pct(basis, measured_lux, reference_lux):
    """校正示值相对夹具参考照度的归一化残差（百分比）。"""
    corrected = calibrated_lux(basis, measured_lux)
    if corrected is None or corrected <= 0 or not reference_lux:
        return None
    return number((corrected - float(reference_lux)) / float(reference_lux) * 100.0)


@dataclass
class SegmentEvaluation:
    segment_code: str
    meter_changed: bool
    status: str
    reading_count: int
    basis: dict
    lamps: list[dict] = field(default_factory=list)
    blockers: list[dict] = field(default_factory=list)


def evaluate_segment(segment_code, meter_changed, readings, lamps):
    """计算单个班段的依据状态与每盏灯在可用依据下的残差。

    readings: [{"reading_index", "phase", "standard_lux", "measured_lux"}]
    lamps:    [{"lamp_id", "reference_lux", "measured_lux"}]
    返回 SegmentEvaluation；标准灯不足时 status=insufficient 并带 blockers，不抛异常，
    由整单汇总决定 paused（任何一段 insufficient 即整单暂停）。
    """
    ordered = sorted(readings, key=lambda row: row["reading_index"])
    pairs = [(row["standard_lux"], row["measured_lux"]) for row in ordered]
    blockers = []
    bases = {}
    status = "insufficient"

    if not meter_changed:
        try:
            bases["single"] = fit_zero_basis(pairs, phase="single")
            status = "single_basis"
        except BasisError as error:
            blockers.append({"segment_code": segment_code, "code": error.code, "detail": error.detail})
    else:
        labeled_pre = [row for row in ordered if row["phase"] == "pre"]
        labeled_post = [row for row in ordered if row["phase"] == "post"]
        unknown = [row for row in ordered if row["phase"] == "unknown"]
        if labeled_pre or labeled_post:
            if unknown:
                blockers.append({
                    "segment_code": segment_code, "code": "phase_mixed_with_unknown",
                    "detail": "换表段的标准灯读数要么全部标注 pre/post，要么全部不标注由系统检测换表点，不能混用。",
                })
            else:
                # 已标注前后：两侧各自独立标定，缺一侧或不足 4 张即暂停，不互相挪读数。
                try:
                    bases["pre"] = fit_zero_basis(
                        [(row["standard_lux"], row["measured_lux"]) for row in labeled_pre], phase="pre",
                    )
                    bases["post"] = fit_zero_basis(
                        [(row["standard_lux"], row["measured_lux"]) for row in labeled_post], phase="post",
                    )
                    status = "dual_basis"
                except BasisError as error:
                    blockers.append({"segment_code": segment_code, "code": error.code,
                                     "detail": f"换表段标注依据不足：{error.detail}"})
        else:
            # 换表时刻没记：自动检测分界，两侧各 >=4 张双基准才成立。
            cut, score = detect_meter_change(pairs)
            if cut is None:
                blockers.append({
                    "segment_code": segment_code, "code": "meter_change_point_unknown",
                    "detail": "换表段未能从标准灯序列检出满足两侧各 "
                              f"{MIN_PHASE_READINGS} 张的换表分界；整单暂停，请补交带 pre/post 标注的读数。",
                })
            else:
                try:
                    bases["pre"] = fit_zero_basis(pairs[:cut], phase="pre")
                    bases["post"] = fit_zero_basis(pairs[cut:], phase="post")
                    status = "dual_basis"
                    bases["change_point"] = {
                        "reading_index": ordered[cut]["reading_index"],
                        "standardized_shift": score,
                        "detected": True,
                    }
                except BasisError as error:
                    blockers.append({"segment_code": segment_code, "code": error.code, "detail": error.detail})

    lamp_results = []
    for lamp in lamps:
        entry = {
            "lamp_id": lamp["lamp_id"],
            "reference_lux": number(lamp["reference_lux"]),
            "measured_lux": number(lamp["measured_lux"]),
        }
        for name, basis in bases.items():
            if name == "change_point":
                continue
            entry[f"{name}_calibrated_lux"] = calibrated_lux(basis, lamp["measured_lux"])
            entry[f"{name}_relative_error_pct"] = relative_error_pct(
                basis, lamp["measured_lux"], lamp["reference_lux"],
            )
        lamp_results.append(entry)

    return SegmentEvaluation(
        segment_code=segment_code,
        meter_changed=meter_changed,
        status=status,
        reading_count=len(ordered),
        basis={"bases": bases, "blockers": blockers},
        lamps=lamp_results,
        blockers=blockers,
    )


@dataclass
class Classification:
    lamp_id: str
    segment_code: str
    classification: str
    dispatch_recheck: bool
    pre_error_pct: float | None
    post_error_pct: float | None
    reason: str


# 全批复校清单的四种分类。
CONFIRMED_FAULT = "confirmed_fault"
DUAL_BASIS_OUTLIER = "dual_basis_outlier"
POST_CHANGE_DIMMING = "post_change_dimming"
PRE_CHANGE_ONLY = "pre_change_only"
NORMAL = "normal"


def classify_lamp(segment_code, lamp, threshold_pct, confirmed_fault_ids, dual_basis):
    """按双基准/单基准结果给单盏灯分类，决定是否派发复校单。

    dual_basis=True 时同时看 pre/post 残差：
      - 两基准都超差         -> dual_basis_outlier（真异常，复校）
      - 仅换表前超差、换表后正常 -> pre_change_only（换表抬升解释，10 盏正常灯免白跑）
      - 仅换表后超差         -> post_change_dimming（捕获已经变暗的灯，复校）
      - 都正常               -> normal
    已确认灯体故障（6 盏）无论统计结果如何，强制 confirmed_fault 复校。
    """
    lamp_id = lamp["lamp_id"]
    pre_error = lamp.get("pre_relative_error_pct")
    post_error = lamp.get("post_relative_error_pct")
    if not dual_basis:
        pre_error = post_error = lamp.get("single_relative_error_pct")

    def over(value):
        return value is not None and abs(value) >= threshold_pct

    pre_over, post_over = over(pre_error), over(post_error)
    if lamp_id in confirmed_fault_ids:
        return Classification(lamp_id, segment_code, CONFIRMED_FAULT, True, pre_error, post_error,
                              "已确认灯体故障，强制复校。")
    if not dual_basis:
        if post_over:
            return Classification(lamp_id, segment_code, DUAL_BASIS_OUTLIER, True, pre_error, post_error,
                                  "单基准班段残差超差，派发复校。")
        return Classification(lamp_id, segment_code, NORMAL, False, pre_error, post_error,
                              "残差在门槛内，无需复校。")
    if pre_over and post_over:
        return Classification(lamp_id, segment_code, DUAL_BASIS_OUTLIER, True, pre_error, post_error,
                              "换表前后两套依据均超差，属灯体异常而非换表抬升，派发复校。")
    if pre_over and not post_over:
        return Classification(lamp_id, segment_code, PRE_CHANGE_ONLY, False, pre_error, post_error,
                              "仅换表前依据超差、换表后恢复正常，判定为换表抬升假象，免复校。")
    if not pre_over and post_over:
        return Classification(lamp_id, segment_code, POST_CHANGE_DIMMING, True, pre_error, post_error,
                              "换表后依据单独检出超差，捕获换表后变暗的灯，派发复校。")
    return Classification(lamp_id, segment_code, NORMAL, False, pre_error, post_error,
                          "两套依据均在门槛内，无需复校。")


@dataclass
class OrderEvaluation:
    state: str
    basis_version: int
    threshold_pct: float
    segments: list[SegmentEvaluation] = field(default_factory=list)
    manifest: list[dict] = field(default_factory=list)
    blockers: list[dict] = field(default_factory=list)
    totals: dict = field(default_factory=dict)


def evaluate_order(segments_input, threshold_pct, confirmed_fault_ids, basis_version):
    """汇总四个班段：任一段依据不足则整单 paused，否则生成全批复校清单。

    segments_input: [{"segment_code", "meter_changed", "readings", "lamps"}]
    """
    evaluations = [
        evaluate_segment(item["segment_code"], item["meter_changed"], item["readings"], item["lamps"])
        for item in segments_input
    ]
    blockers = [blocker for evaluation in evaluations for blocker in evaluation.blockers]
    state = "paused" if blockers else "ready"
    manifest = []
    for evaluation in evaluations:
        dual = evaluation.status == "dual_basis"
        for lamp in evaluation.lamps:
            verdict = classify_lamp(
                evaluation.segment_code, lamp, threshold_pct,
                set(confirmed_fault_ids), dual,
            )
            manifest.append({
                "lamp_id": verdict.lamp_id,
                "segment_code": verdict.segment_code,
                "classification": verdict.classification,
                "dispatch_recheck": verdict.dispatch_recheck,
                "pre_relative_error_pct": verdict.pre_error_pct,
                "post_relative_error_pct": verdict.post_error_pct,
                "reason": verdict.reason,
            })
    totals = {"lamps": len(manifest), "recheck": sum(1 for row in manifest if row["dispatch_recheck"])}
    for code in (CONFIRMED_FAULT, DUAL_BASIS_OUTLIER, POST_CHANGE_DIMMING, PRE_CHANGE_ONLY, NORMAL):
        totals[code] = sum(1 for row in manifest if row["classification"] == code)
    return OrderEvaluation(
        state=state,
        basis_version=basis_version,
        threshold_pct=threshold_pct,
        segments=evaluations,
        manifest=manifest,
        blockers=blockers,
        totals=totals,
    )
