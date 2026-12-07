from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from motor_insurance.config import load_config
from motor_insurance.data_generation import generate_portfolio
from motor_insurance.fraud import score_claims_for_review
from motor_insurance.metrics import build_analysis_frame, compute_portfolio_kpis
from motor_insurance.pricing import fit_pricing_models
from motor_insurance.reserving import build_incremental_triangle, chain_ladder

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ReservingInputControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.claims = pd.DataFrame({"claim_id": ["CLM-001"], "claim_date": ["2025-01-15"]})
        self.payments = pd.DataFrame(
            {
                "claim_id": ["CLM-001"],
                "payment_date": ["2025-01-20"],
                "payment_amount": [1_000.0],
            }
        )

    def test_rejects_payments_for_unknown_claims(self) -> None:
        payments = self.payments.assign(claim_id="CLM-999")

        with self.assertRaisesRegex(
            ValueError, "payments references unknown claim_id values: CLM-999"
        ):
            build_incremental_triangle(self.claims, payments, "2025-03-31")

    def test_rejects_payments_before_claim_date(self) -> None:
        payments = self.payments.assign(payment_date="2025-01-14")

        with self.assertRaisesRegex(ValueError, "payment_date cannot be before claim_date"):
            build_incremental_triangle(self.claims, payments, "2025-03-31")

    def test_rejects_non_finite_or_negative_payment_amounts(self) -> None:
        for invalid_amount in (np.inf, np.nan, -1.0):
            with self.subTest(payment_amount=invalid_amount):
                payments = self.payments.assign(payment_amount=invalid_amount)

                with self.assertRaisesRegex(
                    ValueError,
                    "payment_amount must contain only finite non-negative values",
                ):
                    build_incremental_triangle(self.claims, payments, "2025-03-31")


class PipelineComponentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        base_config = load_config(PROJECT_ROOT / "config" / "project.yaml")
        cls.config = replace(base_config, n_policies=6_000)
        cls.datasets = generate_portfolio(cls.config)
        cls.analysis = build_analysis_frame(
            cls.datasets["policies"],
            cls.datasets["customers"],
            cls.datasets["vehicles"],
            cls.datasets["claims"],
        )

    def test_generation_is_referentially_consistent(self) -> None:
        policies = self.datasets["policies"]
        claims = self.datasets["claims"]
        payments = self.datasets["claim_payments"]
        self.assertEqual(policies["policy_id"].nunique(), len(policies))
        self.assertTrue(claims["policy_id"].isin(policies["policy_id"]).all())
        self.assertTrue(payments["claim_id"].isin(claims["claim_id"]).all())
        self.assertTrue((policies["exposure_years"] > 0).all())

    def test_generation_is_deterministic(self) -> None:
        second = generate_portfolio(self.config)
        first_values = self.datasets["policies"].head(20)["annual_written_premium"].to_numpy()
        second_values = second["policies"].head(20)["annual_written_premium"].to_numpy()
        np.testing.assert_allclose(first_values, second_values)

    def test_portfolio_metrics_are_coherent(self) -> None:
        metrics = compute_portfolio_kpis(
            self.datasets["policies"],
            self.datasets["claims"],
            expense_ratio=self.config.expense_ratio,
        )
        self.assertGreater(metrics["claim_frequency"], 0)
        self.assertGreater(metrics["average_incurred_severity"], 0)
        self.assertGreater(metrics["combined_ratio"], metrics["loss_ratio"])

    def test_portfolio_metrics_reject_invalid_financial_inputs(self) -> None:
        for expense_ratio in (True, -0.1, 1.0, np.nan):
            with (
                self.subTest(expense_ratio=expense_ratio),
                self.assertRaisesRegex(ValueError, "expense_ratio"),
            ):
                compute_portfolio_kpis(
                    self.datasets["policies"], self.datasets["claims"], expense_ratio
                )
        with self.assertRaisesRegex(ValueError, "finite numeric"):
            compute_portfolio_kpis(
                self.datasets["policies"].assign(earned_premium=np.inf),
                self.datasets["claims"],
                self.config.expense_ratio,
            )

    def test_pricing_predictions_are_positive(self) -> None:
        result = fit_pricing_models(self.analysis, self.config)
        self.assertTrue((result.scores["predicted_annual_frequency"] > 0).all())
        self.assertTrue((result.scores["predicted_average_severity"] > 0).all())
        self.assertGreater(result.metrics["oot_policy_count"], 0)

    def test_pricing_fit_is_converged_and_row_order_invariant(self) -> None:
        # A loosely converged solver stops at a point that depends on floating-point
        # summation order, so the published coefficients drifted with the BLAS kernel
        # of the CI runner. A converged fit must not depend on row order either.
        first = fit_pricing_models(self.analysis, self.config)
        shuffled = self.analysis.sample(frac=1.0, random_state=7).reset_index(drop=True)
        second = fit_pricing_models(shuffled, self.config)
        for table in ("frequency_coefficients", "severity_coefficients"):
            left = getattr(first, table).set_index("feature")["log_link_coefficient"]
            right = getattr(second, table).set_index("feature")["log_link_coefficient"]
            with self.subTest(table=table):
                np.testing.assert_allclose(
                    left.sort_index(), right.sort_index(), rtol=1e-9, atol=1e-10
                )

    def test_pricing_rejects_invalid_exposure_and_margin_inputs(self) -> None:
        for column, value, message in (
            ("exposure_years", 0.0, "exposure_years"),
            ("claim_count", 1.5, "claim_count"),
            ("commission_ratio", 1.0, "commission_ratio"),
            ("commission_ratio", 1.0 - self.config.expense_ratio, "premium margin"),
        ):
            invalid = self.analysis.copy()
            if column == "claim_count":
                invalid[column] = invalid[column].astype(float)
            invalid.loc[invalid.index[0], column] = value
            with (
                self.subTest(column=column, value=value),
                self.assertRaisesRegex(ValueError, message),
            ):
                fit_pricing_models(invalid, self.config)

    def test_reserving_outputs_are_non_negative(self) -> None:
        triangle = build_incremental_triangle(
            self.datasets["claims"],
            self.datasets["claim_payments"],
            self.config.valuation_date,
        )
        result = chain_ladder(
            triangle,
            self.datasets["policies"],
            self.datasets["claims"],
            self.config.expected_loss_ratio,
        )
        summary = result.portfolio_summary
        self.assertGreaterEqual(summary["chain_ladder_unpaid"], 0)
        self.assertGreaterEqual(summary["bornhuetter_ferguson_unpaid"], 0)
        # Paid-basis methods: unpaid = case reserves held + IBNR, so IBNR excludes case reserves.
        reported_case = float(self.datasets["claims"]["case_reserve"].sum())
        self.assertAlmostEqual(summary["case_reserve"], reported_case, places=1)
        for method in ("chain_ladder", "bornhuetter_ferguson"):
            self.assertAlmostEqual(
                summary[f"{method}_unpaid"],
                summary["case_reserve"] + summary[f"{method}_ibnr"],
                places=1,
            )
        self.assertTrue((result.development_factors["age_to_age_factor"] >= 1).all())

    def test_reserving_rejects_invalid_expected_loss_ratios(self) -> None:
        triangle = build_incremental_triangle(
            self.datasets["claims"], self.datasets["claim_payments"], self.config.valuation_date
        )
        for ratio in (True, "0.7", -0.01, 1.01, np.nan, np.inf):
            with self.subTest(expected_loss_ratio=ratio), self.assertRaisesRegex(
                ValueError, "expected_loss_ratio"
            ):
                chain_ladder(
                    triangle, self.datasets["policies"], self.datasets["claims"], ratio
                )

    def test_fraud_triage_has_human_control_boundary(self) -> None:
        result = score_claims_for_review(self.datasets["claims"], self.config.fraud_alert_rate)
        self.assertEqual(result.metrics["automated_claim_denials"], 0)
        self.assertTrue(
            result.scored_claims["decision_boundary"].str.contains("Human review").all()
        )
        self.assertTrue(result.scored_claims["triage_score"].between(0, 100).all())

    def test_repeated_claimant_uses_only_claims_reported_earlier(self) -> None:
        claims = self.datasets["claims"].head(3).copy()
        claims["customer_id"] = ["CUS-A", "CUS-A", "CUS-B"]
        claims["report_date"] = pd.to_datetime(["2024-03-01", "2024-09-01", "2024-05-01"])
        claims["policy_tenure_days"] = 200
        claims["report_delay_days"] = 1
        claims["loss_hour"] = 12
        claims["garage_watchlist_signal"] = False
        result = score_claims_for_review(claims, alert_rate=1.0).scored_claims
        self.assertEqual(result["prior_customer_claims"].tolist(), [0, 1, 0])
        repeated = result["reason_codes"].str.contains("REPEATED_CLAIMANT").tolist()
        # The first CUS-A claim could not know about the claim reported six months later.
        self.assertEqual(repeated, [False, True, False])

    def test_review_queue_respects_alert_rate_when_scores_tie(self) -> None:
        claims = self.datasets["claims"].head(20).copy()
        claims["customer_id"] = [f"CUS-{i}" for i in range(20)]
        claims["policy_tenure_days"] = 10  # every claim scores the same short-tenure points
        claims["report_delay_days"] = 1
        claims["loss_hour"] = 12
        claims["garage_watchlist_signal"] = False
        claims["incurred_amount"] = 1_000.0
        claims.loc[claims.index[7], "incurred_amount"] = 5_000.0
        result = score_claims_for_review(claims, alert_rate=0.05)
        self.assertEqual(result.metrics["alert_count"], 1)
        # The largest exposure wins the single tied review slot.
        self.assertTrue(result.scored_claims.loc[claims.index[7], "review_recommended"])

    def test_fraud_triage_rejects_ambiguous_boolean_signals(self) -> None:
        claims = self.datasets["claims"].head(3).copy()
        for column, value in (("garage_watchlist_signal", "False"), ("fraud_synthetic_truth", 0)):
            invalid = claims.copy()
            invalid[column] = value
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, column):
                score_claims_for_review(invalid)

    def test_fraud_triage_rejects_invalid_alert_rates(self) -> None:
        claims = self.datasets["claims"].head(3)
        for alert_rate in (0, -0.1, 1.1, float("nan"), True):
            with (
                self.subTest(alert_rate=alert_rate),
                self.assertRaisesRegex(ValueError, "alert_rate"),
            ):
                score_claims_for_review(claims, alert_rate=alert_rate)

    def test_fraud_triage_rejects_malformed_claim_inputs(self) -> None:
        claims = self.datasets["claims"].head(3).copy()
        invalid_cases = (
            ("incurred_amount", float("inf"), "finite"),
            ("policy_tenure_days", -1, "cannot be negative"),
            ("report_delay_days", -1, "cannot be negative"),
            ("loss_hour", 24, "loss_hour"),
            ("customer_id", " ", "customer_id"),
        )
        for column, value, message in invalid_cases:
            invalid = claims.copy()
            invalid.loc[invalid.index[0], column] = value
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, message):
                score_claims_for_review(invalid)
        with self.assertRaisesRegex(ValueError, "missing required"):
            score_claims_for_review(claims.drop(columns=["claim_id"]))


if __name__ == "__main__":
    unittest.main()
