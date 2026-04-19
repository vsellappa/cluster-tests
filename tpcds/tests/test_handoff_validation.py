"""Unit tests for handoff JSON parsing and validation."""
from __future__ import annotations

import copy
import json
import sys
from io import StringIO
from pathlib import Path

import pytest


def test_read_handoff_accepts_file(runner, tmp_path, valid_handoff):
    """File-based handoff round-trips unchanged."""
    p = tmp_path / "handoff.json"
    p.write_text(json.dumps(valid_handoff))
    assert runner.read_handoff(str(p)) == valid_handoff


def test_read_handoff_accepts_stdin(runner, monkeypatch, valid_handoff):
    """Stdin handoff (``--handoff -``) parses identically."""
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(valid_handoff)))
    assert runner.read_handoff("-") == valid_handoff


def test_read_handoff_rejects_empty(runner, tmp_path):
    """Empty handoff must fail fast with UNKNOWN."""
    p = tmp_path / "handoff.json"
    p.write_text("")
    with pytest.raises(SystemExit) as exc:
        runner.read_handoff(str(p))
    assert "empty" in str(exc.value).lower()


def test_read_handoff_rejects_bad_json(runner, tmp_path):
    """Malformed JSON must be rejected with UNKNOWN."""
    p = tmp_path / "handoff.json"
    p.write_text("{ this is not json")
    with pytest.raises(SystemExit) as exc:
        runner.read_handoff(str(p))
    assert "not valid json" in str(exc.value).lower()


def test_read_handoff_rejects_wrong_kind(runner, tmp_path, valid_handoff):
    """``kind`` must be ``ephemeral-ec2-runner``."""
    doc = copy.deepcopy(valid_handoff)
    doc["kind"] = "some-other-kind"
    p = tmp_path / "handoff.json"
    p.write_text(json.dumps(doc))
    with pytest.raises(SystemExit) as exc:
        runner.read_handoff(str(p))
    assert "unexpected handoff kind" in str(exc.value).lower()


def test_read_handoff_rejects_wrong_version(
    runner, tmp_path, valid_handoff
):
    """``handoff_version`` must match the compiled-in constant."""
    doc = copy.deepcopy(valid_handoff)
    doc["handoff_version"] = 99
    p = tmp_path / "handoff.json"
    p.write_text(json.dumps(doc))
    with pytest.raises(SystemExit) as exc:
        runner.read_handoff(str(p))
    assert "handoff_version" in str(exc.value).lower()


@pytest.mark.parametrize(
    "drop_path",
    [
        ("aws", "region"),
        ("instance", "id"),
        ("iam", "role"),
        ("iam", "instance_profile"),
        ("security_groups", "ephemeral"),
    ],
)
def test_read_handoff_rejects_missing_required_field(
    runner, tmp_path, valid_handoff, drop_path
):
    """Every field the driver needs for SSM/teardown must be validated."""
    doc = copy.deepcopy(valid_handoff)
    parent = doc
    for key in drop_path[:-1]:
        parent = parent[key]
    del parent[drop_path[-1]]
    p = tmp_path / "handoff.json"
    p.write_text(json.dumps(doc))
    with pytest.raises(SystemExit) as exc:
        runner.read_handoff(str(p))
    assert ".".join(drop_path) in str(exc.value)


def test_parse_queries_default_list(runner):
    """Default comma list parses into the documented 10-query subset."""
    qs = runner.parse_queries("1,3,7,19,26,34,42,52,55,68")
    assert qs == [1, 3, 7, 19, 26, 34, 42, 52, 55, 68]


def test_parse_queries_all_expands_1_to_99(runner):
    """The literal ``all`` expands to every TPC-DS query id."""
    qs = runner.parse_queries("all")
    assert qs == list(range(1, 100))


def test_parse_queries_preserves_order_drops_dupes(runner):
    """First-seen wins; duplicates are dropped but order is stable."""
    assert runner.parse_queries("3,1,3,7,1") == [3, 1, 7]


def test_parse_queries_rejects_out_of_range(runner):
    """Query ids outside 1..99 are invalid."""
    with pytest.raises(ValueError):
        runner.parse_queries("0,1")
    with pytest.raises(ValueError):
        runner.parse_queries("100")


def test_parse_queries_rejects_non_int(runner):
    """Non-integer tokens are invalid."""
    with pytest.raises(ValueError):
        runner.parse_queries("one,two")


def test_parse_queries_empty(runner):
    """Empty / whitespace input returns an empty list (no queries)."""
    assert runner.parse_queries("") == []
    assert runner.parse_queries("   ") == []
