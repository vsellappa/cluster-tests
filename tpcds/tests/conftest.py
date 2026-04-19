"""Shared pytest fixtures for the tpcds/ unit tests.

The real driver imports ``boto3`` + ``jinja2`` at module load. Both are small
and stdlib-adjacent, but we still want the tests to run in CI sandboxes that
may not have them. The import of ``tpcds_runner`` is therefore deferred to
the point where a test actually needs it, via the ``runner`` fixture.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

CONTAINER_DIR = Path(__file__).resolve().parent.parent / "container"


@pytest.fixture(scope="session")
def runner() -> Any:
    """Import ``tpcds_runner.py`` from the container dir once per session."""
    spec = importlib.util.spec_from_file_location(
        "tpcds_runner", CONTAINER_DIR / "tpcds_runner.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["tpcds_runner"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def valid_handoff() -> dict:
    """A minimal but complete handoff document that passes validation."""
    return {
        "handoff_version": 1,
        "kind": "ephemeral-ec2-runner",
        "ts": "20260419-103000",
        "env_name": "partnerdemo",
        "aws": {"region": "ap-southeast-1", "account": "037356316600"},
        "instance": {
            "id": "i-0abc123def456",
            "type": "t3.micro",
            "ami_id": "ami-000",
            "vpc_id": "vpc-000",
            "subnet_id": "subnet-000",
        },
        "iam": {
            "role": "smoke-runner-partnerdemo-20260419-103000",
            "instance_profile": "smoke-runner-partnerdemo-20260419-103000",
            "managed_policy_arn": (
                "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
            ),
        },
        "security_groups": {
            "ephemeral": "sg-000",
            "cloudera": ["sg-cluster-1"],
        },
    }
