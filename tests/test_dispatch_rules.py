"""复测送检当班排车的裁决规则（R1-R5）。

R1 回放证据少的桥型不被单独否决，仍争取当班出车；
R2 整体误差达标但本组回放证实不优于旧估法，该组转人工；
R3 借用别组（全域）回执时，样本分布偏移留下的空白温段转人工；
R4 复测取消却带数值的回执不是有效样本；
R5 迟到结案过回放截止日留给下次；转人工的单子不占车。
"""
from dataclasses import replace

import pytest

from jointfolio.bridge_residuals.contracts import Paired
from jointfolio.bridge_residuals.evaluation import evaluate
from jointfolio.bridge_residuals.service import group_verdict
from jointfolio.joint_register.service import known_labels, stage
from jointfolio.settings import (
    DEFAULT_DAY,
    FIELD_BOUNDS,
    GLOBAL_REFERENCE,
    GROUP_REPLAY_MIN,
    GROUPS,
)
from jointfolio.surface_regimes.population import thermal_band_blank
from jointfolio.surface_regimes.service import decide, review


def _observation(case_id, day, group=None):
    return {
        "case_id": case_id,
        "group": group or GROUPS[0],
        "day": day,
        "arrived": day,
        "revision": 1,
        "clock": 32,
        "measurements": {
            key: (0 if bounds == (0, 1) else (bounds[0] + bounds[1]) / 2)
            for key, bounds in FIELD_BOUNDS.items()
        },
    }


# ---------- R1：稀疏回放不单独否决，仍可当班出车 ----------


def test_thin_replay_is_flagged_but_not_a_failure():
    # 证据不足时只能标 THIN_REPLAY，不能据此判负、不能挡住自动排车。
    thin = evaluate([], None)
    verdict = group_verdict(thin)
    assert verdict["status"] == "THIN_REPLAY"
    assert verdict["observed_support"] == 0

    few = evaluate(
        [
            Paired("a", "g", 5.0, 9.0, 4.0, True),
            Paired("b", "g", 5.0, 9.0, 4.0, True),
        ],
        None,
    )
    verdict = group_verdict(few)
    assert verdict["status"] == "THIN_REPLAY"
    assert 0 < verdict["observed_support"] < GROUP_REPLAY_MIN

    # 稀疏回放不产生任何人工原因：整体门限通过、组内稳定时仍走 trained。
    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    drift = review(peer, peer)
    signal = replace(peer[0], reference=GLOBAL_REFERENCE)
    gate = decide(
        signal,
        drift,
        True,
        peer,
        {GROUPS[0]: verdict},
    )
    assert gate.allowed and gate.source == "trained"


# ---------- R2：本组回放证实比旧估法差，整组转人工 ----------


def test_group_worse_than_incumbent_blocks_even_when_overall_passes():
    # 新估法误差 4.0，旧估法误差 1.0：本组证据充分且明确更差。
    rows = [
        Paired(f"g{i}", "g", 5.0, 9.0, 4.0, True)
        for i in range(GROUP_REPLAY_MIN)
    ]
    verdict = group_verdict(evaluate(rows, None))
    assert verdict["status"] == "GROUP_REPLAY_WORSE"

    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    drift = review(peer, peer)
    gate = decide(
        peer[0],
        drift,
        assessment_passed=True,  # 整体误差达标
        reference=peer,
        group_gates={GROUPS[0]: verdict},
    )
    assert not gate.allowed and gate.source == "incumbent"
    assert "GROUP_REPLAY_WORSE" in gate.reasons


def test_group_better_than_incumbent_stays_eligible():
    rows = [
        Paired(f"g{i}", "g", 5.0, 5.2, 9.0, True)
        for i in range(GROUP_REPLAY_MIN)
    ]
    verdict = group_verdict(evaluate(rows, None))
    assert verdict["status"] == "GROUP_REPLAY_OK"
    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    drift = review(peer, peer)
    gate = decide(
        peer[0], drift, True, peer, {GROUPS[0]: verdict}
    )
    assert "GROUP_REPLAY_WORSE" not in gate.reasons


def test_equal_loss_is_not_counted_as_worse():
    # 不劣于旧估法（误差相等）即可自动排车，避免边际噪声翻案。
    rows = [
        Paired(f"g{i}", "g", 5.0, 6.0, 6.0, True)
        for i in range(GROUP_REPLAY_MIN)
    ]
    assert group_verdict(evaluate(rows, None))["status"] == "GROUP_REPLAY_OK"


