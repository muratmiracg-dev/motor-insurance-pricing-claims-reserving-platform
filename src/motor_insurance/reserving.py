from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class ReservingResult:
    incremental_triangle: pd.DataFrame
    cumulative_triangle: pd.DataFrame
    development_factors: pd.DataFrame
    accident_period_summary: pd.DataFrame
    portfolio_summary: dict[str, float]


def _quarter_ordinal(values: pd.Series) -> np.ndarray:
    dates = pd.to_datetime(values)
    return dates.dt.year.to_numpy() * 4 + dates.dt.quarter.to_numpy() - 1


def _quarter_label(ordinal: int) -> str:
    return f"{ordinal // 4}Q{ordinal % 4 + 1}"


def build_incremental_triangle(
    claims: pd.DataFrame,
    payments: pd.DataFrame,
    valuation_date: str | pd.Timestamp,
) -> pd.DataFrame:
    valuation = pd.Timestamp(valuation_date)
    required_claim_columns = {"claim_id", "claim_date"}
    missing_claim_columns = sorted(required_claim_columns - set(claims.columns))
    if missing_claim_columns:
        raise ValueError(
            "claims is missing required columns: " + ", ".join(missing_claim_columns)
        )

    required_payment_columns = {"claim_id", "payment_date", "payment_amount"}
    missing_payment_columns = sorted(required_payment_columns - set(payments.columns))
    if missing_payment_columns:
        raise ValueError(
            "payments is missing required columns: " + ", ".join(missing_payment_columns)
        )

    duplicate_claim_ids = (
        claims.loc[claims["claim_id"].duplicated(keep=False), "claim_id"]
        .drop_duplicates()
        .astype(str)
        .sort_values()
        .tolist()
    )
    if duplicate_claim_ids:
        raise ValueError(
            "claims contains duplicate claim_id values: " + ", ".join(duplicate_claim_ids)
        )

    valuation_ordinal = valuation.year * 4 + valuation.quarter - 1
    claim_dates = claims[["claim_id", "claim_date"]].copy()
    claim_dates["claim_date"] = pd.to_datetime(claim_dates["claim_date"], errors="coerce")
    if claim_dates["claim_date"].isna().any():
        raise ValueError("claim_date must contain only valid dates")
    if (claim_dates["claim_date"] > valuation).any():
        raise ValueError("claim_date cannot be after the valuation date")

    claim_dates["accident_ordinal"] = _quarter_ordinal(claim_dates["claim_date"])
    accident_ordinals = np.arange(claim_dates["accident_ordinal"].min(), valuation_ordinal + 1)
    max_development = valuation_ordinal - int(accident_ordinals.min())

    triangle = pd.DataFrame(
        np.nan,
        index=[_quarter_label(int(value)) for value in accident_ordinals],
        columns=list(range(max_development + 1)),
        dtype=float,
    )
    for accident_ordinal in accident_ordinals:
        max_observed = valuation_ordinal - int(accident_ordinal)
        triangle.loc[_quarter_label(int(accident_ordinal)), list(range(max_observed + 1))] = 0.0

    if not payments.empty:
        merged = payments.merge(claim_dates, on="claim_id", how="left", validate="many_to_one")
        orphan_claim_ids = (
            merged.loc[merged["claim_date"].isna(), "claim_id"]
            .drop_duplicates()
            .astype(str)
            .sort_values()
            .tolist()
        )
        if orphan_claim_ids:
            raise ValueError(
                "payments references unknown claim_id values: " + ", ".join(orphan_claim_ids)
            )

        merged["payment_date"] = pd.to_datetime(merged["payment_date"], errors="coerce")
        if merged["payment_date"].isna().any():
            raise ValueError("payment_date must contain only valid dates")
        if (merged["payment_date"] < merged["claim_date"]).any():
            raise ValueError("payment_date cannot be before claim_date")

        payment_amounts = pd.to_numeric(merged["payment_amount"], errors="coerce")
        if not np.isfinite(payment_amounts).all() or (payment_amounts < 0).any():
            raise ValueError("payment_amount must contain only finite non-negative values")
        merged["payment_amount"] = payment_amounts

        merged = merged.loc[merged["payment_date"] <= valuation].copy()
        merged["payment_ordinal"] = _quarter_ordinal(merged["payment_date"])
        merged["development_quarter"] = merged["payment_ordinal"] - merged["accident_ordinal"]
        grouped = (
            merged.groupby(["accident_ordinal", "development_quarter"], as_index=False)["payment_amount"]
            .sum()
        )
        for row in grouped.itertuples(index=False):
            if row.development_quarter >= 0:
                triangle.loc[_quarter_label(int(row.accident_ordinal)), int(row.development_quarter)] = float(row.payment_amount)
    triangle.index.name = "accident_quarter"
    triangle.columns.name = "development_quarter"
    return triangle


