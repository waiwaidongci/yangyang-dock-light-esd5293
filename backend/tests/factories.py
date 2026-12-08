"""构造班段复核场景：四个班段、末班段换表、16 盏灯与 6 盏确认故障。"""


def standard_pairs(intercept, gain=1.0, n=6, start=100.0, step=25.0):
    return [
        (start + i * step, gain * (start + i * step) + intercept)
        for i in range(n)
    ]


def reading_payload(pairs, phase="unknown", offset=0):
    return [
        {"reading_index": offset + i, "phase": phase,
         "standard_lux": std, "measured_lux": meas}
        for i, (std, meas) in enumerate(pairs)
    ]


def build_payload(name, *, short_segment=False, label_phases=False):
    """返回与入库接口一致的请求体。

    末班段换表（零位 +30 lux），换表时刻未标注，由后端自动检测分界。
    short_segment=True 时把 S2 压到 3 张标准灯，制造整单暂停。
    """
    segments = []
    # 三个未换表班段：每段 4 盏灯、4 张标准灯（满足最少 4 张）。
    for code in ("S1", "S2", "S3"):
        count = 3 if short_segment and code == "S2" else 4
        pairs = standard_pairs(intercept=2.0, n=count)
        lamps = [
            {"lamp_id": f"{code}-L{i}", "reference_lux": 150.0,
             "measured_lux": 150.0 + 2.0 + i * 0.4}
            for i in range(4)
        ]
        segments.append({
            "segment_code": code, "meter_changed": False,
            "standard_readings": reading_payload(pairs), "lamps": lamps,
        })

    # 末班段：换表，前后各 6 张标准灯（共 12 张），不标注前后。
    pre_phase = "pre" if label_phases else "unknown"
    post_phase = "post" if label_phases else "unknown"
    changed_readings = (
        reading_payload(standard_pairs(intercept=0.0, n=6), phase=pre_phase)
        + reading_payload(standard_pairs(intercept=30.0, n=6), phase=post_phase, offset=6)
    )
    lamps = []
    # 6 盏已确认灯体故障：两基准下均超差。
    for i in range(6):
        ref = 150.0 + i * 12.0
        lamps.append({"lamp_id": f"fault-{i}", "reference_lux": ref,
                      "measured_lux": round(ref * 1.30 + 30.0, 4)})
    # 9 盏正常灯：换表后随仪表零位整体抬升，按前基准“假超差”，按后基准正常。
    for i in range(9):
        ref = 170.0 + i * 9.0
        lamps.append({"lamp_id": f"normal-{i}", "reference_lux": ref,
                      "measured_lux": round(ref + 30.0, 4)})
    # 1 盏换表后变暗：只在后基准超差（-8.5%），前基准残差 -7% 仍在门槛内。
    lamps.append({"lamp_id": "dim-1", "reference_lux": 200.0,
                  "measured_lux": 200.0 + 30.0 - 17.0})
    segments.append({
        "segment_code": "S4", "meter_changed": True,
        "standard_readings": changed_readings, "lamps": lamps,
    })

    return {
        "name": name,
        "recheck_threshold_pct": 8.0,
        "confirmed_fault_ids": [f"fault-{i}" for i in range(6)],
        "segments": segments,
    }
