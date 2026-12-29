"""Faults found by reading and using Doubletake while 111 tests passed."""

from __future__ import annotations

import json
from datetime import date

import pytest
from click.testing import CliRunner

from initiative_hub.cli import cli
from initiative_hub.columns import infer_order, resolve
from initiative_hub.dates import read, read_all
from initiative_hub.fields import coverage, read_number
from initiative_hub.intake import analyse, load_submissions
from initiative_hub.measure import score_inference
from initiative_hub.models import Ambiguity, ColumnOrder, FieldKind


def column(*values: str):
    readings = read_all(values)
    return readings, infer_order("d", readings)


class TestAmountsReadTwoWays:
    """The tool made, in the amount column, the silent choice it exists to expose."""

    @pytest.mark.parametrize("raw", ["12.000", "€12.000", "1.234.567", "12,5", "1.234,56", "1,23"])
    def test_a_number_that_depends_on_the_writers_country_is_refused(self, raw):
        verdict = read_number("saving", raw)
        assert (verdict.value, verdict.aggregatable) == (None, False)
        assert verdict.kind is not FieldKind.FREE_TEXT

    @pytest.mark.parametrize(
        ("raw", "value"),
        [("12,000", 12000), ("1,234,567.89", 1234567.89), ("1,23,456", 123456), ("12.5", 12.5),
         ("12000 EUR", 12000), ("$1.5m", 1_500_000), ("12.50", 12.5)],
    )
    def test_plain_ways_of_writing_a_number_still_work(self, raw, value):
        assert read_number("saving", raw).value == value

    def test_two_currencies_are_not_added(self):
        total = coverage("saving", [read_number("saving", v) for v in ("$100", "€100", "5")])
        assert total.total is None
        assert total.currencies == ["$", "€"]
        assert not total.is_complete

    def test_one_currency_is(self):
        total = coverage("saving", [read_number("saving", v) for v in ("$100", "5", "10 USD")])
        assert (total.total, total.is_complete) == (115, True)


class TestDates:
    @pytest.mark.parametrize("raw", ["03/04/202", "03/04/0026", "2206-01-01", "3-Mar-202"])
    def test_an_impossible_year_is_seen(self, raw):
        assert read(raw).ambiguity is Ambiguity.UNPARSEABLE

    @pytest.mark.parametrize(
        "raw",
        ["2026/04/03", "2026.04.03", "2026-04-03T10:00:00Z", "2026-04-03 10:00", "3rd April 2026",
         "Apr. 3, 2026"],
    )
    def test_dates_with_one_meaning_are_read(self, raw):
        assert read(raw).only_date == date(2026, 4, 3)

    def test_a_date_with_one_meaning_is_not_refused_with_its_neighbours(self):
        readings, verdict = column("03/04/2026", "2026-04-03", "05/05/2026")
        assert verdict.order is ColumnOrder.UNKNOWABLE
        assert [when for _, when in resolve(readings, verdict)] == [
            None, date(2026, 4, 3), date(2026, 5, 5),
        ]

    def test_a_conflicting_column_still_holds_certain_dates(self):
        readings, verdict = column("13/04/2026", "04/22/2026", "03/04/2026")
        truth = [date(2026, 4, 13), date(2026, 4, 22), date(2026, 4, 3)]
        score = score_inference(readings, truth, verdict)
        assert (score.correct, score.refused) == (2, 1)

    def test_the_evidence_of_a_conflict_shows_both_sides(self):
        _, verdict = column(*[f"{day}/01/2026" for day in range(13, 25)], "01/25/2026")
        assert "01/25/2026" in verdict.evidence

    def test_an_answer_that_cannot_be_checked_is_not_wrong(self):
        readings, verdict = column("13/04/2026", "14/04/2026")
        score = score_inference(readings, [date(2026, 4, 13), None], verdict)
        assert score.accuracy_on_resolved == 1.0


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Run a command on the given submissions."""
    monkeypatch.chdir(tmp_path)

    def _run(command: str, lines: list, **env):
        text = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines)
        (tmp_path / "s.jsonl").write_text(text, encoding="utf-8")
        env = {"IH_SUBMISSIONS": "s.jsonl", "IH_TRUTH": "none.jsonl"} | env
        return CliRunner().invoke(cli, command.split(), env=env)

    return _run


def row(number: int, **extra) -> dict:
    return {"submission_id": f"S-{number}", "team": "a", "title": f"T{number}",
            "target_date": "13/04/2026", "annual_saving": "10"} | extra


class TestInput:
    def test_a_good_file_passes(self, run):
        assert run("report", [row(1), row(2)]).exit_code == 0

    def test_a_broken_line_is_reported_and_the_rest_is_read(self, run):
        result = run("check", [row(1), "{broken", "[1]", row(2, team=5)])
        assert result.exit_code == 1
        assert "s.jsonl:2: not JSON" in result.output
        assert "s.jsonl:3: not a JSON object" in result.output
        assert "s.jsonl:4: not text: team" in result.output
        assert "1 submission(s)" in result.output

    @pytest.mark.parametrize(
        "env",
        [{"IH_SUBMISSIONS": "gone.jsonl"}, {"IH_DATE_FIELD": "target"}, {"IH_CONFIDENCE": "2"},
         {"IH_AMOUNT_FIELD": "saving"}],
    )
    def test_a_wrong_setting_is_said_plainly(self, run, env):
        result = run("check", [row(1)], **env)
        assert result.exit_code == 2
        assert "Error:" in result.output

    @pytest.mark.parametrize("lines", [[], [row(1, target_date="")]])
    def test_nothing_to_check_does_not_pass(self, run, lines):
        assert run("check", lines).exit_code in (1, 2)

    def test_the_same_id_twice_is_a_problem(self, tmp_path):
        path = tmp_path / "s.jsonl"
        path.write_text(json.dumps(row(1)) + "\n" + json.dumps(row(1, title="x")), encoding="utf-8")
        assert load_submissions(path)[1] == ["s.jsonl:2: 'S-1' is also on line 1"]

    def test_real_submissions_have_no_file_of_true_dates(self, run):
        assert run("report --sliced", [row(1), row(2)]).exit_code == 0

    def test_an_audit_that_scored_nothing_does_not_pass(self, run, tmp_path):
        (tmp_path / "none.jsonl").write_text("", encoding="utf-8")
        assert run("audit", [row(1)]).exit_code == 1


class TestReport:
    @pytest.mark.parametrize(
        "extra", [{"target_date": "tomorrow"}, {"title": "t1", "annual_saving": "10"}]
    )
    def test_a_total_that_needs_a_caveat_is_not_called_ready(self, run, extra):
        """An unreadable date, and a submission sent twice and so counted twice."""
        assert run("report", [row(1), row(2, **extra)]).exit_code == 1

    def test_slices_nobody_examined_are_not_written_as_zeros(self, run, tmp_path):
        run("report -o out", [row(1)])
        payload = json.loads((tmp_path / "out" / "report.json").read_text(encoding="utf-8"))
        assert payload["totals"] is None
        assert payload["slices"] is None

    def test_every_date_is_listed(self, run):
        lines = [row(i, target_date=f"13/04/{2000 + i}") for i in range(1, 60)]
        assert "13/04/2059" in run("dates", lines).output

    def test_the_corpus_total_mixed_pounds_with_dollars(self, corpus):
        report = analyse(corpus, date_field="target_date", amount_field="annual_saving")
        assert report.amount_coverage.total is None
        assert any("£" in caveat for caveat in report.caveats)
