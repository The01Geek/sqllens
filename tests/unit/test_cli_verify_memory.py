# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""CLI tests for ``sqllens verify-memory``.

The agent path is patched at the runner seam so these tests run without an
LLM key or a database.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from sqllens.cli import app

runner = CliRunner()


def _config(tmp_path: Path) -> Path:
    cfg = tmp_path / "sqllens.toml"
    cfg.write_text(
        f"""
[database]
url = "mysql+pymysql://u@db.invalid/shop"
name = "primary"

[llm]
api_key = "sk-ant-test"

[memory]
persist_dir = "{tmp_path / 'chroma'}"

[auth]
mode = "none"
"""
    )
    return cfg


def _golden(tmp_path: Path, pairs: list[tuple[str, str]]) -> Path:
    import json

    golden = tmp_path / "golden.json"
    golden.write_text(
        json.dumps(
            {"sql_pairs": {"pairs": [{"question": q, "sql": s} for q, s in pairs]}}
        )
    )
    return golden


def _patch_driver(monkeypatch, responses: list) -> None:
    """Patch the runner's default driver path with a scripted responder.

    Patch ``sqllens.eval.run_verification``; the CLI imports it lazily
    and has no module-level ``run_verification`` binding.
    """
    iterator = iter(responses)

    async def _drv(cfg, question):
        try:
            nxt = next(iterator)
        except StopIteration:
            pytest.fail(f"test driver out of scripted responses on question {question!r}")
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def _runner_call(cfg, cases, *, driver=None):
        from sqllens.eval.runner import run_verification as real

        return await real(cfg, cases, driver=_drv)

    import sqllens.eval

    monkeypatch.setattr(sqllens.eval, "run_verification", _runner_call)


def test_all_pass_exits_zero(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT 1")])
    _patch_driver(monkeypatch, [("ok", [], {"sql": "select 1"}, None, None)])

    r = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])

    assert r.exit_code == 0, r.output
    assert "PASS 1" in r.output


def test_any_changed_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT id FROM users")])
    _patch_driver(
        monkeypatch,
        [("ok", [], {"sql": "SELECT id FROM accounts"}, None, None)],
    )

    r = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])

    assert r.exit_code == 1, r.output
    assert "CHANGED 1" in r.output
    assert "Verification failed" in r.stderr
    assert "Expected SQL" in r.output
    assert "Actual SQL" in r.output


def test_error_case_exits_nonzero_and_shows_message(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT 1")])
    _patch_driver(monkeypatch, [RuntimeError("LLM down")])

    r = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])

    assert r.exit_code == 1, r.output
    assert "ERROR 1" in r.output
    assert "LLM down" in r.output
    assert "Expected SQL:" in r.output
    assert "Actual SQL: (not available)" in r.output


def test_empty_golden_file_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    """The AGENTS.md "structured signal, never silent success" guard."""
    cfg = _config(tmp_path)
    empty = tmp_path / "empty.json"
    empty.write_text("{}")

    r = runner.invoke(app, ["verify-memory", str(empty), "-c", str(cfg)])

    assert r.exit_code == 1, r.output
    assert "empty" in r.output.lower() or "nothing to verify" in r.output.lower()


def test_empty_pairs_list_exits_nonzero(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [])

    r = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])

    assert r.exit_code == 1, r.output


def test_fail_under_allows_partial_pass_rate(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _config(tmp_path)
    golden = _golden(
        tmp_path,
        [("q1", "SELECT 1"), ("q2", "SELECT 2"), ("q3", "SELECT 3")],
    )
    _patch_driver(
        monkeypatch,
        [
            ("ok", [], {"sql": "SELECT 1"}, None, None),
            ("ok", [], {"sql": "SELECT 2"}, None, None),
            ("ok", [], {"sql": "SELECT 4"}, None, None),
        ],
    )

    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", "60"],
    )
    assert r.exit_code == 0, r.output


def test_fail_under_zero_rejects_all_error_run(
    tmp_path: Path, monkeypatch
) -> None:
    """The AGENTS.md vacuous-success guard: --fail-under 0 must not exit 0
    on an all-non-PASS run, even though 0% >= 0% reads as a "pass".
    """
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT 1"), ("q2", "SELECT 2")])
    _patch_driver(
        monkeypatch,
        [
            RuntimeError("boom 1"),
            RuntimeError("boom 2"),
        ],
    )
    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", "0"],
    )
    assert r.exit_code == 1, r.output
    assert "no case PASSed" in r.output or "all-non-PASS" in r.output.lower()


