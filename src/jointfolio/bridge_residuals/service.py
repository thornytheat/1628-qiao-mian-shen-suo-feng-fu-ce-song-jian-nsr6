from collections import defaultdict
from dataclasses import replace

from ..joint_register.service import known_labels
from ..joint_sen_fit.service import score
from ..settings import GROUP_REPLAY_MIN, GROUPS, METRIC_LABEL, TARGET
from .contracts import Assessment, Folds, Paired, ScoreCard
from .evaluation import apply_calibration, calibrate, evaluate, percentile


def split(as_of):
    return Folds(as_of - 63, as_of - 34, as_of - 11, as_of)


def paired(signals, intake, after, before, reference_day, model):
    labels = known_labels(intake, reference_day)
    return [
        Paired(
            item.record.case_id,
            item.record.group,
            labels[item.record.case_id].value,
            score(model, item),
            score(model, item, baseline=True),
            labels[item.record.case_id].occurred,
        )
        for item in signals
        if after <= item.record.day < before
        and item.record.arrived <= reference_day
        and item.record.case_id in labels
    ]


def backcheck(signals, intake, bounds, model):
    calibration = paired(
        signals,
        intake,
        bounds.train_before,
        bounds.calibrate_before,
        bounds.calibrate_before - 1,
        model,
    )
    holdout = paired(
        signals,
        intake,
        bounds.calibrate_before,
        bounds.validate_before,
        bounds.snapshot - 1,
        model,
    )
    steps = calibrate(calibration, model.incumbent)
    evidence = [
        replace(row, predicted=apply_calibration(row.predicted, steps))
        for row in holdout
    ]
    radius = (
        None
        if TARGET in {"binary", "anomaly"} or len(calibration) < 16
        else percentile(
            [abs(row.actual - row.predicted) for row in calibration if row.occurred],
            0.80,
        )
    )
    overall = evaluate(evidence, radius)
    loss, benchmark = overall["loss"], overall["reference_loss"]
    if TARGET == "anomaly":
        rank = overall["auc"]
        passed = rank is not None and rank >= 0.48
    else:
        passed = (
            loss is not None
            and benchmark is not None
            and loss <= 1.25 * benchmark + 0.05
        )
    grouped = defaultdict(list)
    for row in evidence:
        grouped[row.group].append(row)
    group_rows = {k: evaluate(rows, radius) for k, rows in sorted(grouped.items())}
    group_gates = {
        group: group_verdict(group_rows.get(group)) for group in GROUPS
    }
    report = {
        "metric": METRIC_LABEL,
        "overall": overall,
        "groups": group_rows,
        "group_gates": group_gates,
        "calibration_cases": len(calibration),
        "holdout_cases": len(holdout),
        "holdout_days": [bounds.calibrate_before, bounds.validate_before - 1],
        "label_cutoffs": [
            bounds.train_before - 1,
            bounds.calibrate_before - 1,
            bounds.snapshot - 1,
        ],
        "fold_start": [
            bounds.train_before,
            bounds.calibrate_before,
            bounds.validate_before,
        ],
        "calibration_points": len(steps),
        "interval_radius": radius,
    }
    gate = (
        passed
        and model.state is not None
        and len(calibration) >= 16
        and overall["observed_support"] >= 16
    )
    return Assessment(steps, radius, gate, report)


def group_verdict(stats):
    """组级回放裁决。

    THIN_REPLAY：观测回执不足，证据不充分，不单独否决自动排车，仍争取当班出车。
    GROUP_REPLAY_WORSE：证据充分但新估法组内误差不优于旧估法，该组转人工。
    GROUP_REPLAY_OK：证据充分且不劣于旧估法，可自动排车（仍受其他门限约束）。
    """
    if stats is None or stats["observed_support"] < GROUP_REPLAY_MIN:
        return {
            "status": "THIN_REPLAY",
            "observed_support": 0 if stats is None else stats["observed_support"],
            "loss": None if stats is None else stats["loss"],
            "reference_loss": None if stats is None else stats["reference_loss"],
        }
    worse = (
        stats["loss"] is not None
        and stats["reference_loss"] is not None
        and stats["loss"] > stats["reference_loss"]
    )
    return {
        "status": "GROUP_REPLAY_WORSE" if worse else "GROUP_REPLAY_OK",
        "observed_support": stats["observed_support"],
        "loss": stats["loss"],
        "reference_loss": stats["reference_loss"],
    }


def score_card(model, assessment, signal):
    estimate = apply_calibration(score(model, signal), assessment.calibration)
    prior = score(model, signal, baseline=True)
    lower = (
        max(0.0, estimate - assessment.radius)
        if assessment.radius is not None
        else None
    )
    upper = estimate + assessment.radius if assessment.radius is not None else None
    return ScoreCard(signal, estimate, prior, lower, upper)
