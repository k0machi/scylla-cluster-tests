# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
#
# See LICENSE for more details.
#
# Copyright (c) 2026 ScyllaDB

"""finish-argus-test-run: an ABORTED build with infra errors in its events becomes TEST_ERROR."""

from unittest.mock import MagicMock, call, patch

import pytest
from click.testing import CliRunner

import sct
from argus.client.base import ArgusClientError
from argus.common.enums import TestStatus as ArgusStatus  # not "Test*", pytest would try to collect it
from sdcm.sct_events.events_device import EVENTS_LOG_DIR
from sdcm.sct_events.file_logger import CRITICAL_LOG, ERROR_LOG, SEVERITY_LOG_FILES

TEST_ID = "a6e16e4b-ebdc-4d08-8fb9-7c58f9b78f5b"
SPOT_EVENT = "2026-01-01 10:00:00.000: (SpotTerminationEvent Severity.CRITICAL) node=n1 message=terminated"
UNRELATED_EVENT = "2026-01-01 10:00:00.000: (TestFrameworkEvent Severity.ERROR) source=Test.test_run() message=boom"


@pytest.fixture
def runner() -> CliRunner:
    """Give a Click runner for the sct.py commands."""
    return CliRunner()


@pytest.fixture
def test_config() -> MagicMock:
    """Patch the SCT configuration and the test config of sct.py with mocks."""
    config = MagicMock()
    config.base_logdir.return_value = "/base/logdir"
    with (
        patch("sct.SCTConfiguration") as sct_configuration,
        patch("sct.get_test_config", return_value=config),
    ):
        sct_configuration.return_value.get.side_effect = lambda key, *_: {"test_id": TEST_ID}.get(key)
        yield config


def _make_testrun_dir(tmp_path, critical_events: list[str], error_events: list[str]):
    events_dir = tmp_path / EVENTS_LOG_DIR
    events_dir.mkdir()
    for log_file_name in SEVERITY_LOG_FILES.values():
        events = {CRITICAL_LOG: critical_events, ERROR_LOG: error_events}.get(log_file_name, [])
        (events_dir / log_file_name).write_text("\n".join(events) + "\n")
    return tmp_path


def _run_finish(runner, *extra_args):
    return runner.invoke(sct.finish_argus_test_run, ["--jenkins-status", "ABORTED", *extra_args])


@pytest.mark.parametrize(
    "critical_events, error_events, expected_status",
    [
        pytest.param([SPOT_EVENT], [], ArgusStatus.TEST_ERROR, id="spot-termination-gives-test-error"),
        pytest.param([], [UNRELATED_EVENT], ArgusStatus.ABORTED, id="no-infra-error-stays-aborted"),
    ],
)
def test_aborted_status_from_events(runner, test_config, tmp_path, critical_events, error_events, expected_status):
    """An ABORTED run gets TEST_ERROR only when its events show an infra error."""
    testrun_dir = _make_testrun_dir(tmp_path, critical_events, error_events)

    with patch("sct.get_testrun_dir", return_value=str(testrun_dir)) as get_testrun_dir:
        result = _run_finish(runner)

    assert result.exit_code == 0, result.output
    test_config.argus_client().set_sct_run_status.assert_called_once_with(expected_status)
    test_config.argus_client().finalize_sct_run.assert_called_once()
    get_testrun_dir.assert_called_once_with("/base/logdir", TEST_ID)


def test_aborted_without_testrun_dir_stays_aborted(runner, test_config) -> None:
    """An ABORTED run with no testrun directory stays ABORTED."""
    with patch("sct.get_testrun_dir", return_value=None) as get_testrun_dir:
        result = _run_finish(runner, "--logdir", "/custom/logdir")

    assert result.exit_code == 0, result.output
    get_testrun_dir.assert_called_once_with("/custom/logdir", TEST_ID)
    test_config.argus_client().set_sct_run_status.assert_called_once_with(ArgusStatus.ABORTED)
    test_config.argus_client().finalize_sct_run.assert_called_once()


@pytest.fixture
def live_instance_costs():
    """Patch the safety net that prices the instances a run left alive."""
    with patch("sct.report_costs_of_live_instances") as report_live:
        yield report_live


@pytest.mark.parametrize(
    "jenkins_status, argus_status, finalized",
    [
        pytest.param("ABORTED", None, True, id="aborted"),
        pytest.param("FAILURE", ArgusStatus.RUNNING, True, id="unfinished-run"),
        pytest.param("SUCCESS", ArgusStatus.PASSED, False, id="already-finished-run"),
    ],
)
def test_finish_prices_the_live_instances_after_the_finalize(
    runner, test_config, live_instance_costs, jenkins_status, argus_status, finalized
):
    """The safety net runs on every path, after the finalize."""
    calls = MagicMock()
    argus_client = test_config.argus_client()
    argus_client.get_status.return_value = argus_status
    calls.attach_mock(argus_client.finalize_sct_run, "finalize")
    calls.attach_mock(live_instance_costs, "report_live")
    with patch("sct.get_testrun_dir", return_value=None):
        result = runner.invoke(sct.finish_argus_test_run, ["--jenkins-status", jenkins_status])

    assert result.exit_code == 0, result.output
    expected = [call.report_live(sct.SCTConfiguration.return_value, argus_client)]
    if finalized:
        expected.insert(0, call.finalize())
    assert calls.mock_calls == expected


def test_finish_prices_the_live_instances_when_argus_fails_to_finalize(runner, test_config, live_instance_costs):
    """An Argus error while finishing the run still leaves the safety net to run."""
    argus_client = test_config.argus_client()
    argus_client.set_sct_run_status.side_effect = ArgusClientError("argus is down")
    with patch("sct.get_testrun_dir", return_value=None):
        result = _run_finish(runner, "--logdir", "/custom/logdir")

    assert result.exit_code == 0, result.output
    live_instance_costs.assert_called_once_with(sct.SCTConfiguration.return_value, argus_client)