def test_group_gate_is_scoped_to_its_own_group():
    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    other_group = GROUPS[1]
    drift = review(peer, peer)
    bad = {
        "status": "GROUP_REPLAY_WORSE",
        "observed_support": GROUP_REPLAY_MIN,
        "loss": 9.0,
        "reference_loss": 1.0,
    }
    gate = decide(peer[0], drift, True, peer, {other_group: bad})
    assert "GROUP_REPLAY_WORSE" not in gate.reasons


# ---------- R3：借别组回执时的空白温段 ----------


def test_blank_thermal_band_only_applies_to_borrowed_reference():
    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    # 参考温段集中在中段，构造一个落在覆盖范围外的候选。
    index = 1  # thermal_band
    covered = [replace(row, vector=(row.vector[0], 0.5, *row.vector[2:])) for row in peer]
    outsider = replace(
        covered[0],
        vector=(covered[0].vector[0], 0.02, *covered[0].vector[2:]),
        reference=GLOBAL_REFERENCE,
    )
    assert thermal_band_blank(outsider, covered, 6)

    drift = review(peer, peer)
    borrowed = decide(outsider, drift, True, covered, {})
    assert not borrowed.allowed and "THERMAL_BAND_GAP" in borrowed.reasons

    # 同样的候选若使用本组参考，则不走借用温段门限。
    local = decide(replace(outsider, reference=GROUPS[0]), drift, True, covered, {})
    assert "THERMAL_BAND_GAP" not in local.reasons


def test_occupied_thermal_band_does_not_trigger_gap():
    *_, history, _ = _learning()
    peer = [row for row in history if row.record.group == GROUPS[0]]
    index = 1
    bands = sorted({row.vector[index] for row in peer})
    low, high = bands[0], bands[-1]
    covered = [
        replace(row, vector=(row.vector[0], low + (high - low) * 0.5, *row.vector[2:]))
        for row in peer
    ]
    candidate = replace(
        covered[0],
        vector=(covered[0].vector[0], covered[0].vector[index], *covered[0].vector[2:]),
        reference=GLOBAL_REFERENCE,
    )
    assert not thermal_band_blank(candidate, covered, 6)


# ---------- R4：取消却带数值的回执不是有效样本 ----------


def test_cancelled_outcome_with_number_is_quarantined(observation):
    case = observation["case_id"]
    cancelled = {"case_id": case, "available": 28, "value": 6.5, "occurred": False}
    book = stage(
        {"observations": [observation], "outcomes": [cancelled]}, 60
    )
    assert case not in known_labels(book, 60)
    reasons = {item.code: item.occurrences for item in book.rejections}
    assert reasons["CANCELLED_OUTCOME"] == 1
    assert not book.outcomes


def test_cancelled_outcome_does_not_displace_valid_one(observation):
    case = observation["case_id"]
    cancelled = {"case_id": case, "available": 27, "value": 9.9, "occurred": False}
    valid = {"case_id": case, "available": 29, "value": 2.0, "occurred": True}
    book = stage(
        {"observations": [observation], "outcomes": [cancelled, valid]}, 60
    )
    labels = known_labels(book, 60)
    assert labels[case].value == 2.0
    assert {item.code for item in book.rejections} == {"CANCELLED_OUTCOME"}


# ---------- R5：迟到结案过回放截止日留给下次，且人工单不占车 ----------


def test_late_outcome_past_replay_cutoff_stays_invisible():
    # 回放参考日（snapshot-1）就是回放截止日：此后才确认的结案留给下次评估。
    replay_day = DEFAULT_DAY - 20  # 落在回放段 [110, 133) 内
    obs = _observation("LATE-1", replay_day)

    # 情形一：回执确认日晚于快照日，整笔隔离为 LABEL_NOT_VISIBLE，不进任何样本。
    future_packet = {
        "observations": [obs],
        "outcomes": [
            {
                "case_id": "LATE-1",
                "available": DEFAULT_DAY + 5,
                "value": 9.0,
                "occurred": True,
            }
        ],
    }
    future_book = stage(future_packet, DEFAULT_DAY)
    assert "LATE-1" not in known_labels(future_book, DEFAULT_DAY)
    assert "LATE-1" not in known_labels(future_book, DEFAULT_DAY - 1)
    assert {
        item.code for item in future_book.rejections
    } == {"LABEL_NOT_VISIBLE"}

    # 情形二：回执在快照日内但晚于回放截止日，档案保留、本次回放不可见，
    # 不能顶替同一单据的准时版本。
    mixed_packet = {
        "observations": [obs],
        "outcomes": [
            {"case_id": "LATE-1", "available": replay_day + 1, "value": 3.0, "occurred": True},
            {"case_id": "LATE-1", "available": DEFAULT_DAY, "value": 9.0, "occurred": True},
        ],
    }
    mixed_book = stage(mixed_packet, DEFAULT_DAY)
    cutoff_label = known_labels(mixed_book, DEFAULT_DAY - 1)
    assert cutoff_label["LATE-1"].value == 3.0
    # 截止日时点看不到任何晚到记录，回放样本不会被它污染。
    assert all(
        label.available <= DEFAULT_DAY - 1
        for label in cutoff_label.values()
    )


