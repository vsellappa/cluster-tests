"""Teardown tests — every AWS resource in the handoff must be reaped."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError


def _build_driver(runner, handoff, monkeypatch):
    """Instantiate a ``TpcdsDriver`` with every boto3 client mocked."""
    monkeypatch.setenv("TPCDS_CLUSTER_HOST", "hs2.example")
    monkeypatch.setattr(runner.time, "sleep", lambda *_a, **_k: None)
    fake_session = MagicMock()
    clients = {
        "ec2": MagicMock(),
        "iam": MagicMock(),
        "ssm": MagicMock(),
        "sts": MagicMock(),
    }
    fake_session.client.side_effect = lambda name: clients[name]
    clients["sts"].get_caller_identity.return_value = {
        "Account": "037356316600", "Arn": "arn::tester"
    }
    clients["ec2"].get_waiter.return_value = MagicMock()
    with patch.object(runner.boto3, "Session", return_value=fake_session):
        driver = runner.TpcdsDriver(handoff)
    return driver, clients


def test_teardown_deletes_every_resource(runner, valid_handoff, monkeypatch):
    """Happy path — all four AWS resources are removed in correct order."""
    d, clients = _build_driver(runner, valid_handoff, monkeypatch)
    d.teardown()

    # EC2 instance terminated + waited on.
    clients["ec2"].terminate_instances.assert_called_once_with(
        InstanceIds=[d.instance_id]
    )
    clients["ec2"].get_waiter.assert_called_with("instance_terminated")

    # IAM profile detached and deleted.
    clients["iam"].remove_role_from_instance_profile.assert_called_once_with(
        InstanceProfileName=d.iam_profile, RoleName=d.iam_role,
    )
    clients["iam"].delete_instance_profile.assert_called_once_with(
        InstanceProfileName=d.iam_profile
    )

    # IAM role policy detached + role deleted.
    clients["iam"].detach_role_policy.assert_called_once_with(
        RoleName=d.iam_role, PolicyArn=runner.SSM_MANAGED_POLICY,
    )
    clients["iam"].delete_role.assert_called_once_with(RoleName=d.iam_role)

    # Ephemeral SG deleted.
    clients["ec2"].delete_security_group.assert_called_with(GroupId=d.sg_id)


def test_teardown_is_idempotent_to_already_missing_resources(
    runner, valid_handoff, monkeypatch
):
    """Resources that are already gone (AWS returns NotFound) must not abort."""
    d, clients = _build_driver(runner, valid_handoff, monkeypatch)

    def raise_not_found(*_a, **_kw):
        raise ClientError(
            {"Error": {"Code": "NoSuchEntity", "Message": "gone"}},
            "op",
        )

    clients["iam"].delete_instance_profile.side_effect = raise_not_found
    clients["iam"].delete_role.side_effect = raise_not_found
    clients["ec2"].terminate_instances.side_effect = raise_not_found
    # SG retries 5 times; every attempt raises.
    clients["ec2"].delete_security_group.side_effect = raise_not_found

    # Must not raise — teardown is best-effort/idempotent.
    d.teardown()

    # We still saw all four delete attempts, even though each failed.
    clients["ec2"].terminate_instances.assert_called_once()
    clients["iam"].delete_instance_profile.assert_called_once()
    clients["iam"].delete_role.assert_called_once()
    assert clients["ec2"].delete_security_group.call_count == 5  # retry loop


def test_teardown_retries_sg_delete_while_eni_detaches(
    runner, valid_handoff, monkeypatch
):
    """SG deletion retries until it succeeds (ENIs detach asynchronously)."""
    d, clients = _build_driver(runner, valid_handoff, monkeypatch)
    # First 2 calls raise DependencyViolation; 3rd succeeds.
    err = ClientError(
        {"Error": {"Code": "DependencyViolation", "Message": "eni busy"}},
        "DeleteSecurityGroup",
    )
    clients["ec2"].delete_security_group.side_effect = [err, err, None]

    d.teardown()
    assert clients["ec2"].delete_security_group.call_count == 3


def test_teardown_skips_when_handoff_identifiers_missing(
    runner, valid_handoff, monkeypatch
):
    """An identifier that's falsy must short-circuit its own teardown branch."""
    # Null out the IAM + SG to simulate a handoff that only carries an instance.
    handoff = dict(valid_handoff)
    handoff["iam"] = {
        "role": "", "instance_profile": "",
        "managed_policy_arn": runner.SSM_MANAGED_POLICY,
    }
    handoff["security_groups"] = {"ephemeral": "", "cloudera": []}
    # ``read_handoff`` enforces these fields; we bypass validation and
    # construct the driver directly to exercise teardown's defensive branches.
    d, clients = _build_driver(runner, handoff, monkeypatch)
    d.teardown()
    # Instance still terminated.
    clients["ec2"].terminate_instances.assert_called_once()
    # IAM / SG calls not made.
    clients["iam"].delete_instance_profile.assert_not_called()
    clients["iam"].delete_role.assert_not_called()
    clients["ec2"].delete_security_group.assert_not_called()