def test_fail_under_zero_passes_when_any_case_passes(
    tmp_path: Path, monkeypatch
) -> None:
    """The dual: --fail-under 0 with at least one PASS exits 0."""
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT 1"), ("q2", "SELECT 2")])
    _patch_driver(
        monkeypatch,
        [
            ("ok", [], {"sql": "SELECT 1"}, None, None),  # PASS
            RuntimeError("boom"),  # ERROR
        ],
    )
    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", "0"],
    )
    assert r.exit_code == 0, r.output


def test_fail_under_rejects_below_threshold(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(
        tmp_path,
        [("q1", "SELECT 1"), ("q2", "SELECT 2"), ("q3", "SELECT 3")],
    )
    _patch_driver(
        monkeypatch,
        [
            ("ok", [], {"sql": "SELECT 1"}, None, None),
            ("ok", [], {"sql": "SELECT_X"}, None, None),  # CHANGED
            ("ok", [], {"sql": "SELECT_Y"}, None, None),  # CHANGED
        ],
    )

    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", "60"],
    )
    assert r.exit_code == 1, r.output
    assert "below threshold" in r.output


def test_csv_golden_file(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = tmp_path / "golden.csv"
    golden.write_text("question,sql\nq1,SELECT 1\n")
    _patch_driver(monkeypatch, [("ok", [], {"sql": "select 1"}, None, None)])

    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "--format", "csv", "-c", str(cfg)],
    )
    assert r.exit_code == 0, r.output


def test_invalid_format_rejected(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q", "SELECT 1")])
    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "--format", "xml", "-c", str(cfg)],
    )
    assert r.exit_code == 1
    assert "json" in r.output and "csv" in r.output


def test_missing_api_key_rejected(tmp_path: Path) -> None:
    cfg_path = tmp_path / "sqllens.toml"
    cfg_path.write_text(
        f"""
[database]
url = "mysql+pymysql://u@db.invalid/shop"
name = "primary"

[memory]
persist_dir = "{tmp_path / 'chroma'}"

[auth]
mode = "none"
"""
    )
    golden = _golden(tmp_path, [("q", "SELECT 1")])
    r = runner.invoke(
        app, ["verify-memory", str(golden), "-c", str(cfg_path)]
    )
    assert r.exit_code == 2


def test_missing_golden_file(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    r = runner.invoke(
        app, ["verify-memory", str(tmp_path / "nope.json"), "-c", str(cfg)]
    )
    assert r.exit_code == 1


@pytest.mark.parametrize("fail_under", ["-1", "101", "abc"])
def test_fail_under_invalid_value(
    tmp_path: Path, fail_under: str
) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q", "SELECT 1")])
    r = runner.invoke(
        app,
        ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", fail_under],
    )
    # Typer rejects out-of-range / non-numeric values with exit code 2.
    assert r.exit_code == 2



def test_fail_under_accepts_exact_boundary(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q1", "SELECT 1"), ("q2", "SELECT 2")])
    _patch_driver(monkeypatch, [
        ("ok", [], {"sql": "SELECT 1"}, None, None),
        ("ok", [], {"sql": "SELECT 3"}, None, None),
    ])
    result = runner.invoke(
        app, ["verify-memory", str(golden), "-c", str(cfg), "--fail-under", "50"],
    )
    assert result.exit_code == 0, result.output
    assert "pass-rate 50.0%" in result.output


def test_setup_failure_has_structured_diagnostic(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q", "SELECT 1")])

    def fail_build(*args, **kwargs):
        raise RuntimeError("agent setup unavailable")

    monkeypatch.setattr("sqllens.agent.factory.build_agent", fail_build)
    result = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])
    assert result.exit_code == 1, result.output
    assert "Verification run failed (RuntimeError)" in result.stderr
    assert "agent setup unavailable" in result.stderr


def test_expected_parse_failure_shows_golden_file_diagnostic(tmp_path: Path, monkeypatch) -> None:
    cfg = _config(tmp_path)
    golden = _golden(tmp_path, [("q", 'SELECT "unterminated')])
    _patch_driver(monkeypatch, [("ok", [], {"sql": "SELECT 1"}, None, None)])
    result = runner.invoke(app, ["verify-memory", str(golden), "-c", str(cfg)])
    assert result.exit_code == 1, result.output
    assert "ERROR 1" in result.output
    assert "expected SQL in the golden file could not be parsed" in " ".join(result.output.split())
    assert "SELECT 1" in result.output


def test_csv_field_limit_failure_has_structured_diagnostic(tmp_path: Path) -> None:
    import csv

    cfg = _config(tmp_path)
    golden = tmp_path / "golden.csv"
    golden.write_text("question,sql\nq," + "x" * (csv.field_size_limit() + 1) + "\n")
    result = runner.invoke(
        app, ["verify-memory", str(golden), "--format", "csv", "-c", str(cfg)],
    )
    assert result.exit_code == 1, result.output
    assert "Invalid golden file" in result.stderr
    assert "field larger" in result.stderr


def test_csv_comment_and_question_are_not_rewritten(tmp_path: Path, monkeypatch) -> None:
    import csv

    cfg = _config(tmp_path)
    golden = tmp_path / "golden.csv"
    sql = "-- comment\nSELECT 1"
    with golden.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["question", "sql"])
        writer.writerow(["- question", sql])
    _patch_driver(monkeypatch, [("ok", [], {"sql": sql}, None, None)])
    result = runner.invoke(
        app, ["verify-memory", str(golden), "--format", "csv", "-c", str(cfg)],
    )
    assert result.exit_code == 0, result.output
    assert "PASS 1" in result.output
    assert "- question" in result.output


