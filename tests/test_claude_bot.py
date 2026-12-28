#!/usr/bin/env python3
"""
Unit & parity tests for claude_bot.py and fire_claude_routine.py.

When forecasting-tools is installed in the test environment, directly verifies
that our zero-dependency stdlib CDF generator matches
`forecasting_tools.NumericDistribution.get_cdf()` to < 1e-8 across linear,
log-scaled, discrete, date, and open/closed bound questions.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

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


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


class TestSeasonDiscovery(unittest.TestCase):
    def _discover(self, now: datetime, listing, lookups: dict[str, object]) -> list[str]:
        """Run discover_tournaments against a fake API. Unknown seasons answer 404."""

        def fake(method: str, url: str, **kwargs: object) -> object:
            if "/projects/tournaments/?" in url:
                if isinstance(listing, Exception):
                    raise listing
                return listing
            slug = url.rstrip("/").rsplit("/", 1)[-1]
            answer = lookups.get(slug, RuntimeError(f"HTTP 404 on GET {url}: not found"))
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(claude_bot, "http_json", side_effect=fake), mock.patch.dict(
            claude_bot.os.environ, {"METACULUS_TOURNAMENTS": ""}
        ), contextlib.redirect_stderr(io.StringIO()):
            return claude_bot.discover_tournaments(now_utc=now)

    FALL = {
        "id": 33121,
        "slug": "fall-futureeval-2026",
        "name": "Fall 2026 FutureEval Bot Tournament",
        "start_date": "2026-09-28T00:00:00Z",
        "close_date": "2027-03-05T00:00:00Z",
    }

    def test_season_names_cover_the_whole_year(self) -> None:
        names = claude_bot.expected_season_slugs
        self.assertEqual(names(_utc(2026, 12, 28)), ["fall-futureeval-2026", "spring-futureeval-2027"])
        self.assertEqual(names(_utc(2027, 1, 25)), ["fall-futureeval-2026", "spring-futureeval-2027"])
        self.assertEqual(names(_utc(2027, 5, 20)), ["spring-futureeval-2027", "summer-futureeval-2027"])
        for month in range(1, 13):
            self.assertTrue(names(_utc(2027, month, 15)), f"no season expected in month {month}")

    def test_unlisted_season_is_found_by_name(self) -> None:
        spring = {"id": 33232, "close_date": "2027-07-15T00:00:00Z"}
        got = self._discover(_utc(2026, 12, 28), [self.FALL], {"spring-futureeval-2027": spring})
        self.assertEqual(got, ["fall-futureeval-2026", "spring-futureeval-2027", "minibench"])

    def test_missing_or_finished_season_is_skipped(self) -> None:
        now = _utc(2026, 12, 28)
        self.assertEqual(self._discover(now, [self.FALL], {}), ["fall-futureeval-2026", "minibench"])
        old = {"id": 1, "close_date": "2026-11-01T00:00:00Z"}
        got = self._discover(now, [self.FALL], {"spring-futureeval-2027": old})
        self.assertNotIn("spring-futureeval-2027", got)

    def test_season_survives_a_failing_list_and_lookup(self) -> None:
        down = RuntimeError("HTTP 503 on GET")
        got = self._discover(
            _utc(2027, 2, 1), down, {"spring-futureeval-2027": down}
        )
        self.assertEqual(got, ["spring-futureeval-2027", "minibench"])


class TestFetchKeepsGoing(unittest.TestCase):
    def _fetch(self, answers) -> list[int]:
        with mock.patch.object(claude_bot, "http_json", side_effect=answers), mock.patch.object(
            claude_bot.time, "sleep"
        ), mock.patch.object(
            claude_bot, "get_metaculus_headers", return_value={}
        ), contextlib.redirect_stderr(io.StringIO()):
            return [
                q["question_id"]
                for q in claude_bot.fetch_open_questions(["bad-season", "minibench"])
            ]

    @staticmethod
    def _post(pid: int, hours: float, forecast: bool = False) -> dict:
        close = datetime.now(timezone.utc) + timedelta(hours=hours)
        return {
            "id": pid,
            "question": {
                "id": pid + 1000,
                "type": "binary",
                "status": "open",
                "title": f"Question {pid}",
                "scheduled_close_time": close.isoformat(),
                "my_forecasts": {"latest": {"end_time": None}} if forecast else None,
            },
        }

    def test_one_bad_tournament_does_not_stop_the_run(self) -> None:
        late, soon, done = self._post(1, 2.5), self._post(2, 1), self._post(3, 2, forecast=True)

        def answers(method: str, url: str, **kwargs: object) -> dict:
            if "bad-season" in url:
                raise RuntimeError("HTTP 400 on GET: does not exist")
            if "tournaments=minibench" in url:
                return {"results": [late, soon, done]}
            if url.endswith("/posts/1/"):
                raise RuntimeError("HTTP 500 on GET")  # Unreadable detail: keep the question
            return soon if url.endswith("/posts/2/") else done

        self.assertEqual(self._fetch(answers), [1002, 1001])

    def test_reading_stops_at_the_first_empty_page(self) -> None:
        post, urls = self._post(1, 2), []

        def answers(method: str, url: str, **kwargs: object) -> dict:
            urls.append(url)
            if "/posts/?" not in url:
                return post
            first = "offset" not in url and "minibench" in url
            return {"results": [post] if first else [], "next": url + "&offset=100"}

        self.assertEqual(self._fetch(answers), [1001])
        self.assertEqual(len(urls), 4)  # One empty season, two MiniBench pages, one detail

    def test_all_tournaments_failing_is_an_error(self) -> None:
        with self.assertRaises(RuntimeError):
            self._fetch(RuntimeError("HTTP 500 on GET"))


class TestDiscreteOutcomes(unittest.TestCase):
    COUNT = {
        "question_id": 1,
        "post_id": 1,
        "url": "u",
        "type": "discrete",
        "tournament": "minibench",
        "lower_bound": -0.5,
        "upper_bound": 8.5,
        "open_lower_bound": False,
        "open_upper_bound": True,
        "cdf_size": 10,
    }
    WHY = "Counted the alerts of the last thirty days and applied a Poisson rate."

    def _cdf(self, probs: dict, **change: object) -> list[float]:
        question = {**self.COUNT, **change}
        pred = {"type": "discrete", "outcome_probabilities": probs, "reasoning": self.WHY}
        return claude_bot.build_metaculus_payload(pred, question)[0]["continuous_cdf"]

    def test_each_outcome_keeps_its_probability(self) -> None:
        cdf = self._cdf({"0": 0.5, "1": 0.3, "2": 0.1, "4": 0.05, "above": 0.05})
        self.assertEqual(len(cdf), 10)
        self.assertEqual(cdf[0], 0.0)
        pmf = [b - a for a, b in zip(cdf, cdf[1:])]
        for got, want in zip(pmf, [0.5, 0.3, 0.1, 0.0, 0.05, 0, 0, 0, 0]):
            self.assertAlmostEqual(got, want, delta=0.008)
        self.assertAlmostEqual(1 - cdf[-1], 0.05, delta=0.002)
        self.assertGreaterEqual(min(pmf), 0.01 / 9 - 1e-9)  # Server minimum per step

    def test_half_steps_and_listed_outcomes(self) -> None:
        q = {**self.COUNT, "lower_bound": -0.25, "upper_bound": 6.25, "cdf_size": 14}
        self.assertEqual(claude_bot.discrete_outcomes(q)[:4], [0.0, 0.5, 1.0, 1.5])
        cdf = self._cdf({"0.5": 0.9, "6": 0.1}, lower_bound=-0.25, upper_bound=6.25, cdf_size=14)
        self.assertAlmostEqual(cdf[2] - cdf[1], 0.9, delta=0.02)
        rec = claude_bot._normalize_question_record(
            {"id": 5},
            {
                "id": 6,
                "type": "discrete",
                "status": "open",
                "open_upper_bound": True,
                "scaling": {"range_min": 0.5, "range_max": 5.5, "inbound_outcome_count": 5},
            },
            "minibench",
        )
        self.assertEqual(rec["outcomes"], [1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(rec["outcome_step"], 1.0)

    def test_bad_outcome_input_is_rejected(self) -> None:
        for probs in (
            {"0": 0.5, "9": 0.5},  # Outside the range, must be "above"
            {"0.5": 1.0},  # Between two outcomes
            {"0": 0.5, "1": 0.2},  # Does not sum to 1
            {"0": 0.9, "below": 0.1},  # The lower bound is closed
            {"0": 60, "1": 40},  # Percentages
        ):
            with self.assertRaises(ValueError, msg=str(probs)):
                self._cdf(probs)

    def test_percentile_keys_share_one_scale(self) -> None:
        def ps(raw: object) -> list[float]:
            return [p for p, _ in claude_bot.parse_percentiles_input(raw)]

        self.assertEqual(ps({"1": 2, "5": 3, "50": 4, "99": 9}), [0.01, 0.05, 0.5, 0.99])
        self.assertEqual(ps({"0.01": 2, "0.5": 4, "0.99": 9}), [0.01, 0.5, 0.99])
        self.assertEqual(ps({"p1": 2, "99.5%": 4}), [0.01, 0.995])

    def test_summary_reads_back_in_question_units(self) -> None:
        log_q = {
            "type": "numeric",
            "lower_bound": 1.0,
            "upper_bound": 1000.0,
            "zero_point": 0.0,
            "open_lower_bound": True,
            "open_upper_bound": True,
        }
        pairs = [(0.05, 5.0), (0.5, 60.0), (0.95, 400.0)]
        cdf = claude_bot.build_standardized_cdf(
            pairs,
            lower_bound=1.0,
            upper_bound=1000.0,
            open_lower_bound=True,
            open_upper_bound=True,
            zero_point=0.0,
        )
        self.assertAlmostEqual(claude_bot._cdf_quantile(cdf, 0.5, log_q), 60.0, delta=2.0)
        self.assertIn("P50=", claude_bot.describe_cdf(cdf, log_q))
        text = claude_bot.describe_cdf(self._cdf({"3": 0.7, "4": 0.3}), self.COUNT)
        self.assertIn("3:69", text)


class TestQuestionFolders(unittest.TestCase):
    WHY = "Checked the primary source, the base rate and what is left of the window."
    BINARY = {
        "question_id": 77,
        "post_id": 7,
        "url": "https://www.metaculus.com/questions/7/",
        "type": "binary",
        "title": "Will it happen?",
        "tournament": "spring-futureeval-2027",
        "minutes_until_close": 90.0,
    }
    NUMERIC = {
        **BINARY,
        "question_id": 78,
        "type": "numeric",
        "lower_bound": 0.0,
        "upper_bound": 100.0,
        "open_lower_bound": True,
        "open_upper_bound": True,
        "zero_point": None,
        "cdf_size": 201,
    }

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _folder(self, question: dict, forecasts: list[dict], review: object = None) -> Path:
        claude_bot.write_question_folders([question], self.root)
        folder = self.root / str(question["question_id"])
        for i, fields in enumerate(forecasts, 1):
            pred = {
                "question_id": question["question_id"],
                "post_id": question["post_id"],
                "type": question["type"],
                "reasoning": self.WHY,
                **fields,
            }
            (folder / f"forecast_{i}.json").write_text(json.dumps(pred), encoding="utf-8")
        if review is not None:
            text = review if isinstance(review, str) else json.dumps(review)
            (folder / "review.json").write_text(text, encoding="utf-8")
        return folder

    def _run(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = claude_bot.main(list(argv))
        return code, out.getvalue()

    def _final(self, folder: Path) -> dict:
        code, text = self._run("finish", "--dir", str(folder), "--dry-run")
        self.assertEqual(code, 0, text)
        self.assertIn("DRY-RUN", text)
        return json.loads((folder / "final.json").read_text(encoding="utf-8"))

    def test_plan_lines_and_stale_files(self) -> None:
        folder = self._folder(self.BINARY, [{"probability_yes": 0.4}], {"decision": "keep"})
        mini = {**self.BINARY, "question_id": 79, "tournament": "minibench"}
        lines = claude_bot.write_question_folders([self.BINARY, mini], self.root)
        self.assertIn("3 forecasters + critic", lines[0])
        self.assertIn("1 forecaster, no critic", lines[1])
        self.assertEqual([f.name for f in folder.iterdir()], ["question.json"])

    def test_binary_median_ignores_one_odd_forecast(self) -> None:
        folder = self._folder(
            self.BINARY, [{"probability_yes": p} for p in (0.62, 0.02, 0.7)]
        )
        code, text = self._run("combine", "--dir", str(folder))
        self.assertEqual(code, 0, text)
        self.assertIn("large disagreement", text)
        self.assertAlmostEqual(self._final(folder)["probability_yes"], 0.62)

    def test_unusable_forecast_is_left_out(self) -> None:
        folder = self._folder(self.BINARY, [{"probability_yes": 0.3}, {"probability_yes": 30}])
        code, text = self._run("combine", "--dir", str(folder))
        self.assertEqual(code, 0)
        self.assertIn("ERR  forecast_2.json", text)
        self.assertAlmostEqual(self._final(folder)["probability_yes"], 0.3)
        empty = self._folder({**self.BINARY, "question_id": 80}, [])
        self.assertEqual(self._run("finish", "--dir", str(empty), "--dry-run")[0], 1)

    def test_distributions_are_averaged(self) -> None:
        low = {"percentiles": {"5": 10, "50": 20, "95": 30}}
        high = {"percentiles": {"5": 60, "50": 70, "95": 80}}
        folder = self._folder(self.NUMERIC, [low, low, high])
        final = self._final(folder)
        cdf = final["continuous_cdf"]
        self.assertEqual(len(cdf), 201)
        self.assertAlmostEqual(cdf[90], 2 / 3, delta=0.03)  # 45 lies between the two groups
        self.assertIn("large disagreement", (folder / "summary.txt").read_text(encoding="utf-8"))
        claude_bot._check_cdf(cdf, cdf_size=201, open_lower_bound=True, open_upper_bound=True)

    def test_multiple_choice_stays_normalized(self) -> None:
        question = {**self.BINARY, "type": "multiple_choice", "options": ["A", "B", "C"]}
        rows = [(0.8, 0.1, 0.1), (0.5, 0.4, 0.1), (0.6, 0.1, 0.3)]
        folder = self._folder(
            question, [{"option_probabilities": dict(zip("ABC", r))} for r in rows]
        )
        probs = self._final(folder)["option_probabilities"]
        self.assertAlmostEqual(sum(probs.values()), 1.0)
        self.assertAlmostEqual(probs["A"] / probs["B"], 6.0)

    def test_review_can_keep_change_or_fail_safely(self) -> None:
        rows = [{"probability_yes": p} for p in (0.5, 0.6, 0.7)]
        why = "The deadline already passed yesterday, so the outcome is known."
        change = {"decision": "change", "probability_yes": 0.97, "reasoning": why}
        final = self._final(self._folder(self.BINARY, rows, change))
        self.assertAlmostEqual(final["probability_yes"], 0.97)
        self.assertIn(why, final["reasoning"])
        self.assertIn("3 independent forecast(s)", final["reasoning"])

        keep = {"decision": "keep", "probability_yes": 0.01, "reasoning": why}
        self.assertAlmostEqual(
            self._final(self._folder(self.BINARY, rows, keep))["probability_yes"], 0.6
        )
        for broken in ("{not json", {"decision": "change", "probability_yes": 97}, "[]"):
            final = self._final(self._folder(self.BINARY, rows, broken))
            self.assertAlmostEqual(final["probability_yes"], 0.6, msg=str(broken))

    # --- waiting for the agents ---

    MINI = {**BINARY, "question_id": 90, "tournament": "minibench"}
    YES = {"probability_yes": 0.6}

    @staticmethod
    def _age(folder: Path, minutes: float, *names: str) -> None:
        then = time.time() - minutes * 60
        for name in names:
            os.utime(folder / name, (then, then))

    def _step(self, folder: Path) -> str:
        return claude_bot.next_step(folder)[0]

    def test_wait_until_all_forecasts_are_in(self) -> None:
        folder = self._folder(self.BINARY, [self.YES, self.YES, {"probability_yes": 60}])
        names = [f"forecast_{i}.json" for i in (1, 2, 3)]
        self._age(folder, 2, *names)
        self.assertEqual(claude_bot.next_step(folder), ("wait", "2 of 3 forecasts in"))
        fixed = (folder / names[0]).read_text(encoding="utf-8")
        (folder / names[2]).write_text(fixed, encoding="utf-8")
        self.assertEqual(self._step(folder), "wait", "a file just written may still change")
        self._age(folder, 2, names[2])
        self.assertEqual(self._step(folder), "combine")

    def test_late_agents_are_not_waited_for_forever(self) -> None:
        folder = self._folder(self.BINARY, [self.YES])
        self._age(folder, claude_bot.FORECAST_PATIENCE_MINUTES + 1, "forecast_1.json")
        self.assertEqual(self._step(folder), "combine")
        self._run("combine", "--dir", str(folder))
        self.assertEqual(self._step(folder), "wait")
        self._age(folder, claude_bot.REVIEW_PATIENCE_MINUTES + 1, "combined.json")
        self.assertEqual(self._step(folder), "finish")

    def test_only_a_usable_review_ends_the_wait(self) -> None:
        folder = self._folder(self.BINARY, [self.YES] * 3)
        self._run("combine", "--dir", str(folder))
        for review, step in (
            ("{not json", "wait"),
            (json.dumps({"decision": "change", "probability_yes": 97}), "wait"),
            (json.dumps({"decision": "keep", "reasoning": self.WHY}), "finish"),
        ):
            (folder / "review.json").write_text(review, encoding="utf-8")
            self._age(folder, 1, "review.json")
            self._run("finish", "--dir", str(folder), "--dry-run")  # the critic's own check
            self.assertEqual(self._step(folder), step, review)

    def test_no_review_for_minibench_or_a_question_about_to_close(self) -> None:
        soon = datetime.now(timezone.utc) + timedelta(minutes=10)
        closing = {**self.BINARY, "question_id": 91, "close_time": soon.isoformat()}
        for question in (self.MINI, closing):
            folder = self._folder(question, [self.YES])
            self._age(folder, 1, "forecast_1.json")
            self.assertEqual(self._step(folder), "finish")

    def test_wait_command_says_what_to_run_and_when_to_stop(self) -> None:
        self.assertEqual(self._run("wait", "--root", str(self.root), "--seconds", "0")[0], 1)
        first = self._folder(self.MINI, [self.YES])
        second = self._folder(self.BINARY, [])
        self._age(first, 1, "forecast_1.json")
        code, text = self._run("wait", "--root", str(self.root), "--seconds", "0")
        self.assertEqual(code, 0)
        self.assertIn(f"finish --dir {first.as_posix()}", text)
        self.assertIn("WAITING 77: 0 of 3 forecasts in", text)
        with mock.patch.object(claude_bot, "cmd_submit", return_value=0):
            self._run("finish", "--dir", str(first))
        text = self._run("wait", "--root", str(self.root), "--seconds", "0")[1]
        self.assertNotIn("READY", text)
        self.assertIn("Do not end the run", text)
        (second / "submitted.txt").write_text("exit code 0", encoding="utf-8")
        self.assertIn("ALL DONE", self._run("wait", "--root", str(self.root))[1])


if __name__ == "__main__":
    unittest.main()
