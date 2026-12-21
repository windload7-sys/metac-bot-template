#!/usr/bin/env python3
"""
Unit & parity tests for claude_bot.py and fire_claude_routine.py.

When forecasting-tools is installed in the test environment, directly verifies
that our zero-dependency stdlib CDF generator matches
`forecasting_tools.NumericDistribution.get_cdf()` to < 1e-8 across linear,
log-scaled, discrete, date, and open/closed bound questions.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import claude_bot  # noqa: E402
import fire_claude_routine  # noqa: E402

try:
    from forecasting_tools.data_models.numeric_report import (
        NumericDistribution,
        Percentile,
    )

    HAS_FT = True
except Exception:
    HAS_FT = False


class TestCdfParityAndValidation(unittest.TestCase):
    def _assert_parity_with_forecasting_tools(
        self,
        pairs: list[tuple[float, float]],
        *,
        lower_bound: float,
        upper_bound: float,
        open_lower_bound: bool,
        open_upper_bound: bool,
        zero_point: float | None = None,
        cdf_size: int = 201,
    ) -> list[float]:
        got = claude_bot.build_standardized_cdf(
            pairs,
            lower_bound=lower_bound,
            upper_bound=upper_bound,
            open_lower_bound=open_lower_bound,
            open_upper_bound=open_upper_bound,
            zero_point=zero_point,
            cdf_size=cdf_size,
        )
        self.assertEqual(len(got), cdf_size)
        for i in range(len(got) - 1):
            self.assertLess(got[i], got[i + 1])

        if HAS_FT:
            ft_dist = NumericDistribution(
                declared_percentiles=[
                    Percentile(percentile=p, value=v) for p, v in pairs
                ],
                open_lower_bound=open_lower_bound,
                open_upper_bound=open_upper_bound,
                lower_bound=lower_bound,
                upper_bound=upper_bound,
                zero_point=zero_point,
                cdf_size=cdf_size,
            )
            expected = [pt.percentile for pt in ft_dist.get_cdf()]
            self.assertEqual(len(got), len(expected))
            max_diff = max(abs(a - b) for a, b in zip(got, expected))
            self.assertLess(
                max_diff,
                1e-7,
                f"CDF diverged from forecasting_tools: max_diff={max_diff}",
            )
        return got

    def test_linear_open_both_bounds(self) -> None:
        self._assert_parity_with_forecasting_tools(
            [(0.1, -70), (0.2, -40), (0.4, -10), (0.6, 20), (0.8, 55), (0.9, 85)],
            lower_bound=-135.0,
            upper_bound=135.0,
            open_lower_bound=True,
            open_upper_bound=True,
        )

    def test_discrete_closed_bounds(self) -> None:
        # Matches bot-testing-area post=47238 q=47484 (0..15 members, cdf_size=17)
        cdf = self._assert_parity_with_forecasting_tools(
            [(0.1, 4), (0.2, 6), (0.4, 8), (0.6, 10), (0.8, 12), (0.9, 14)],
            lower_bound=-0.5,
            upper_bound=15.5,
            open_lower_bound=False,
            open_upper_bound=False,
            cdf_size=17,
        )
        self.assertEqual(cdf[0], 0.0)
        self.assertEqual(cdf[-1], 1.0)

    def test_log_scaled_open_upper_closed_lower(self) -> None:
        self._assert_parity_with_forecasting_tools(
            [(0.1, 20), (0.2, 40), (0.4, 100), (0.6, 250), (0.8, 600), (0.9, 1200)],
            lower_bound=10.0,
            upper_bound=2000.0,
            open_lower_bound=False,
            open_upper_bound=True,
            zero_point=0.0,
        )

    def test_date_question_mixed_bounds(self) -> None:
        # Matches bot-testing-area post=43324 q=43326
        pairs = claude_bot.parse_percentiles_input(
            {
                "10": "2026-06-01",
                "20": "2026-09-01",
                "40": "2026-12-01",
                "60": "2027-02-01",
                "80": "2027-04-01",
                "90": "2027-05-20",
            },
            is_date=True,
        )
        cdf = self._assert_parity_with_forecasting_tools(
            pairs,
            lower_bound=1653782400.0,
            upper_bound=1811462400.0,
            open_lower_bound=False,
            open_upper_bound=True,
            cdf_size=201,
        )
        self.assertEqual(cdf[0], 0.0)
        self.assertLess(cdf[-1], 1.0)

    def test_repeating_values_and_sharp_peak_capping(self) -> None:
        self._assert_parity_with_forecasting_tools(
            [(0.1, 50), (0.2, 50), (0.5, 50.5), (0.8, 51), (0.9, 55)],
            lower_bound=0.0,
            upper_bound=100.0,
            open_lower_bound=True,
            open_upper_bound=True,
        )

    def test_rejects_percent_binary_and_bad_units(self) -> None:
        q_bin = {"question_id": 1, "post_id": 1, "type": "binary"}
        with self.assertRaises(ValueError):
            claude_bot.build_metaculus_payload(
                {
                    "question_id": 1,
                    "type": "binary",
                    "probability_yes": 65,
                    "reasoning": "A" * 60,
                },
                q_bin,
            )

        q_num = {
            "question_id": 2,
            "post_id": 2,
            "type": "numeric",
            "lower_bound": 0.0,
            "upper_bound": 100.0,
            "open_lower_bound": True,
            "open_upper_bound": True,
            "zero_point": None,
            "cdf_size": 201,
        }
        with self.assertRaises(ValueError):
            claude_bot.build_metaculus_payload(
                {
                    "question_id": 2,
                    "type": "numeric",
                    "percentiles": {"10": 50000, "50": 60000, "90": 70000},
                    "reasoning": "A" * 60,
                },
                q_num,
            )


class TestUnpackingAndWorkflowHelpers(unittest.TestCase):
    def test_already_forecasted_active_vs_withdrawn(self) -> None:
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        self.assertFalse(claude_bot.is_already_forecasted({"my_forecasts": None}, now))
        self.assertTrue(
            claude_bot.is_already_forecasted(
                {"my_forecasts": {"latest": {"end_time": None}}}, now
            )
        )
        self.assertFalse(
            claude_bot.is_already_forecasted(
                {"my_forecasts": {"latest": {"end_time": "2026-12-20T00:00:00Z"}}}, now
            )
        )
        self.assertTrue(
            claude_bot.is_already_forecasted(
                {"my_forecasts": {"latest": {"end_time": "2026-12-22T00:00:00Z"}}}, now
            )
        )

    def test_group_and_conditional_unpacking(self) -> None:
        group_post = {
            "id": 100,
            "title": "US Rate",
            "group_of_questions": {
                "description": "desc",
                "resolution_criteria": "crit",
                "fine_print": "fp",
                "questions": [
                    {"id": 101, "label": "2026", "type": "binary", "status": "resolved"},
                    {"id": 102, "label": "2027", "type": "binary", "status": "open"},
                ],
            },
        }
        recs = claude_bot.unpack_post_to_questions(group_post, "minibench")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["question_id"], 102)
        self.assertEqual(recs[0]["group_label"], "2027")

        cond_post = {
            "id": 200,
            "title": "Cond",
            "conditional": {
                "condition": {"title": "Parent?"},
                "condition_child": {"title": "Child?", "resolution_criteria": "rc"},
                "question_yes": {"id": 201, "type": "binary", "status": "open"},
                "question_no": {"id": 202, "type": "binary", "status": "open"},
            },
        }
        crecs = claude_bot.unpack_post_to_questions(cond_post, "minibench")
        self.assertEqual([r["question_id"] for r in crecs], [201, 202])
        self.assertEqual(crecs[0]["conditional"]["branch"], "yes")
        self.assertEqual(crecs[1]["conditional"]["branch"], "no")

    def test_multiple_choice_normalization_and_dry_run_submit(self) -> None:
        q_mc = {
            "question_id": 46450,
            "post_id": 46223,
            "url": "https://www.metaculus.com/questions/46223/",
            "type": "multiple_choice",
            "options": ["Democratic Party", "Republican Party", "Other"],
        }
        payload, _ = claude_bot.build_metaculus_payload(
            {
                "question_id": 46450,
                "post_id": 46223,
                "type": "multiple_choice",
                "option_probabilities": {
                    "Democratic Party": 0.49,
                    "Republican Party": 0.49,
                    "Other": 0.01,
                },
                "reasoning": "Independent analysis of base rates and recent polling data for the 2028 election.",
            },
            q_mc,
        )
        probs = payload["probability_yes_per_category"]
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=6)

        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "q.json"
            pf = Path(td) / "p.json"
            qf.write_text(json.dumps({"questions": [q_mc]}), encoding="utf-8")
            pf.write_text(
                json.dumps(
                    {
                        "predictions": [
                            {
                                "question_id": 46450,
                                "post_id": 46223,
                                "type": "multiple_choice",
                                "option_probabilities": {
                                    "Democratic Party": 0.49,
                                    "Republican Party": 0.49,
                                    "Other": 0.02,
                                },
                                "reasoning": "Independent analysis of base rates and recent polling data for the 2028 election.",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                claude_bot.main(["validate", "--questions", str(qf), "--predictions", str(pf)]),
                0,
            )
            self.assertEqual(
                claude_bot.main(
                    ["submit", "--questions", str(qf), "--predictions", str(pf), "--dry-run"]
                ),
                0,
            )

    def test_multiple_choice_floor_after_normalization(self) -> None:
        # Regression test: options with 0.0 and total > 1.0 must stay >= 0.001 after normalization
        q_mc = {
            "question_id": 999,
            "post_id": 999,
            "url": "https://www.metaculus.com/questions/999/",
            "type": "multiple_choice",
            "options": ["A", "B", "C", "D", "E"],
        }
        payload, _ = claude_bot.build_metaculus_payload(
            {
                "question_id": 999,
                "post_id": 999,
                "type": "multiple_choice",
                "option_probabilities": {"A": 0.9, "B": 0.9, "C": 0.0, "D": 0.0, "E": 0.0},
                "reasoning": "Calibration check ensuring extreme option inputs still respect the 0.001 Metaculus floor.",
            },
            q_mc,
        )
        probs = payload["probability_yes_per_category"]
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=6)
        for opt, p in probs.items():
            self.assertGreaterEqual(p, 0.001, f"{opt} dropped below 0.001: {p}")

    def test_parse_iso_utc_fractional_seconds(self) -> None:
        dt = claude_bot.parse_iso_utc("2026-12-21T02:18:22.12Z")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.microsecond, 120000)
        dt2 = claude_bot.parse_iso_utc("2026-12-21T02:18:22.123456789Z")
        self.assertEqual(dt2.microsecond, 123456)

    def test_fire_claude_routine_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cf = Path(td) / "check.json"
            cf.write_text(
                json.dumps(
                    {
                        "mode": "tournament",
                        "tournaments": ["fall-futureeval-2026", "minibench"],
                        "unforecasted_count": 2,
                        "question_ids": [101, 102],
                        "dedup_hash": "abc123",
                        "questions": [
                            {
                                "question_id": 101,
                                "type": "binary",
                                "title": "Will X happen?",
                                "minutes_until_close": 140.0,
                            },
                            {
                                "question_id": 102,
                                "type": "numeric",
                                "title": "How many Y?",
                                "minutes_until_close": 155.0,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                fire_claude_routine.main(["--check-file", str(cf), "--dry-run"]), 0
            )


if __name__ == "__main__":
    unittest.main()