@pytest.mark.parametrize("passed, total, threshold", [(29, 50, 58.0), (29, 100, 29.0),
                                                      (291, 1000, 29.1)])
def test_decimal_threshold_is_inclusive(passed: int, total: int, threshold: float) -> None:
    import typer

    from sqllens.cli import _exit_for_report
    from sqllens.eval import CaseResult, RunReport, Status

    good = CaseResult("q", "SELECT 1", "SELECT 1", Status.PASS)
    changed = CaseResult("q", "SELECT 1", "SELECT 2", Status.CHANGED)
    report = RunReport((good,) * passed + (changed,) * (total - passed))
    _exit_for_report(report, threshold)
    with pytest.raises(typer.Exit) as caught:
        _exit_for_report(report, threshold + 0.01)
    assert caught.value.exit_code == 1


@pytest.mark.parametrize("command", ["verify-memory", "import-memory"])
def test_invalid_utf8_file_has_structured_diagnostic(tmp_path: Path, command: str) -> None:
    cfg = _config(tmp_path)
    path = tmp_path / "invalid.json"
    path.write_bytes(b"\xff")
    result = runner.invoke(app, [command, str(path), "-c", str(cfg)])
    assert result.exit_code == 1
    assert "cannot read" in result.stderr
    assert not isinstance(result.exception, UnicodeError)


@pytest.mark.parametrize("record_separator", ["\r", "\n", "\r\n"])
def test_csv_preserves_embedded_crlf_through_cli(
    tmp_path: Path, monkeypatch, record_separator: str
) -> None:
    import csv

    from sqllens.eval import CaseResult, RunReport, Status

    cfg = _config(tmp_path)
    path = tmp_path / "golden.csv"
    question, sql = "first\r\nsecond", "SELECT 'a\r\nb'"
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator=record_separator)
        writer.writerow(["question", "sql"])
        writer.writerow([question, sql])
    seen = []

    async def capture(cfg, cases):
        seen.extend(cases)
        return RunReport((CaseResult(question, sql, sql, Status.PASS),))

    monkeypatch.setattr("sqllens.eval.run_verification", capture)
    result = runner.invoke(app, ["verify-memory", str(path), "--format", "csv", "-c", str(cfg)])
    assert result.exit_code == 0, result.output
    assert [(case.question, case.expected_sql) for case in seen] == [(question, sql)]


@pytest.mark.parametrize(
    "command, prefix",
    [("verify-memory", "Invalid golden file:"), ("import-memory", "Invalid bundle:")],
)
def test_over_long_integer_bundle_has_structured_diagnostic(
    tmp_path: Path, command: str, prefix: str
) -> None:
    import sys

    limit = sys.get_int_max_str_digits()
    if limit == 0:
        pytest.skip("the interpreter's integer digit limit is turned off")
    cfg = _config(tmp_path)
    path = tmp_path / "bundle.json"
    path.write_text('{"version": 1, "x": ' + "1" * (limit + 1) + "}", encoding="utf-8")
    result = runner.invoke(app, [command, str(path), "-c", str(cfg)])
    assert result.exit_code == 1, result.output
    stderr = " ".join(result.stderr.split())
    assert f"{prefix} bundle JSON holds a number with too many digits to parse" in stderr
    assert "Exceeds the limit" not in stderr
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, ValueError)