def _cumulative_triangle(incremental: pd.DataFrame) -> pd.DataFrame:
    cumulative = incremental.fillna(0.0).cumsum(axis=1)
    cumulative = cumulative.mask(incremental.isna())
    cumulative.index.name = incremental.index.name
    cumulative.columns.name = incremental.columns.name
    return cumulative


def _development_factors(cumulative: pd.DataFrame) -> np.ndarray:
    factors: list[float] = []
    for development in range(cumulative.shape[1] - 1):
        current = cumulative.iloc[:, development]
        following = cumulative.iloc[:, development + 1]
        valid = current.notna() & following.notna() & (current > 0)
        denominator = float(current.loc[valid].sum())
        numerator = float(following.loc[valid].sum())
        raw_factor = numerator / denominator if denominator > 0 else 1.0
        factors.append(max(float(raw_factor), 1.0))
    return np.asarray(factors, dtype=float)


def _earned_premium_by_accident_quarter(
    policies: pd.DataFrame, valuation: pd.Timestamp
) -> pd.DataFrame:
    """Allocate each policy's earned premium to the calendar quarters it was exposed in.

    The reserving triangle is on an accident-quarter basis, so the Bornhuetter-Ferguson
    a-priori ultimate needs premium earned in each accident quarter. A policy's earned
    premium is spread evenly over its earned days (policy_start to the earlier of
    policy_end and the valuation date) and split by calendar-quarter overlap; totals are
    preserved.
    """
    required = {"policy_start", "policy_end", "earned_premium"}
    missing = sorted(required - set(policies.columns))
    if missing:
        raise ValueError("policies is missing required columns: " + ", ".join(missing))
    start = pd.to_datetime(policies["policy_start"], errors="coerce")
    end = pd.to_datetime(policies["policy_end"], errors="coerce")
    if start.isna().any() or end.isna().any():
        raise ValueError("policy_start and policy_end must contain only valid dates")
    if (end < start).any():
        raise ValueError("policy_end cannot be before policy_start")
    premium = pd.to_numeric(policies["earned_premium"], errors="coerce")
    if not np.isfinite(premium).all() or (premium < 0).any():
        raise ValueError("earned_premium must contain only finite non-negative values")

    earned_end = end.where(end <= valuation, valuation)
    earned_days = (earned_end - start).dt.days + 1
    # Policies starting after the valuation date have earned nothing yet.
    active = earned_days > 0
    daily_premium = (premium / earned_days.where(active, 1)).where(active, 0.0)

    records = []
    first = start.loc[active].min() if active.any() else valuation
    for period in pd.period_range(first.to_period("Q"), valuation.to_period("Q"), freq="Q"):
        quarter_start = period.start_time
        quarter_end = period.end_time.normalize()
        overlap = (
            earned_end.where(earned_end <= quarter_end, quarter_end)
            - start.where(start >= quarter_start, quarter_start)
        ).dt.days + 1
        records.append(
            {
                "accident_quarter": str(period),
                "earned_premium": float((daily_premium * overlap.clip(lower=0)).sum()),
            }
        )
    return pd.DataFrame(records, columns=["accident_quarter", "earned_premium"])


