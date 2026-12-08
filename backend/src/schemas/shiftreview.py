"""班段复核入库接口的请求/响应结构。"""
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Phase = Literal["pre", "post", "unknown"]


class StandardReadingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    reading_index: int = Field(ge=0, le=100000)
    phase: Phase = "unknown"
    standard_lux: float = Field(ge=20, le=1500)
    measured_lux: float = Field(ge=1, le=3000)


class LampReadingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    lamp_id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    # 恒定夹具下该灯的期望照度，作为归一化残差基准。
    reference_lux: float = Field(ge=20, le=1500)
    measured_lux: float = Field(ge=1, le=3000)


class SegmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    segment_code: str = Field(min_length=1, max_length=24, pattern=r"^[A-Za-z0-9._-]+$")
    meter_changed: bool = False
    standard_readings: list[StandardReadingInput] = Field(default_factory=list)
    lamps: list[LampReadingInput] = Field(min_length=1, max_length=5000)

    @field_validator("standard_readings")
    @classmethod
    def index_unique(cls, readings):
        indexes = [row.reading_index for row in readings]
        if len(set(indexes)) != len(indexes):
            raise ValueError("reading_index 在同一班段内必须唯一。")
        return readings


class ShiftReviewOrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    name: str = Field(min_length=3, max_length=120, pattern=r"^[^/\\]+$")
    recheck_threshold_pct: float = Field(default=8.0, ge=0.5, le=50)
    # 已确认灯体故障的灯（本批 6 盏），强制复校，不参与免白跑豁免。
    confirmed_fault_ids: list[str] = Field(default_factory=list, max_length=5000)
    segments: list[SegmentInput] = Field(min_length=1, max_length=16)

    @field_validator("segments")
    @classmethod
    def segment_codes_unique(cls, segments):
        codes = [segment.segment_code for segment in segments]
        if len(set(codes)) != len(codes):
            raise ValueError("segment_code 在同一入库单内必须唯一。")
        return segments

    @field_validator("confirmed_fault_ids")
    @classmethod
    def fault_ids_unique(cls, values):
        if len(set(values)) != len(values):
            raise ValueError("confirmed_fault_ids 不能重复。")
        return values

    @model_validator(mode="after")
    def cross_segment_consistency(self):
        lamp_ids = [lamp.lamp_id for segment in self.segments for lamp in segment.lamps]
        if len(set(lamp_ids)) != len(lamp_ids):
            raise ValueError("lamp_id 在同一入库单内必须唯一（复校单按入库单+灯唯一派发）。")
        unknown = sorted(set(self.confirmed_fault_ids) - set(lamp_ids))
        if unknown:
            raise ValueError(f"confirmed_fault_ids 包含入库单中不存在的灯：{unknown}")
        return self


class LateReadingInput(BaseModel):
    """补交标准灯读数：按班段追加，绝不从别段挪读数。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    segment_code: str = Field(min_length=1, max_length=24, pattern=r"^[A-Za-z0-9._-]+$")
    readings: list[StandardReadingInput] = Field(min_length=1, max_length=10000)


class RecheckItem(BaseModel):
    id: UUID
    shift_order_id: UUID
    lamp_id: str
    segment_code: str
    basis_version: int
    classification: str
    dispatch_status: str
    created_at: datetime


class ManifestRow(BaseModel):
    lamp_id: str
    segment_code: str
    classification: str
    dispatch_recheck: bool
    pre_relative_error_pct: float | None
    post_relative_error_pct: float | None
    reason: str


class SegmentBasisView(BaseModel):
    segment_code: str
    meter_changed: bool
    status: str
    reading_count: int
    basis: dict


class OrderDetail(BaseModel):
    id: UUID
    name: str
    state: str
    recheck_threshold_pct: float
    confirmed_fault_ids: list[str]
    current_basis_version: int
    created_at: datetime
    updated_at: datetime
    released_at: datetime | None = None
    blockers: list[dict] = Field(default_factory=list)
    segments: list[SegmentBasisView] = Field(default_factory=list)
    manifest: list[ManifestRow] = Field(default_factory=list)
    totals: dict = Field(default_factory=dict)
    basis_events: list[dict] = Field(default_factory=list)
    recheck_orders: list[RecheckItem] = Field(default_factory=list)


class OrderSummary(BaseModel):
    id: UUID
    name: str
    state: str
    current_basis_version: int
    recheck_threshold_pct: float
    created_at: datetime
    updated_at: datetime


class DispatchResult(BaseModel):
    shift_order_id: UUID
    basis_version: int
    state: str
    dispatched: int
    already_existed: int
    recheck_orders: list[RecheckItem]


class ReleaseResult(BaseModel):
    release_id: UUID
    state: str
    released_at: datetime
    basis_version: int
    dataset_sha256: str
    basis_snapshot: dict
    manifest: list[ManifestRow]
    totals: dict
