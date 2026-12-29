"""Loading submissions, exact-key dedup, and analysing a dataset column by column.

Dedup here is EXACT-KEY ONLY, and that is a scope decision rather than an oversight. Fuzzy matching
across near-identical titles is already solved in this portfolio: Kinship does blocking,
similarity and clustering, and demonstrates that single linkage chains transitively across any
threshold below 1.0. Building a weaker version here would be duplication. What this does is the part
that is genuinely exact -- same team, same folded title -- and the docs point at the tool that does
the rest.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import date
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .columns import crossing_period_boundary, infer_order, rows_at_risk, worst_divergence
from .dates import read
from .fields import coverage, kind_counts, read_number
from .models import (
    AggregateCoverage,
    ColumnOrder,
    ColumnVerdict,
    DateReading,
    FieldKind,
    FieldVerdict,
    Submission,
)


class InputError(Exception):
    """The input cannot be used at all, or a setting names something it does not hold."""


def _rows(path: Path, problems: list[str]) -> Iterator[tuple[int, dict]]:
    """The JSON object on each line. A line that is not one goes to `problems`."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as error:
        raise InputError(f"{path}: {error.strerror}") from error
    except UnicodeDecodeError as error:
        raise InputError(f"{path}: not a UTF-8 text file") from error
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            problems.append(f"{path.name}:{number}: not JSON: {error.msg}")
            continue
        if isinstance(row, dict):
            yield number, row
        else:
            problems.append(f"{path.name}:{number}: not a JSON object")


def load_submissions(path: Path) -> tuple[list[Submission], list[str]]:
    """Read submissions, collecting problems rather than raising.

    A row missing its identity fields is unusable and is reported. A row with unreadable *values* is
    perfectly loadable -- classifying those values is the whole job, so a free-text saving figure is
    data rather than an error.
    """
    submissions: list[Submission] = []
    problems: list[str] = []
    seen: dict[str, int] = {}
    for number, row in _rows(path, problems):
        try:
            submissions.append(
                Submission(
                    submission_id=row["submission_id"],
                    team=row["team"],
                    title=row["title"],
                    raw_fields={
                        key: ("" if value is None else str(value))
                        for key, value in row.items()
                        if key not in {"submission_id", "team", "title"}
                    },
                )
            )
        except KeyError as error:
            problems.append(f"{path.name}:{number}: no {error}")
            continue
        except ValidationError as error:
            names = ", ".join(str(item["loc"][0]) for item in error.errors())
            problems.append(f"{path.name}:{number}: not text: {names}")
            continue
        name = submissions[-1].submission_id
        if name in seen:
            problems.append(f"{path.name}:{number}: {name!r} is also on line {seen[name]}")
        seen.setdefault(name, number)
    return submissions, problems


def require_field(submissions: Sequence[Submission], field: str) -> None:
    """A misspelt field name reads as a column of blanks, and a blank column has nothing wrong."""
    known = {"team", "title"} | {key for item in submissions for key in item.raw_fields}
    if submissions and field not in known:
        raise InputError(f"no submission has a field {field!r}. Known: {', '.join(sorted(known))}")


def load_truth(path: Path) -> tuple[dict[str, date], list[str]]:
    """Known true dates per submission id. Synthetic corpus only."""
    truth: dict[str, date] = {}
    problems: list[str] = []
    for number, row in _rows(path, problems):
        try:
            truth[row["submission_id"]] = date.fromisoformat(row["target_date"])
        except (KeyError, TypeError, ValueError) as error:
            problems.append(f"{path.name}:{number}: {error}")
    return truth, problems


class DuplicateGroup(BaseModel):
    """Submissions sharing an exact identity key."""

    model_config = ConfigDict(frozen=True)

    team: str
    title: str
    submission_ids: list[str]

    @property
    def extras(self) -> int:
        return len(self.submission_ids) - 1


def exact_duplicates(submissions: Sequence[Submission]) -> list[DuplicateGroup]:
    """Groups of submissions with the same team and the same folded title.

    Reported rather than silently collapsed. Which copy survives is a judgement -- the earliest
    submission, the one with the most fields filled in, the one a human prefers -- and making that
    choice inside a validation tool would hide a decision the owner should make.
    """
    grouped: dict[tuple[str, str], list[Submission]] = {}
    for item in submissions:
        grouped.setdefault(item.dedupe_key, []).append(item)
    return [
        DuplicateGroup(
            team=members[0].team,
            title=members[0].title,
            submission_ids=[member.submission_id for member in members],
        )
        for members in grouped.values()
        if len(members) > 1
    ]


