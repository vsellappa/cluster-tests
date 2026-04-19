"""Query runner tests — mock SSM, drive the probe, assert result parsing."""
from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Nagios classification
# ---------------------------------------------------------------------------
def test_classify_all_pass_is_ok(runner):
    results = [
        {"query_id": i, "status": "PASS", "runtime_ms": 100, "rows_returned": 3}
        for i in (1, 3, 7)
    ]
    code, line = runner.classify_nagios(results, query_timeout_s=300)
    assert code == runner.NAGIOS_OK
    assert line.startswith("OK - TPC-DS")
    assert "3/3 queries passed" in line


def test_classify_any_fail_is_critical(runner):
    results = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100},
        {"query_id": 3, "status": "FAIL", "runtime_ms": 250, "error": "boom"},
    ]
    code, line = runner.classify_nagios(results, query_timeout_s=300)
    assert code == runner.NAGIOS_CRIT
    assert line.startswith("CRITICAL - TPC-DS")


def test_classify_timeout_is_critical(runner):
    results = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100},
        {"query_id": 3, "status": "TIMEOUT", "runtime_ms": 300000},
    ]
    code, _ = runner.classify_nagios(results, query_timeout_s=300)
    assert code == runner.NAGIOS_CRIT


def test_classify_slow_pass_is_warning(runner):
    """A PASS at ≥75% of the per-query timeout bumps the result to WARNING."""
    results = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100},
        # 240_000 ms is 80% of the 300s timeout budget.
        {"query_id": 3, "status": "PASS", "runtime_ms": 240_000},
    ]
    code, line = runner.classify_nagios(results, query_timeout_s=300)
    assert code == runner.NAGIOS_WARN
    assert "WARNING" in line


def test_classify_empty_is_unknown(runner):
    code, line = runner.classify_nagios([], query_timeout_s=300)
    assert code == runner.NAGIOS_UNKNOWN
    assert "UNKNOWN" in line


# ---------------------------------------------------------------------------
# CSV + HTML rendering
# ---------------------------------------------------------------------------
def test_results_to_csv_has_header_and_rows(runner):
    rows = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 120, "rows_returned": 3},
        {"query_id": 3, "status": "FAIL", "runtime_ms": 250, "rows_returned": None,
         "error": "boom"},
    ]
    csv_text = runner.results_to_csv(rows)
    lines = csv_text.strip().splitlines()
    assert lines[0] == "query_id,status,runtime_ms,rows_returned"
    assert lines[1].startswith("1,PASS,120,")
    assert lines[2].startswith("3,FAIL,250,")


def test_render_html_contains_expected_markers(runner):
    rows = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100, "rows_returned": 1},
        {"query_id": 3, "status": "FAIL", "runtime_ms": 200, "rows_returned": None,
         "error": "exploded"},
    ]
    meta = {
        "ts": "20260419-103000",
        "env": "testenv",
        "aws_region": "ap-southeast-1",
        "aws_account": "037356316600",
        "scale_factor": 1,
        "db": "default",
        "cluster_host": "hms-host",
        "cluster_port": 10000,
        "queries": [1, 3],
        "query_timeout_s": 300,
    }
    html = runner.render_html(rows, meta, "CRITICAL - TPC-DS", slow_ms=225000)
    # Tags & query ids
    assert "<table" in html and "</table>" in html
    assert "q1" in html and "q3" in html
    # Badge CSS classes for PASS and FAIL
    assert "badge pass" in html or 'class="badge pass"' in html
    assert "badge fail" in html or 'class="badge fail"' in html
    # Metadata
    assert "SF=1" in html
    assert "hms-host" in html


# ---------------------------------------------------------------------------
# Probe execution (SSM mocked end-to-end)
# ---------------------------------------------------------------------------
def _make_driver(runner, valid_handoff, monkeypatch):
    """Instantiate a TpcdsDriver with all boto3 clients stubbed."""
    # Required env.
    monkeypatch.setenv("TPCDS_CLUSTER_HOST", "hs2.example")
    monkeypatch.setenv("TPCDS_CLUSTER_PORT", "10000")
    monkeypatch.setenv("TPCDS_SCALE_FACTOR", "1")
    monkeypatch.setenv("TPCDS_QUERIES", "1,3")
    monkeypatch.setenv("TPCDS_QUERY_TIMEOUT", "300")
    monkeypatch.setenv("TPCDS_DB", "default")

    fake_session = MagicMock()
    clients = {
        "ec2": MagicMock(),
        "iam": MagicMock(),
        "ssm": MagicMock(),
        "sts": MagicMock(),
    }
    fake_session.client.side_effect = lambda name: clients[name]
    clients["sts"].get_caller_identity.return_value = {
        "Account": "037356316600",
        "Arn": "arn:aws:iam::037356316600:user/tester",
    }
    with patch.object(runner.boto3, "Session", return_value=fake_session):
        driver = runner.TpcdsDriver(valid_handoff)
    driver._clients = clients
    return driver, clients