def test_manual_decisions_never_consume_capacity(packet):
    from jointfolio.engine import plan

    report = plan(packet).body
    manual = [
        row for row in report["decisions"] if row["status"] == "manual"
    ]
    scheduled = {
        ticket["id"]
        for lane in report["schedule"]
        for ticket in lane["tickets"]
    }
    assert not {row["case_id"] for row in manual} & scheduled
    total_units = sum(
        row["units"]
        for row in report["decisions"]
        if row["status"] == "allocated"
    )
    assert total_units == report["summary"]["used"]


# ---------- 端到端：完整 plan() 流水线下的组级裁决 ----------


def _midpoints():
    return {
        key: (0 if bounds == (0, 1) else (bounds[0] + bounds[1]) / 2)
        for key, bounds in FIELD_BOUNDS.items()
    }


def _correlated_packet(sabotage_group=None):
    """训练标签与温度线性相关；破坏组回放换成与温度脱钩的不平衡双峰。"""
    obs, outs = [], []
    counter = 0

    def add(group, day, temp, value=None):
        nonlocal counter
        counter += 1
        measurements = _midpoints()
        measurements["span_temp"] = temp
        case = f"C{counter:04d}"
        obs.append(
            {
                "case_id": case,
                "group": group,
                "day": day,
                "arrived": day,
                "revision": 1,
                "clock": 40,
                "measurements": measurements,
            }
        )
        if value is not None:
            outs.append(
                {"case_id": case, "available": day + 1, "value": value, "occurred": True}
            )
        return case

    for group in GROUPS:
        for i in range(30):
            temp = 5 + (i % 9) * 4
            add(group, 10 + (i % 60), temp, round(2 + 0.12 * temp, 3))
        for i in range(12):
            temp = 5 + (i % 9) * 4
            add(group, 82 + (i % 25), temp, round(2 + 0.12 * temp, 3))
        hold_temp = [5 + (i % 9) * 4 for i in range(12)]
        hold_value = (
            [0.5] * 9 + [11.5] * 3
            if group == sabotage_group
            else [round(2 + 0.12 * temp, 3) for temp in hold_temp]
        )
        for i in range(12):
            add(group, 111 + (i % 20), hold_temp[i], hold_value[i])
        for i in range(6):
            add(group, 134 + (i % 9), 5 + (i % 9) * 4)
    return {"observations": obs, "outcomes": outs}


def test_end_to_end_worse_replay_group_goes_manual_while_overall_passes():
    from jointfolio.engine import plan

    target = GROUPS[0]
    report = plan(_correlated_packet(sabotage_group=target)).body
    # 整体回放门限仍然通过，但目标组被组级裁决判负。
    assert report["evaluation_passed"]
    assert (
        report["evaluation"]["group_gates"][target]["status"]
        == "GROUP_REPLAY_WORSE"
    )
    target_candidates = [
        row for row in report["decisions"] if row["cohort"] == target
    ]
    assert target_candidates and all(
        row["status"] == "manual" and row["reason"] == "TRUST_REVIEW"
        for row in target_candidates
    )
    # 健康组不受牵连，仍有自动排车。
    healthy = [
        row
        for row in report["decisions"]
        if row["cohort"] != target and row["status"] == "allocated"
    ]
    assert healthy
    # 对照组：同一数据不破坏时，没有任何组被判负。
    control = plan(_correlated_packet()).body
    assert all(
        gate["status"] != "GROUP_REPLAY_WORSE"
        for gate in control["evaluation"]["group_gates"].values()
    )


