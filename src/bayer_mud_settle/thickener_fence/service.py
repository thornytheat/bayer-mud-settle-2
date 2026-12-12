from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any, Mapping, Sequence

from bayer_mud_settle.slurry_window.contracts import MaskedSlurrySlot
from bayer_mud_settle.thickener_fence.contracts import FenceBatchReport, FenceVerdict, OreBoundsConfig

FENCE_PREC = 28

# 五项校准特征字段（与 floc_calibrate.FEATURE_NAMES 对齐，此处保持模块间单向 DAG，不跨包导入）
FEATURE_FIELD_NAMES: tuple[str, ...] = (
    "floc_dosage_gpt",
    "solids_pct",
    "caustic_ratio",
    "temp_c",
    "si_al_ratio",
)

# 裁决原因码（稳定字符串契约，供对账/审计/隐藏校验引用）
REASON_FULLY_MISSING = "FULLY_MISSING_TELEMETRY"
REASON_ALL_FEATURES_MISSING = "ALL_FEATURE_CHANNELS_MISSING"
REASON_VELOCITY_BOUNDS = "VELOCITY_OUT_OF_PHYSICAL_BOUNDS"
REASON_PIPE_PLUG = "PIPE_PLUG_FAULT"
REASON_BED_TURNOVER = "BED_TURNOVER_FLAG"
REASON_RAKE_OVERLOAD = "RAKE_TORQUE_OVERLOAD"
REASON_DENSITY_SPIKE = "UNDERFLOW_DENSITY_SPIKE"
REASON_RAKE_CRITICAL = "RAKE_TORQUE_CRITICAL_OVERLOAD"
REASON_DENSITY_CRITICAL = "UNDERFLOW_DENSITY_CRITICAL_SPIKE"
REASON_RAKE_SIGNAL_LOST = "RAKE_TORQUE_SIGNAL_LOST"
REASON_RAKE_SIGNAL_INVALID = "RAKE_TORQUE_SIGNAL_INVALID"
REASON_DENSITY_OUT_OF_RANGE = "DENSITY_OUT_OF_RANGE"
REASON_ELEVATED_RAKE = "ELEVATED_RAKE_TORQUE"
REASON_TAIL_PRESERVED = "LONG_TAIL_HIGH_SI_AL_PRESERVED"
REASON_TAIL_SUSPECTED = "LONG_TAIL_SUSPECTED_BY_ORE_TAG"
REASON_LOW_VELOCITY = "LOW_SETTLING_VELOCITY_DRIFT"
REASON_HIGH_VELOCITY = "HIGH_SETTLING_VELOCITY_SPIKE"
REASON_SI_FAULT = "SI_AL_ANALYZER_FAULT"
REASON_NOMINAL = "NOMINAL"

ACTION_PASSED = "PASSED"
ACTION_DOWNWEIGHTED = "DOWNWEIGHTED"
ACTION_QUARANTINED = "QUARANTINED"
ACTION_TAIL_PRESERVED = "LONG_TAIL_PRESERVED"
ACTION_TAIL_SUSPECTED = "LONG_TAIL_SUSPECTED"
ACTION_MASKED_PASSTHROUGH = "MASKED_PASSTHROUGH"


def load_ore_bounds_from_dict(cfg: Mapping[str, Any]) -> OreBoundsConfig:
    return OreBoundsConfig.from_mapping(cfg)