class DatasetReport(BaseModel):
    """Everything one dataset establishes about itself."""

    model_config = ConfigDict(frozen=True)

    rows: int = Field(ge=0)
    date_field: str
    amount_field: str
    date_verdict: ColumnVerdict
    amount_coverage: AggregateCoverage
    amount_kinds: dict[FieldKind, int]
    duplicates: list[DuplicateGroup] = Field(default_factory=list)
    at_risk: int = Field(ge=0)
    quarter_crossing: int = Field(ge=0)
    """Ambiguous rows whose two readings land in different quarters.

    The subset where the ambiguity changes a reported number. An ambiguous date whose readings sit
    inside one quarter is harmless for a quarterly rollup, which is what these reports mostly are.
    """

    worst_divergence_days: int | None = None
    problems: list[str] = Field(default_factory=list)

    @property
    def duplicate_rows(self) -> int:
        return sum(group.extras for group in self.duplicates)

    @property
    def is_aggregatable(self) -> bool:
        """True when a total over this dataset would mean what it appears to mean.

        Requires every date and every amount to have been usable, every row readable, and no
        submission sent twice: the total holds the amounts of both copies. Anything less and a
        figure computed here needs a caveat travelling with it.
        """
        return not self.caveats

    @property
    def caveats(self) -> list[str]:
        """What stands between the total and what it appears to mean, one line each."""
        dates, amounts = self.date_verdict, self.amount_coverage
        found = []
        if self.rows == 0:
            found.append("there are no submissions")
        if dates.ambiguous and not dates.order.is_established:
            found.append(f"{dates.ambiguous} date(s) read two ways and the column settles neither")
        if dates.order is ColumnOrder.CONFLICTING:
            found.append("the dates were written in both orders")
        if dates.unparseable:
            found.append(f"{dates.unparseable} date(s) are missing or unreadable")
        if amounts.excluded:
            found.append(f"{amounts.excluded} amount(s) are not in the total")
        if len(amounts.currencies) > 1:
            found.append(f"the amounts are in {', '.join(amounts.currencies)}, so there is no total")
        if self.duplicates:
            found.append(f"{self.duplicate_rows} repeated submission(s) are counted again")
        if self.problems:
            found.append(f"{len(self.problems)} row(s) have a problem")
        return found


def analyse(
    submissions: Sequence[Submission],
    *,
    date_field: str,
    amount_field: str,
    problems: Sequence[str] = (),
) -> DatasetReport:
    """Read every relevant column and report what the dataset can and cannot support."""
    readings = [
        read(item.raw_fields.get(date_field, ""), row=index)
        for index, item in enumerate(submissions, start=1)
    ]
    verdict = infer_order(date_field, readings)

    amounts = [read_number(amount_field, item.raw_fields.get(amount_field, ""))
               for item in submissions]

    return DatasetReport(
        rows=len(submissions),
        date_field=date_field,
        amount_field=amount_field,
        date_verdict=verdict,
        amount_coverage=coverage(amount_field, amounts),
        amount_kinds=kind_counts(amounts),
        duplicates=exact_duplicates(submissions),
        at_risk=len(rows_at_risk(readings)),
        quarter_crossing=len(crossing_period_boundary(readings)),
        worst_divergence_days=worst_divergence(readings),
        problems=list(problems),
    )


def date_readings(
    submissions: Sequence[Submission], date_field: str
) -> list[DateReading]:
    return [
        read(item.raw_fields.get(date_field, ""), row=index)
        for index, item in enumerate(submissions, start=1)
    ]


def amount_verdicts(
    submissions: Sequence[Submission], amount_field: str
) -> list[FieldVerdict]:
    return [read_number(amount_field, item.raw_fields.get(amount_field, ""))
            for item in submissions]


def slice_by(
    submissions: Sequence[Submission], field: str
) -> dict[str, list[Submission]]:
    """Group submissions by a field, for per-slice knowability.

    `team` and similar live in `raw_fields` or on the model itself, so both are checked. A submission
    missing the field lands under an explicit empty-string key rather than being dropped, because
    dropping rows during a data-quality check is how a data-quality check lies.
    """
    grouped: dict[str, list[Submission]] = {}
    for item in submissions:
        key = getattr(item, field, None) or item.raw_fields.get(field, "")
        grouped.setdefault(str(key), []).append(item)
    return grouped