def _borrowed_reference_packet():
    sparse_group = GROUPS[3]
    obs, outs = [], []
    counter = 0

    def add(group, day, temp, value=None):
        nonlocal counter
        counter += 1
        measurements = _midpoints()
        measurements["span_temp"] = temp
        case = f"C{counter:04d}"
        obs.append(
            {
                "case_id": case,
                "group": group,
                "day": day,
                "arrived": day,
                "revision": 1,
                "clock": 40,
                "measurements": measurements,
            }
        )
        if value is not None:
            outs.append(
                {"case_id": case, "available": day + 1, "value": value, "occurred": True}
            )
        return case

    # 三个健康组的参考温段只覆盖中高温（约 15~45℃）。
    for group in GROUPS[:3]:
        for i in range(30):
            temp = 15 + (i % 12) * 2.5
            add(group, 10 + (i % 60), temp, round(2 + 0.1 * temp, 3))
        for i in range(12):
            temp = 15 + (i % 12) * 2.5
            add(group, 82 + (i % 25), temp, round(2 + 0.1 * temp, 3))
        for i in range(12):
            temp = 15 + (i % 12) * 2.5
            add(group, 111 + (i % 20), temp, round(2 + 0.1 * temp, 3))
        for i in range(4):
            add(group, 134 + (i % 9), 20 + (i % 8) * 3)
    # 稀疏组训练仅 8 笔（<14），编码时回退全域参考。
    for i in range(8):
        temp = 20 + (i % 6) * 4
        add(sparse_group, 12 + i, temp, round(2 + 0.1 * temp, 3))
    for i in range(4):
        add(sparse_group, 84 + i, 25 + i * 3, round(2 + 0.1 * (25 + i * 3), 3))
    for i in range(4):
        add(sparse_group, 112 + i, 25 + i * 3, round(2 + 0.1 * (25 + i * 3), 3))
    normal = [add(sparse_group, 135 + i, 22 + i * 3) for i in range(5)]
    cold = add(sparse_group, 141, -8)
    return {"observations": obs, "outcomes": outs}, sparse_group, normal, cold


def test_end_to_end_borrowed_reference_flags_blank_thermal_band():
    from jointfolio.engine import plan

    packet, sparse_group, normal, cold = _borrowed_reference_packet()
    report = plan(packet).body
    evidence = report["row_evidence"]
    # 稀疏组确实借用了全域（别组）回执。
    assert all(
        evidence[cid]["feature_reference"] == GLOBAL_REFERENCE
        for cid in normal + [cold]
    )
    # 常规温段不触发热带空白；极冷候选落在参考样本未覆盖的空白温段。
    assert all(
        "THERMAL_BAND_GAP" not in evidence[cid]["trust_reasons"] for cid in normal
    )
    assert "THERMAL_BAND_GAP" in evidence[cold]["trust_reasons"]
    cold_decision = next(
        row for row in report["decisions"] if row["case_id"] == cold
    )
    assert cold_decision["status"] == "manual"
    # 回放证据少（THIN_REPLAY）只记录状态、不单独产生人工原因。
    assert (
        report["evaluation"]["group_gates"][sparse_group]["status"] == "THIN_REPLAY"
    )


def test_end_to_end_cancelled_outcome_never_enters_replay():
    from jointfolio.engine import plan

    packet = _correlated_packet()
    target = packet["observations"][0]
    case = target["case_id"]
    # 给一笔已入账单据补送"取消但带数值"的回执。
    packet["outcomes"].append(
        {"case_id": case, "available": target["day"] + 1, "value": 99.0, "occurred": False}
    )
    report = plan(packet).body
    assert any(
        item["code"] == "CANCELLED_OUTCOME"
        for item in report["intake"]["exceptions"]
    )
    # 取消回执的 99.0 不可能进入回放：整体均值仍在正常量级。
    assert report["evaluation"]["overall"]["average_actual"] < 20


def _learning():
    # 复用会话级夹具的构造方式，避免在模块级引入 pytest 夹具依赖。
    from jointfolio.joint_register.service import sample
    from jointfolio.thermal_alignment.service import encode, learn_bank
    from jointfolio.joint_sen_fit.service import fit
    from jointfolio.bridge_residuals.service import split
    from jointfolio.engine import ROOT

    original = sample(ROOT)
    book = stage(original, DEFAULT_DAY)
    boundary = split(DEFAULT_DAY)
    historical = stage(original, boundary.train_before - 1)
    bank = learn_bank(historical.observations, boundary.train_before)
    signals = [encode(row, bank) for row in book.observations]
    history = [encode(row, bank) for row in historical.observations]
    model = fit(
        history, known_labels(historical, boundary.train_before - 1)
    )
    return book, boundary, bank, signals, history, model