class ThickenerFenceService:
    """物理围栏与工况裁定。

    管控底线（阈值全部来自 ``OreBoundsConfig`` / ``config/ore_bounds.json``，可由系统配置裁定）：

    1. 全缺失帧（核心通道全缺，或五项成分特征全缺）直接隔离、权重归零，绝不参算；
    2. 硅铝比仪表故障极值（哨兵 / 非有限 / 超极端量级 / 超出物理可信带）不得作为
       高硅长尾证据，不得触发 0.85 长尾保底权重；
    3. 耙架扭矩 / 底流密度达到“严重”单指标线时，单项直接隔离；扭矩断线（哨兵/NaN/
       负值）判定信号故障并降至故障保底权重，且与任一翻槽证据叠加时直接隔离；
    4. 可信高硅证据（有效硅铝比或权威矿石标签）+ 慢沉降带 + 无机械应力时，长尾
       权重保护不低于 0.85；仪表故障但有权威标签佐证的稀缺难沉降样本，改判
       ``LONG_TAIL_SUSPECTED`` 并按 0.5 折扣权重保留，避免“一刀切严拦”损失稀缺样本。
    """

    def __init__(self, config: OreBoundsConfig | None = None) -> None:
        self._cfg = config or OreBoundsConfig()

    @property
    def config(self) -> OreBoundsConfig:
        return self._cfg

    # ------------------------------------------------------------------ #
    # 基础信号质量工具
    # ------------------------------------------------------------------ #
    def _is_missing_value(self, value: Any) -> bool:
        """哨兵 / NaN / Inf / 非数值一律视为通道缺失。"""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        fv = float(value)
        if not math.isfinite(fv):
            return True
        return any(abs(fv - sentinel) <= 1e-9 for sentinel in self._cfg.missing_sentinel_values)

    def _finite_float(self, value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        fv = float(value)
        return fv if math.isfinite(fv) else None

    def _is_high_si_al_ore(self, slot: MaskedSlurrySlot) -> bool:
        """兼容旧门面的高硅判定：仅承认有效硅铝比读数或权威标签。"""
        rec = slot.record
        if rec.ore_grade.strip().upper() in self._cfg.long_tail_ore_tags:
            return True
        si = self._finite_float(rec.si_al_ratio)
        return si is not None and self._si_ratio_is_evidence(si)

    def _si_ratio_is_evidence(self, si: float) -> bool:
        return (
            self._cfg.si_al_plausible_min <= si <= self._cfg.si_al_plausible_max
            and abs(si) < self._cfg.si_al_extreme_magnitude
            and si >= self._cfg.si_al_long_tail_threshold
        )

    def _compute_soft_penalty(self, excess: float, span: float) -> Decimal:
        with localcontext() as ctx:
            ctx.prec = FENCE_PREC
            if span <= 0.0:
                return self._cfg.fault_downweight_floor
            ratio = Decimal(repr(max(0.0, excess))) / Decimal(repr(span))
            factor = Decimal("1") / (Decimal("1") + ratio * ratio)
            clamped = max(self._cfg.fault_downweight_floor, min(Decimal("1"), factor))
            return clamped.quantize(Decimal("0.000001"))

    # ------------------------------------------------------------------ #
    # 第一道闸门：完整性
    # ------------------------------------------------------------------ #
    def _completeness_gate(self, slot: MaskedSlurrySlot) -> FenceVerdict | None:
        cfg = self._cfg
        rec = slot.record
        present_core = sum(
            1 for field_name in cfg.core_channel_fields
            if not self._is_missing_value(getattr(rec, field_name, None))
        )
        present_features = sum(
            1 for field_name in FEATURE_FIELD_NAMES
            if not self._is_missing_value(getattr(rec, field_name, None))
        )
        if present_core < cfg.min_present_core_channels:
            return FenceVerdict(
                slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, (REASON_FULLY_MISSING,),
                quarantined=True, quality_flags=("COMPLETENESS_GATE",),
            )
        if cfg.quarantine_all_features_missing and present_features == 0:
            return FenceVerdict(
                slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, (REASON_ALL_FEATURES_MISSING,),
                quarantined=True, quality_flags=("COMPLETENESS_GATE",),
            )
        return None

    # ------------------------------------------------------------------ #
    # 主裁决
    # ------------------------------------------------------------------ #
    def evaluate_slot(self, slot: MaskedSlurrySlot) -> FenceVerdict:
        if not slot.valid_mask:
            return FenceVerdict(slot.key, ACTION_MASKED_PASSTHROUGH, Decimal("0"), (slot.mask_reason,))

        rec, cfg = slot.record, self._cfg

        # 底线 B2：全缺失矿浆不得参算
        missing_verdict = self._completeness_gate(slot)
        if missing_verdict is not None:
            return missing_verdict

        # 硬物理边界：沉降速率
        vel = self._finite_float(rec.settling_velocity_m_h)
        if vel is None or vel < cfg.velocity_hard_min or vel > cfg.velocity_hard_max:
            return FenceVerdict(
                slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, (REASON_VELOCITY_BOUNDS,), quarantined=True,
            )

        # 进料堵管
        pipe_kpa = self._finite_float(rec.feed_pipe_kpa)
        feed_flow = self._finite_float(rec.feed_flow_m3h)
        if (
            pipe_kpa is not None and feed_flow is not None
            and pipe_kpa >= cfg.pipe_plug_kpa and feed_flow <= cfg.pipe_plug_flow_m3h
        ):
            return FenceVerdict(
                slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, (REASON_PIPE_PLUG,), quarantined=True,
            )

        # 翻槽族证据采集：普通阈值命中 / 严重单指标 / 仪表断线
        turnover_reasons: list[str] = []
        critical_reasons: list[str] = []
        signal_faults: list[str] = []
        rake_soft_excess: float | None = None

        if rec.bed_turnover_flag:
            turnover_reasons.append(REASON_BED_TURNOVER)

        rake = self._finite_float(rec.rake_torque_pct)
        rake_raw_missing = self._is_missing_value(rec.rake_torque_pct)
        if rake_raw_missing:
            signal_faults.append(REASON_RAKE_SIGNAL_LOST)
        elif rake is not None and rake < cfg.rake_signal_valid_min:
            signal_faults.append(REASON_RAKE_SIGNAL_INVALID)
        elif rake is not None and rake >= cfg.rake_critical_pct:
            critical_reasons.append(REASON_RAKE_CRITICAL)
            turnover_reasons.append(REASON_RAKE_OVERLOAD)
        elif rake is not None and rake >= cfg.rake_turnover_pct:
            turnover_reasons.append(REASON_RAKE_OVERLOAD)
        elif rake is not None and rake > cfg.rake_warn_pct:
            rake_soft_excess = rake - cfg.rake_warn_pct

        density = self._finite_float(rec.underflow_density_kg_l)
        density_missing = self._is_missing_value(rec.underflow_density_kg_l)
        if not density_missing and density is not None:
            if density >= cfg.density_critical_spike:
                critical_reasons.append(REASON_DENSITY_CRITICAL)
                turnover_reasons.append(REASON_DENSITY_SPIKE)
            elif density >= cfg.density_turnover_spike:
                turnover_reasons.append(REASON_DENSITY_SPIKE)

        # 底线 B3a：严重单指标直接隔离（无需第二项佐证）
        if critical_reasons:
            reasons = tuple(dict.fromkeys(critical_reasons + turnover_reasons + signal_faults))
            return FenceVerdict(
                slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, reasons,
                quarantined=True, quality_flags=("CRITICAL_SINGLE_INDICATOR",),
            )

        # 两项及以上翻槽/信号异常 → 直接隔离（沿用 SPEC 多项规则，并把断线计入异常项）
        if len(turnover_reasons) >= 2 or (len(turnover_reasons) + len(signal_faults)) >= 2:
            reasons = tuple(turnover_reasons + signal_faults)
            return FenceVerdict(slot.key, ACTION_QUARANTINED, cfg.quarantine_weight, reasons, quarantined=True)

        # 单项普通翻槽触发 → 保底故障权重 0.05（SPEC 既有契约，测试锁定）
        if len(turnover_reasons) == 1:
            return FenceVerdict(slot.key, ACTION_DOWNWEIGHTED, cfg.fault_downweight_floor, tuple(turnover_reasons))

        # 仅扭矩信号故障（断线/哨兵/负值）→ 不再静默放行，降至故障保底权重
        if signal_faults:
            return FenceVerdict(
                slot.key, ACTION_DOWNWEIGHTED, cfg.fault_downweight_floor, tuple(signal_faults),
                quality_flags=("SIGNAL_LOSS",),
            )

        # ------------------------------------------------------------------ #
        # 软降权 + 高硅长尾证据分级
        # ------------------------------------------------------------------ #
        reasons: list[str] = []
        multiplier = Decimal("1")
        mechanical_stress = False

        if density_missing or density is None or not (cfg.density_min <= density <= cfg.density_max):
            reasons.append(REASON_DENSITY_OUT_OF_RANGE)
            multiplier = min(multiplier, Decimal("0.20"))
            mechanical_stress = True

        if rake_soft_excess is not None:
            reasons.append(REASON_ELEVATED_RAKE)
            rake_penalty = self._compute_soft_penalty(
                rake_soft_excess, cfg.rake_turnover_pct - cfg.rake_warn_pct
            )
            multiplier = min(multiplier, rake_penalty)
            mechanical_stress = True

        si = self._finite_float(rec.si_al_ratio)
        si_missing = self._is_missing_value(rec.si_al_ratio)
        si_analyzer_fault = si_missing or si is None or (
            abs(si) >= cfg.si_al_extreme_magnitude
            or not (cfg.si_al_plausible_min <= si <= cfg.si_al_plausible_max)
        )
        ratio_evidence = (not si_analyzer_fault and si is not None and self._si_ratio_is_evidence(si))
        tag_evidence = rec.ore_grade.strip().upper() in cfg.long_tail_ore_tags

        if si_analyzer_fault:
            reasons.append(REASON_SI_FAULT)

        if ratio_evidence and tag_evidence:
            tail_evidence = "RATIO_TAG"
        elif ratio_evidence:
            tail_evidence = "RATIO"
        elif tag_evidence:
            tail_evidence = "TAG"
        else:
            tail_evidence = "NONE"

        slow_tail_band = cfg.long_tail_min_velocity <= vel <= cfg.long_tail_max_velocity
        long_tail_preserved = False
        suspected_tail = False

        if vel < cfg.velocity_nominal_low:
            if (ratio_evidence or tag_evidence) and not si_analyzer_fault and slow_tail_band:
                # 可信长尾：有效硅铝比或权威标签，且仪表读数本身无故障
                long_tail_preserved = True
                reasons.append(REASON_TAIL_PRESERVED)
                # 底线 B4：存在机械应力（扭矩预警/密度越界）时不得用长尾保底把罚权抬回 0.85
                if not mechanical_stress and multiplier < cfg.long_tail_min_weight:
                    multiplier = cfg.long_tail_min_weight
            elif tag_evidence and si_analyzer_fault and slow_tail_band:
                # 仪表故障极值穿透路径被切断；但权威矿石标签佐证稀缺难沉降样本，
                # 改判疑似长尾并按折扣权重保留，不做全量 0.85 抬升，也不一刀切隔离。
                suspected_tail = True
                reasons.append(REASON_TAIL_SUSPECTED)
                multiplier = min(multiplier, cfg.suspected_tail_weight)
            else:
                reasons.append(REASON_LOW_VELOCITY)
                low_penalty = self._compute_soft_penalty(
                    cfg.velocity_nominal_low - vel,
                    cfg.velocity_nominal_low - cfg.velocity_hard_min,
                )
                multiplier = min(multiplier, low_penalty)
        elif vel > cfg.velocity_nominal_high:
            reasons.append(REASON_HIGH_VELOCITY)
            high_penalty = self._compute_soft_penalty(
                vel - cfg.velocity_nominal_high,
                cfg.velocity_hard_max - cfg.velocity_nominal_high,
            )
            multiplier = min(multiplier, high_penalty)
        elif (ratio_evidence or tag_evidence) and not si_analyzer_fault:
            # 标称沉降速率区间内的高硅矿石：维持既有 LONG_TAIL_PRESERVED 计数与全权重
            long_tail_preserved = True
            reasons.append(REASON_TAIL_PRESERVED)

        if suspected_tail:
            action = ACTION_TAIL_SUSPECTED
        elif multiplier < Decimal("1") and not long_tail_preserved:
            action = ACTION_DOWNWEIGHTED
        elif long_tail_preserved:
            action = ACTION_TAIL_PRESERVED
        else:
            action = ACTION_PASSED
            reasons.append(REASON_NOMINAL)

        quality_flags: tuple[str, ...] = ()
        if si_analyzer_fault:
            quality_flags = ("SI_AL_ANALYZER_FAULT",)
        if suspected_tail:
            quality_flags = quality_flags + ("SUSPECTED_LONG_TAIL",)

        return FenceVerdict(
            slot.key, action, multiplier, tuple(reasons),
            long_tail_preserved=long_tail_preserved, tail_evidence=tail_evidence,
            quality_flags=quality_flags,
        )

    def evaluate_slots(self, slots: Sequence[MaskedSlurrySlot]) -> FenceBatchReport:
        verdicts = [self.evaluate_slot(slot) for slot in slots]
        quarantined = sum(1 for v in verdicts if v.quarantined)
        downweighted = sum(1 for v in verdicts if not v.quarantined and v.action == ACTION_DOWNWEIGHTED)
        long_tail = sum(1 for v in verdicts if v.action == ACTION_TAIL_PRESERVED)
        suspected = sum(1 for v in verdicts if v.action == ACTION_TAIL_SUSPECTED)
        passed = sum(1 for v in verdicts if v.action in {ACTION_PASSED, ACTION_TAIL_PRESERVED})
        fully_missing = sum(1 for v in verdicts if REASON_FULLY_MISSING in v.reasons)
        all_features_missing = sum(1 for v in verdicts if REASON_ALL_FEATURES_MISSING in v.reasons)
        signal_lost = sum(1 for v in verdicts if any(r.startswith("RAKE_TORQUE_SIGNAL") for r in v.reasons))
        critical = sum(1 for v in verdicts if v.quarantined and any("CRITICAL" in r for r in v.reasons))
        analyzer_blocked = sum(
            1 for v in verdicts
            if REASON_SI_FAULT in v.reasons and not v.long_tail_preserved
        )
        return FenceBatchReport(
            len(slots), passed, downweighted, quarantined, long_tail, tuple(verdicts),
            fully_missing_count=fully_missing,
            all_features_missing_count=all_features_missing,
            signal_lost_count=signal_lost,
            critical_quarantine_count=critical,
            suspected_long_tail_count=suspected,
            analyzer_fault_tail_blocked_count=analyzer_blocked,
        )