def _framed(payload: dict) -> str:
    start = "---TPCDS-JSON-START---"
    end = "---TPCDS-JSON-END---"
    return f"some log output\n{start}\n{json.dumps(payload)}\n{end}\ntrailer\n"


def test_driver_init_reads_env_and_handoff(runner, valid_handoff, monkeypatch):
    d, _ = _make_driver(runner, valid_handoff, monkeypatch)
    assert d.instance_id == "i-0abc123def456"
    assert d.iam_role.startswith("smoke-runner-partnerdemo-")
    assert d.sg_id == "sg-000"
    assert d.cluster_host == "hs2.example"
    assert d.cluster_port == 10000
    assert d.queries == [1, 3]
    assert d.scale_factor == 1


def test_run_probe_parses_framed_result(
    runner, valid_handoff, monkeypatch
):
    """Happy path: SSM returns Success with framed JSON → parsed list."""
    d, clients = _make_driver(runner, valid_handoff, monkeypatch)
    clients["ssm"].send_command.return_value = {
        "Command": {"CommandId": "cmd-abc"}
    }
    expected = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100,
         "rows_returned": 5, "error": None},
        {"query_id": 3, "status": "FAIL", "runtime_ms": 50,
         "rows_returned": None, "error": "boom"},
    ]
    clients["ssm"].get_command_invocation.return_value = {
        "Status": "Success",
        "StandardOutputContent": _framed({"results": expected}),
        "StandardErrorContent": "",
    }
    monkeypatch.setattr(runner.time, "sleep", lambda *_a, **_k: None)
    results = d.run_probe()
    assert results == expected
    clients["ssm"].send_command.assert_called_once()
    kwargs = clients["ssm"].send_command.call_args.kwargs
    assert kwargs["InstanceIds"] == [d.instance_id]
    assert kwargs["DocumentName"] == "AWS-RunShellScript"


def test_run_probe_missing_markers_raises(
    runner, valid_handoff, monkeypatch
):
    """Probe that fails to emit a framed JSON block aborts with CRITICAL."""
    d, clients = _make_driver(runner, valid_handoff, monkeypatch)
    clients["ssm"].send_command.return_value = {
        "Command": {"CommandId": "cmd-xyz"}
    }
    clients["ssm"].get_command_invocation.return_value = {
        "Status": "Failed",
        "StandardOutputContent": "no frame here",
        "StandardErrorContent": "install failed",
    }
    monkeypatch.setattr(runner.time, "sleep", lambda *_a, **_k: None)
    with pytest.raises(SystemExit) as exc:
        d.run_probe()
    assert "did not emit result JSON" in str(exc.value)


def test_write_reports_writes_all_four_files(
    runner, valid_handoff, monkeypatch, tmp_path
):
    """Report writer emits json/csv/html/nagios files with expected content."""
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    d, _ = _make_driver(runner, valid_handoff, monkeypatch)
    results = [
        {"query_id": 1, "status": "PASS", "runtime_ms": 100,
         "rows_returned": 10, "error": None},
    ]
    code, line = d.write_reports(results)
    assert code == runner.NAGIOS_OK
    assert (tmp_path / "tpcds_results.json").exists()
    assert (tmp_path / "tpcds_results.csv").exists()
    assert (tmp_path / "tpcds_report.html").exists()
    assert (tmp_path / "tpcds_nagios.txt").exists()
    nagios_written = (tmp_path / "tpcds_nagios.txt").read_text().strip()
    assert nagios_written == line
    parsed = json.loads((tmp_path / "tpcds_results.json").read_text())
    assert parsed["results"] == results
    assert parsed["run"]["scale_factor"] == 1


def test_smoke_gate_blocks_probe(
    runner, valid_handoff, monkeypatch, tmp_path
):
    """A non-zero --smoke-exit-code short-circuits the run and tears down."""
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    # Boto3 session is mocked the same way.
    fake_session = MagicMock()
    clients = {
        "ec2": MagicMock(), "iam": MagicMock(),
        "ssm": MagicMock(), "sts": MagicMock(),
    }
    fake_session.client.side_effect = lambda name: clients[name]
    clients["sts"].get_caller_identity.return_value = {
        "Account": "037356316600", "Arn": "arn::tester"
    }

    handoff_file = tmp_path / "handoff.json"
    handoff_file.write_text(json.dumps(valid_handoff))

    monkeypatch.setenv("TPCDS_CLUSTER_HOST", "hs2.example")
    monkeypatch.setattr(runner.time, "sleep", lambda *_a, **_k: None)
    waiter = MagicMock()
    clients["ec2"].get_waiter.return_value = waiter

    with patch.object(runner.boto3, "Session", return_value=fake_session):
        rc = runner.main(
            ["--handoff", str(handoff_file), "--smoke-exit-code", "2"]
        )
    assert rc == runner.NAGIOS_CRIT
    # The probe must NOT have been sent when the gate is closed.
    clients["ssm"].send_command.assert_not_called()
    # Teardown must still have run (terminate_instances invoked).
    clients["ec2"].terminate_instances.assert_called_once()