def chain_ladder(
    incremental: pd.DataFrame,
    policies: pd.DataFrame,
    claims: pd.DataFrame,
    expected_loss_ratio: float,
    valuation_date: str | pd.Timestamp | None = None,
) -> ReservingResult:
    if (
        isinstance(expected_loss_ratio, (bool, np.bool_))
        or not isinstance(expected_loss_ratio, (int, float, np.integer, np.floating))
        or not np.isfinite(expected_loss_ratio)
        or not 0 <= expected_loss_ratio <= 1
    ):
        raise ValueError("expected_loss_ratio must be a finite numeric value between 0 and 1")
    cumulative = _cumulative_triangle(incremental)
    factors = _development_factors(cumulative)
    factor_table = pd.DataFrame(
        {
            "from_development_quarter": np.arange(len(factors)),
            "to_development_quarter": np.arange(1, len(factors) + 1),
            "age_to_age_factor": factors,
        }
    )

    summary_records: list[dict[str, float | int | str]] = []
    for accident_quarter, row in cumulative.iterrows():
        observed = row.dropna()
        if observed.empty:
            last_development = 0
            latest_paid = 0.0
        else:
            last_development = int(observed.index[-1])
            latest_paid = float(observed.iloc[-1])
        future_factor = float(np.prod(factors[last_development:])) if last_development < len(factors) else 1.0
        chain_ultimate = latest_paid * future_factor
        reported_percentage = min(1.0 / max(future_factor, 1.0), 1.0)
        summary_records.append(
            {
                "accident_quarter": accident_quarter,
                "latest_development_quarter": last_development,
                "latest_paid": latest_paid,
                "chain_ladder_ultimate": chain_ultimate,
                "chain_ladder_unpaid": max(chain_ultimate - latest_paid, 0.0),
                "reported_percentage": reported_percentage,
            }
        )
    summary = pd.DataFrame(summary_records)

    if valuation_date is None:
        # The triangle's last accident quarter is the valuation quarter.
        valuation = pd.Period(str(cumulative.index[-1]), freq="Q").end_time.normalize()
    else:
        valuation = pd.Timestamp(valuation_date)
    premium_by_quarter = _earned_premium_by_accident_quarter(policies, valuation)
    summary = summary.merge(premium_by_quarter, on="accident_quarter", how="left")
    summary["earned_premium"] = summary["earned_premium"].fillna(0.0)
    summary["expected_ultimate"] = summary["earned_premium"] * expected_loss_ratio
    summary["bf_ultimate"] = (
        summary["latest_paid"]
        + summary["expected_ultimate"] * (1.0 - summary["reported_percentage"])
    )
    summary["bf_unpaid"] = np.maximum(summary["bf_ultimate"] - summary["latest_paid"], 0.0)

    # The triangle is on a paid basis, so ultimate minus paid is the whole unpaid liability:
    # case reserves on reported claims plus IBNR. IBNR is what remains after the case
    # reserves already held (ultimate minus reported incurred). It can be negative for a
    # quarter whose case reserves exceed the indicated unpaid amount (case-reserve redundancy).
    case = claims.copy()
    case["accident_quarter"] = pd.to_datetime(case["claim_date"]).dt.to_period("Q").astype(str)
    if "case_reserve" in case.columns:
        case_amount = pd.to_numeric(case["case_reserve"], errors="coerce")
        if not np.isfinite(case_amount).all() or (case_amount < 0).any():
            raise ValueError("case_reserve must contain only finite non-negative values")
        case["case_reserve"] = case_amount
    else:
        case["case_reserve"] = 0.0
    case_by_quarter = case.groupby("accident_quarter", as_index=False)["case_reserve"].sum()
    summary = summary.merge(case_by_quarter, on="accident_quarter", how="left")
    summary["case_reserve"] = summary["case_reserve"].fillna(0.0)
    summary["chain_ladder_ibnr"] = summary["chain_ladder_unpaid"] - summary["case_reserve"]
    summary["bf_ibnr"] = summary["bf_unpaid"] - summary["case_reserve"]

    truth = claims.copy()
    truth["accident_quarter"] = pd.to_datetime(truth["claim_date"]).dt.to_period("Q").astype(str)
    truth_by_quarter = (
        truth.groupby("accident_quarter", as_index=False)["ultimate_incurred_synthetic_truth"]
        .sum()
        .rename(columns={"ultimate_incurred_synthetic_truth": "synthetic_true_ultimate"})
    )
    summary = summary.merge(truth_by_quarter, on="accident_quarter", how="left")
    summary["synthetic_true_ultimate"] = summary["synthetic_true_ultimate"].fillna(0.0)
    denominator = summary["synthetic_true_ultimate"].replace(0, np.nan)
    summary["chain_ladder_error_pct"] = (summary["chain_ladder_ultimate"] - denominator) / denominator
    summary["bf_error_pct"] = (summary["bf_ultimate"] - denominator) / denominator

    total_latest_paid = float(summary["latest_paid"].sum())
    total_chain_ultimate = float(summary["chain_ladder_ultimate"].sum())
    total_bf_ultimate = float(summary["bf_ultimate"].sum())
    total_truth = float(summary["synthetic_true_ultimate"].sum())
    total_case = float(summary["case_reserve"].sum())
    chain_unpaid = max(total_chain_ultimate - total_latest_paid, 0.0)
    bf_unpaid = max(total_bf_ultimate - total_latest_paid, 0.0)
    portfolio_summary = {
        "latest_paid": round(total_latest_paid, 2),
        "case_reserve": round(total_case, 2),
        "chain_ladder_ultimate": round(total_chain_ultimate, 2),
        "chain_ladder_unpaid": round(chain_unpaid, 2),
        "chain_ladder_ibnr": round(chain_unpaid - total_case, 2),
        "bornhuetter_ferguson_ultimate": round(total_bf_ultimate, 2),
        "bornhuetter_ferguson_unpaid": round(bf_unpaid, 2),
        "bornhuetter_ferguson_ibnr": round(bf_unpaid - total_case, 2),
        "synthetic_true_ultimate": round(total_truth, 2),
        "synthetic_true_ibnr": round(total_truth - total_latest_paid - total_case, 2),
        "chain_ladder_total_error_pct": round((total_chain_ultimate - total_truth) / max(total_truth, 1.0), 6),
        "bornhuetter_ferguson_total_error_pct": round((total_bf_ultimate - total_truth) / max(total_truth, 1.0), 6),
    }
    numeric_columns = summary.select_dtypes(include=["number"]).columns
    summary[numeric_columns] = summary[numeric_columns].round(6)
    return ReservingResult(
        incremental_triangle=incremental,
        cumulative_triangle=cumulative,
        development_factors=factor_table,
        accident_period_summary=summary,
        portfolio_summary=portfolio_summary,
    )
