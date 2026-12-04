import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import time
from types import SimpleNamespace
import unittest
import isolated_home  # noqa: F401  (must load before any test touches the telemetry home)
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from konvu_telemetry.provider_limits import (
    FetchResult,
    ProviderLimitPoller,
    RPCResponse,
    _claude_token,
    _codex_executable,
    _secure_file,
    decode_claude_usage,
    decode_codex_usage,
    fetch_codex_app_server_limits,
    fetch_claude_limits,
    fetch_codex_limits,
    read_claude_access_token,
    stored_provider_quotas,
    write_provider_quotas,
)
from konvu_telemetry import provider_limits
from konvu_telemetry.fleet_telemetry import enrich_snapshot
from konvu_telemetry.quota_attribution import apply_usage_modes

# A stand-in Codex app-server: answers each request id from REPLIES, then acts out
# the STALL script, so tests can shape exactly what the pipe carries and when.
FAKE_APP_SERVER = """\
import json
import sys
import time

REPLIES = json.loads(sys.argv[1])
STALL = json.loads(sys.argv[2])
out = sys.stdout.buffer
for raw in sys.stdin.buffer:
    request_id = str(json.loads(raw).get("id"))
    if request_id in REPLIES:
        out.write(REPLIES[request_id].encode())
        out.flush()
    if STALL is not None and request_id == STALL["after"]:
        out.write(STALL["partial"].encode())
        out.flush()
        time.sleep(STALL["seconds"])
        sys.exit(0)
"""


class FakeResponse:
    def __init__(self, body: object) -> None:
        self.payload = json.dumps(body).encode()
        self.headers: dict[str, str] = {}
        self.status = 200

    def read(self, size: int = -1) -> bytes:
        return self.payload[:size] if size >= 0 else self.payload

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class ProviderLimitsTests(unittest.TestCase):
    def setUp(self) -> None:
        # Retry jitter off by default so backoff timings are exact.
        jitter = patch(
            "konvu_telemetry.provider_limits.random.uniform", return_value=0.0
        )
        jitter.start()
        self.addCleanup(jitter.stop)

    def test_claude_decodes_provider_percentage_points(self) -> None:
        snapshot = decode_claude_usage(
            {
                "five_hour": {"utilization": 1.0, "resets_at": "2026-01-01T01:00:00Z"},
                "seven_day": {"utilization": 24.5, "resets_at": "2026-01-07T00:00:00Z"},
            },
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        windows = snapshot["windows"]
        assert isinstance(windows, list)
        self.assertEqual([window["used_percent"] for window in windows], [1.0, 24.5])
        self.assertEqual(
            [window["period"] for window in windows], ["five_hour", "weekly"]
        )

    def test_claude_keeps_an_over_reported_window_as_exactly_exhausted(self) -> None:
        snapshot = decode_claude_usage(
            {
                "five_hour": {"utilization": 100.5},
                "seven_day": {"utilization": 40},
            },
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        windows = snapshot["windows"]
        assert isinstance(windows, list)
        self.assertEqual([row["used_percent"] for row in windows], [100.0, 40.0])
        self.assertEqual([row["remaining_percent"] for row in windows], [0.0, 60.0])

    def test_an_over_reported_five_hour_window_still_marks_the_plan_exhausted(
        self,
    ) -> None:
        snapshot: dict[str, object] = {
            "sessions": [{"provider": "claude"}],
            "account_quotas": {
                "claude": decode_claude_usage(
                    {
                        "five_hour": {"utilization": 100.5},
                        "seven_day": {"utilization": 40},
                    },
                    "2026-01-01T00:00:00+00:00",
                )
            },
        }

        apply_usage_modes(snapshot)

        sessions = snapshot["sessions"]
        assert isinstance(sessions, list)
        self.assertEqual(sessions[0]["usage_mode"], "exhausted")

    def test_codex_monthly_remaining_above_100_reads_as_unused(self) -> None:
        snapshot = decode_codex_usage(
            {"rateLimits": {"individualLimit": {"remainingPercent": 100.5}}},
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        windows = snapshot["windows"]
        assert isinstance(windows, list)
        self.assertEqual(
            [(row["used_percent"], row["remaining_percent"]) for row in windows],
            [(0.0, 100.0)],
        )

    def test_codex_monthly_remaining_below_zero_reads_as_exhausted(self) -> None:
        snapshot = decode_codex_usage(
            {"rateLimits": {"individualLimit": {"remainingPercent": -0.5}}},
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        windows = snapshot["windows"]
        assert isinstance(windows, list)
        self.assertEqual(
            [(row["used_percent"], row["remaining_percent"]) for row in windows],
            [(100.0, 0.0)],
        )
        for value in (True, float("nan"), float("-inf"), "0", None):
            self.assertIsNone(provider_limits._remaining_percentage(value), repr(value))

    def test_percentages_still_reject_bools_negatives_and_non_finite_values(
        self,
    ) -> None:
        for value in (True, False, -0.1, float("nan"), float("inf"), "50", None):
            self.assertIsNone(provider_limits._percentage(value), repr(value))
        self.assertEqual(provider_limits._percentage(0), 0.0)
        self.assertEqual(provider_limits._percentage(100), 100.0)

    def test_codex_prefers_multi_bucket_limits_and_preserves_denials(self) -> None:
        snapshot = decode_codex_usage(
            {
                "ordinaryUsageAllowed": False,
                "accountId": "must-not-be-persisted",
                "rateLimits": {
                    "primary": {"usedPercent": 99, "windowDurationMins": 300}
                },
                "rateLimitsByLimitId": {
                    "codex": {
                        "limitName": "Codex",
                        "normalModelSlug": "gpt-6",
                        "primary": {
                            "usedPercent": 12,
                            "windowDurationMins": 300,
                            "resetsAt": 1_767_229_200,
                        },
                        "secondary": {
                            "usedPercent": 34,
                            "windowDurationMins": 10_080,
                            "resetsAt": 1_767_830_400,
                        },
                        "individualLimit": {
                            "remainingPercent": 40,
                            "used": "60",
                            "limit": "100",
                            "resetsAt": 1_767_830_400,
                        },
                        "spendControlReached": True,
                        "rateLimitReachedType": "workspace_member_usage_limit_reached",
                    }
                },
            },
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        windows = snapshot["windows"]
        assert isinstance(windows, list)
        self.assertEqual([row["used_percent"] for row in windows], [12.0, 34.0, 60.0])
        self.assertTrue(all(row["limit_id"] == "codex" for row in windows))
        for row in windows:
            for raw_field in ("limit_name", "model", "used", "limit"):
                self.assertNotIn(raw_field, row)
        self.assertFalse(snapshot["ordinary_usage_allowed"])
        self.assertTrue(snapshot["spend_control_reached"])
        self.assertNotIn("account_id", snapshot)
        self.assertNotIn("accountId", snapshot)

    def test_codex_keeps_denial_even_when_no_percentage_window_exists(self) -> None:
        snapshot = decode_codex_usage(
            {
                "ordinaryUsageAllowed": False,
                "rateLimits": {
                    "limitId": "premium",
                    "rateLimitReachedType": "rate_limit_reached",
                },
            },
            "2026-01-01T00:00:00+00:00",
        )
        assert snapshot is not None
        self.assertEqual(snapshot["windows"], [])
        self.assertFalse(snapshot["ordinary_usage_allowed"])
        self.assertEqual(snapshot["limit_states"], {"premium": "rate_limit_reached"})

    def test_claude_fetch_uses_token_once_without_returning_it(self) -> None:
        requests: list[object] = []

        def open_request(request: object, timeout: float) -> FakeResponse:
            requests.append(request)
            self.assertEqual(timeout, 10.0)
            return FakeResponse({"five_hour": {"utilization": 7}})

        result = fetch_claude_limits(
            1_767_225_600,
            opener=open_request,
            token_reader=lambda: "secret-token",
        )
        self.assertIsNotNone(result.snapshot)
        self.assertNotIn("secret-token", json.dumps(result.snapshot))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].get_header("User-agent"), "claude-code/2.1.0")

    def test_claude_fetch_honors_retry_after_without_reading_error_body(self) -> None:
        error = HTTPError(
            "https://example.test", 429, "rate limited", {"Retry-After": "90"}, None
        )
        result = fetch_claude_limits(
            opener=lambda request, timeout: (_ for _ in ()).throw(error),
            token_reader=lambda: "secret-token",
        )
        self.assertEqual(
            result,
            FetchResult(None, 90.0, failure="rate_limited", error_code=429),
        )

    @patch("konvu_telemetry.provider_limits.fetch_codex_app_server_limits")
    def test_codex_uses_app_server_limits(self, app_server: Mock) -> None:
        app_server.return_value = FetchResult({"windows": [{"period": "monthly"}]})

        result = fetch_codex_limits(1_767_225_600)

        self.assertEqual(result, app_server.return_value)
        app_server.assert_called_once_with(1_767_225_600)

    @patch("konvu_telemetry.provider_limits.fetch_codex_app_server_limits")
    def test_codex_keeps_app_server_failure(self, app_server: Mock) -> None:
        app_server.return_value = FetchResult(
            None, unavailable=True, failure="authentication_failed", error_code=401
        )

        result = fetch_codex_limits(1_767_225_600)

        self.assertEqual(result, app_server.return_value)
        app_server.assert_called_once_with(1_767_225_600)

    @patch("konvu_telemetry.provider_limits._response")
    @patch("konvu_telemetry.provider_limits.subprocess.Popen")
    @patch("konvu_telemetry.provider_limits._codex_executable")
    def test_codex_app_server_does_not_refresh_the_login_token(
        self, executable: Mock, popen: Mock, response: Mock
    ) -> None:
        executable.return_value = "/trusted/codex"
        process = popen.return_value
        process.poll.return_value = 0
        response.side_effect = [
            RPCResponse(result={}),
            RPCResponse(result={"account": {"type": "chatgpt"}}),
            RPCResponse(
                result={
                    "rateLimits": {
                        "primary": {"usedPercent": 12, "windowDurationMins": 10_080},
                        "individualLimit": {"remainingPercent": 88},
                    }
                }
            ),
        ]

        result = fetch_codex_app_server_limits(1_767_225_600)

        assert result.snapshot is not None
        self.assertEqual(len(result.snapshot["windows"]), 2)
        messages = [
            json.loads(call.args[0]) for call in process.stdin.write.call_args_list
        ]
        self.assertIn(
            {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
            messages,
        )

    @patch("konvu_telemetry.provider_limits._response")
    @patch("konvu_telemetry.provider_limits.subprocess.Popen")
    @patch("konvu_telemetry.provider_limits._codex_executable")
    def test_codex_app_server_starts_without_plugin_marketplace_sync(
        self, executable: Mock, popen: Mock, response: Mock
    ) -> None:
        executable.return_value = "/trusted/codex"
        popen.return_value.poll.return_value = 0
        response.return_value = None

        fetch_codex_app_server_limits(1_767_225_600)

        command = popen.call_args.args[0]
        self.assertEqual(command[:3], ["/trusted/codex", "app-server", "--stdio"])
        self.assertEqual(command[command.index("--disable") + 1], "plugins")

    def fake_app_server(
        self,
        directory: Path,
        replies: dict[str, str],
        stall: dict[str, object] | None = None,
    ) -> str:
        """Install the stand-in app-server as a validated codex executable."""
        launcher = directory / "codex"
        script = directory / "app_server.py"
        script.write_text(FAKE_APP_SERVER)
        launcher.write_text(
            "#!/bin/sh\n"
            + " ".join(
                [
                    f"exec {sys.executable} {script}",
                    f"'{json.dumps(replies)}'",
                    f"'{json.dumps(stall)}'",
                    '"$@"',
                ]
            )
            + "\n"
        )
        launcher.chmod(0o700)
        return str(launcher)

    def test_two_app_server_replies_in_one_chunk_are_both_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = self.fake_app_server(
                Path(directory),
                {
                    "1": (
                        '{"id":1,"result":{}}\n'
                        '{"id":2,"result":{"account":{"type":"chatgpt"}}}\n'
                    ),
                    "3": (
                        '{"id":3,"result":{"rateLimits":{"primary":'
                        '{"usedPercent":12,"windowDurationMins":10080}}}}\n'
                    ),
                },
            )
            with (
                patch(
                    "konvu_telemetry.provider_limits._codex_executable",
                    return_value=executable,
                ),
                patch("konvu_telemetry.provider_limits.REQUEST_TIMEOUT_SECONDS", 2.0),
            ):
                result = fetch_codex_app_server_limits(1_767_225_600)

        assert result.snapshot is not None
        self.assertEqual(result.snapshot["windows"][0]["used_percent"], 12.0)

    def test_a_partial_line_then_a_stall_returns_by_the_deadline(self) -> None:
        processes: list[subprocess.Popen[bytes]] = []
        real_popen = subprocess.Popen

        def recording_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            process = real_popen(*args, **kwargs)  # type: ignore[call-overload]
            processes.append(process)
            return process

        with tempfile.TemporaryDirectory() as directory:
            executable = self.fake_app_server(
                Path(directory),
                {"1": '{"id":1,"result":{}}\n'},
                {"after": "2", "partial": '{"id":2,"result":{"acc', "seconds": 30},
            )
            with (
                patch(
                    "konvu_telemetry.provider_limits._codex_executable",
                    return_value=executable,
                ),
                patch("konvu_telemetry.provider_limits.REQUEST_TIMEOUT_SECONDS", 2.0),
                patch(
                    "konvu_telemetry.provider_limits.subprocess.Popen",
                    side_effect=recording_popen,
                ),
            ):
                started = time.monotonic()
                result = fetch_codex_app_server_limits(1_767_225_600)
                elapsed = time.monotonic() - started

        self.assertEqual(result, FetchResult(None, failure="service_unavailable"))
        self.assertLess(elapsed, 5.0)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll(), "child was not stopped")

    def test_a_reply_split_across_pipe_writes_is_assembled(self) -> None:
        read_end, write_end = os.pipe()
        stdout = os.fdopen(read_end, "rb", buffering=0)
        process = SimpleNamespace(stdout=stdout)
        pending = bytearray()

        def write_in_halves() -> None:
            os.write(write_end, b'{"id":7,"res')
            time.sleep(0.2)
            os.write(write_end, b'ult":{"ok":true}}\n')
            os.close(write_end)

        Thread(target=write_in_halves, daemon=True).start()
        try:
            response = provider_limits._response(
                process,  # type: ignore[arg-type]
                7,
                time.monotonic() + 2.0,
                pending,
            )
        finally:
            stdout.close()

        self.assertEqual(response, RPCResponse(result={"ok": True}))

    def test_credential_file_must_be_private_and_token_shape_is_exact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text('{"claudeAiOauth":{"accessToken":"token"}}')
            path.chmod(0o600)
            self.assertEqual(_claude_token(_secure_file(path)), "token")
            path.chmod(0o644)
            self.assertIsNone(_secure_file(path))

    def test_poller_retains_a_recent_result_during_transient_failures(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult(None, failure="network_error"),
            ]
        )
        codex = Mock(return_value=FetchResult({"windows": []}))
        poller = ProviderLimitPoller(claude, codex)

        self.assertEqual(set(poller.refresh(100)), {"claude", "codex"})
        poller.refresh(219)
        self.assertEqual(claude.call_count, 1)
        snapshots = poller.refresh(220)
        self.assertEqual(snapshots["claude"]["windows"], [{"used_percent": 7.0}])
        self.assertEqual(snapshots["claude"]["status"], "stale")
        self.assertEqual(snapshots["claude"]["failure"], "network_error")
        self.assertEqual(claude.call_count, 2)

    def test_poller_retains_canonical_snapshot_when_first_fetch_fails(self) -> None:
        poller = ProviderLimitPoller(
            Mock(return_value=FetchResult(None, failure="network_error")),
            Mock(return_value=FetchResult(None, unavailable=True)),
            initial_snapshots={
                "claude": {
                    "source": "provider_api",
                    "observed_at": "1970-01-01T00:01:40+00:00",
                    "windows": [{"used_percent": 7.0}],
                }
            },
        )

        claude = poller.refresh(220)["claude"]
        self.assertEqual(claude["status"], "stale")
        self.assertEqual(claude["windows"], [{"used_percent": 7.0}])

    def test_poller_replaces_persisted_failure_metadata_after_restart(self) -> None:
        poller = ProviderLimitPoller(
            Mock(return_value=FetchResult(None, failure="network_error")),
            Mock(return_value=FetchResult(None, unavailable=True)),
            initial_snapshots={
                "claude": {
                    "source": "provider_api",
                    "observed_at": "1970-01-01T00:01:40+00:00",
                    "status": "stale",
                    "failure": "rate_limited",
                    "error_code": 429,
                    "windows": [{"used_percent": 7.0}],
                }
            },
        )

        claude = poller.refresh(220)["claude"]
        self.assertEqual(claude["failure"], "network_error")
        self.assertNotIn("error_code", claude)

    @patch("konvu_telemetry.provider_limits.account_quotas_path")
    def test_stored_quotas_accept_only_provider_api_results(
        self, mocked_path: Mock
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "account-quotas.json"
            path.write_text(
                json.dumps(
                    {
                        "claude": {"source": "provider_api", "windows": []},
                        "codex": {"source": "local_fallback", "windows": []},
                    }
                )
            )
            mocked_path.return_value = path
            self.assertEqual(
                stored_provider_quotas(),
                {"claude": {"source": "provider_api", "windows": []}},
            )

    def test_stored_quotas_migrate_from_the_legacy_session_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "live-sessions.json"
            legacy.write_text(
                json.dumps(
                    {
                        "account_quotas": {
                            "claude": {
                                "source": "provider_api",
                                "windows": [{"used_percent": 7.0}],
                            }
                        }
                    }
                )
            )
            with (
                patch(
                    "konvu_telemetry.provider_limits.account_quotas_path",
                    return_value=root / "missing.json",
                ),
                patch(
                    "konvu_telemetry.provider_limits.snapshot_path",
                    return_value=legacy,
                ),
            ):
                stored = stored_provider_quotas()
        self.assertEqual(stored["claude"]["windows"], [{"used_percent": 7.0}])

    def test_provider_quotas_are_private_and_exclude_missing_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "account-quotas.json"
            with patch(
                "konvu_telemetry.provider_limits.account_quotas_path",
                return_value=destination,
            ):
                write_provider_quotas(
                    {
                        "claude": {"source": "provider_api", "windows": []},
                        "codex": None,
                    }
                )
            self.assertEqual(
                json.loads(destination.read_text()),
                {"claude": {"source": "provider_api", "windows": []}},
            )
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_provider_quotas_keep_the_most_recent_poll(self) -> None:
        """`once` and the service poll before locking, so the later writer may be older."""

        def polled(at: float, **fields: object) -> dict[str, object]:
            return {
                "source": "provider_api",
                "windows": [],
                "poll_state": {
                    "next_at": at + 120,
                    "last_polled_at": at,
                    "failures": 0,
                },
                **fields,
            }

        older = polled(100.0, windows=[{"used_percent": 40.0}])
        newer = polled(220.0, windows=[{"used_percent": 47.0}])
        cleared = polled(340.0, status="unavailable", failure="authentication_failed")
        legacy = {"source": "provider_api", "windows": [{"used_percent": 1.0}]}
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "account-quotas.json"
            with patch(
                "konvu_telemetry.provider_limits.account_quotas_path",
                return_value=destination,
            ):
                self.assertEqual(
                    write_provider_quotas({"claude": newer}), {"claude": newer}
                )
                self.assertEqual(
                    write_provider_quotas({"claude": older}), {"claude": newer}
                )
                self.assertEqual(json.loads(destination.read_text()), {"claude": newer})
                # A later poll always lands, including one that cleared the provider.
                self.assertEqual(
                    write_provider_quotas({"claude": cleared}), {"claude": cleared}
                )
                # A record without poll state cannot be ordered and lands as before.
                self.assertEqual(
                    write_provider_quotas({"claude": legacy}), {"claude": legacy}
                )
                self.assertEqual(
                    json.loads(destination.read_text()), {"claude": legacy}
                )

    def test_poller_keeps_last_known_limits_through_two_auth_failures(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult(
                    None,
                    unavailable=True,
                    failure="authentication_failed",
                    error_code=401,
                ),
                FetchResult(
                    None,
                    unavailable=True,
                    failure="authentication_failed",
                    error_code=401,
                ),
                FetchResult(
                    None,
                    unavailable=True,
                    failure="authentication_failed",
                    error_code=401,
                ),
            ]
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        poller.refresh(100)
        first = poller.refresh(220)["claude"]
        second = poller.refresh(340)["claude"]
        self.assertEqual(first["status"], "stale")
        self.assertEqual(second["status"], "stale")
        self.assertEqual(first["windows"], [{"used_percent": 7.0}])
        self.assertEqual(second["windows"], [{"used_percent": 7.0}])

        unavailable = poller.refresh(580)["claude"]
        self.assertEqual(unavailable["source"], "provider_api")
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["failure"], "authentication_failed")
        self.assertEqual(unavailable["error_code"], 401)
        self.assertEqual(unavailable["windows"], [])

    def test_poller_retries_two_auth_failures_without_a_prior_reading(self) -> None:
        claude = Mock(
            return_value=FetchResult(
                None,
                unavailable=True,
                failure="authentication_failed",
                error_code=401,
            )
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        self.assertEqual(poller.refresh(100)["claude"]["status"], "fetching")
        self.assertEqual(poller.refresh(220)["claude"]["status"], "fetching")
        self.assertEqual(poller.refresh(460)["claude"]["status"], "unavailable")

    def test_poller_retains_a_valid_window_during_transient_failures(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult(None, failure="network_error"),
                FetchResult(None, failure="network_error"),
            ]
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        poller.refresh(100)
        stale = poller.refresh(220)["claude"]
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["windows"], [{"used_percent": 7.0}])
        stale = poller.refresh(340)["claude"]
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["windows"], [{"used_percent": 7.0}])

    def test_poller_drops_expired_windows_and_stale_plan_flags(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult(
                    {
                        "ordinary_usage_allowed": False,
                        "limit_states": {"five_hour": "exhausted"},
                        "windows": [
                            {
                                "used_percent": 100.0,
                                "resets_at": "1970-01-01T00:03:20+00:00",
                            }
                        ],
                    }
                ),
                FetchResult(None, failure="network_error"),
            ]
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        poller.refresh(100)
        unavailable = poller.refresh(220)["claude"]
        self.assertEqual(unavailable["status"], "fetching")
        self.assertEqual(unavailable["windows"], [])
        self.assertNotIn("ordinary_usage_allowed", unavailable)
        self.assertNotIn("limit_states", unavailable)

    def test_successful_claude_fetches_are_two_minutes_apart(self) -> None:
        claude = Mock(return_value=FetchResult({"windows": []}))
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        poller.refresh(100)
        poller.refresh(219)
        self.assertEqual(claude.call_count, 1)
        poller.refresh(220)
        self.assertEqual(claude.call_count, 2)

    def test_successful_idle_claude_fetches_are_five_minutes_apart(self) -> None:
        claude = Mock(return_value=FetchResult({"windows": []}))
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        poller.refresh(100, frozenset())
        poller.refresh(399, frozenset())
        self.assertEqual(claude.call_count, 1)
        poller.refresh(400, frozenset())
        self.assertEqual(claude.call_count, 2)

    def test_poller_restores_pending_backoff_without_a_prior_reading(self) -> None:
        claude = Mock(return_value=FetchResult(None, failure="rate_limited"))
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
            initial_snapshots={
                "claude": {
                    "source": "provider_api",
                    "status": "fetching",
                    "failure": "rate_limited",
                    "windows": [],
                    "poll_state": {
                        "next_at": 1_000.0,
                        "last_polled_at": 100.0,
                        "failures": 1,
                    },
                }
            },
        )

        snapshot = poller.refresh(999)["claude"]
        self.assertEqual(claude.call_count, 0)
        self.assertEqual(snapshot["status"], "fetching")
        self.assertEqual(snapshot["poll_state"]["next_at"], 1_000.0)

    def test_a_rate_limit_retries_in_seconds_rather_than_hours(self) -> None:
        """A 429 throttles the endpoint; it does not mean the figures stopped."""
        claude = Mock(
            return_value=FetchResult(None, failure="rate_limited", error_code=429)
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        with patch("konvu_telemetry.provider_limits.random.uniform", return_value=0.0):
            poller.refresh(100)
            poller.refresh(119)
            self.assertEqual(claude.call_count, 1, "20s backoff has not elapsed")
            poller.refresh(120)
            self.assertEqual(claude.call_count, 2, "retried 20s later, not an hour")

    def test_a_run_of_rate_limits_doubles_the_wait_up_to_a_ceiling(self) -> None:
        claude = Mock(
            return_value=FetchResult(None, failure="rate_limited", error_code=429)
        )
        poller = ProviderLimitPoller(
            claude,
            Mock(return_value=FetchResult(None, unavailable=True)),
        )

        with patch("konvu_telemetry.provider_limits.random.uniform", return_value=0.0):
            poller.refresh(0)  # first refusal, wait 20s
            poller.refresh(20)  # second, wait 40s
            poller.refresh(59)
            self.assertEqual(claude.call_count, 2)
            poller.refresh(60)  # third, wait 80s
            self.assertEqual(claude.call_count, 3)
            poller.refresh(139)
            self.assertEqual(claude.call_count, 3)
            poller.refresh(140)
            self.assertEqual(claude.call_count, 4)

    @patch("konvu_telemetry.provider_limits.random.uniform", return_value=0.0)
    def test_the_backoff_never_exceeds_its_ceiling(self, _jitter: Mock) -> None:
        self.assertEqual(provider_limits._rate_limit_delay(1, None), 20.0)
        self.assertEqual(provider_limits._rate_limit_delay(2, None), 40.0)
        for failures in (20, 100):
            self.assertLessEqual(
                provider_limits._rate_limit_delay(failures, None),
                provider_limits.RATE_LIMIT_MAX_BACKOFF_SECONDS
                + provider_limits.RATE_LIMIT_MAX_JITTER_SECONDS,
            )

    def test_a_longer_retry_after_wins_but_a_shorter_one_does_not(self) -> None:
        """The provider's own wait is a floor, never a ceiling."""
        with patch("konvu_telemetry.provider_limits.random.uniform", return_value=0.0):
            self.assertEqual(provider_limits._rate_limit_delay(1, 300.0), 300.0)
            self.assertEqual(provider_limits._rate_limit_delay(1, 5.0), 20.0)

    def test_rate_limit_retries_are_jittered(self) -> None:
        """Several machines on one account must not retry in lockstep."""
        with patch(
            "konvu_telemetry.provider_limits.random.uniform", return_value=1.5
        ) as jitter:
            self.assertEqual(provider_limits._rate_limit_delay(1, None), 21.5)
        jitter.assert_called_once_with(0.0, 2.0)

    def test_poller_respects_provider_retry_after(self) -> None:
        claude = Mock(return_value=FetchResult(None, 300))
        codex = Mock(return_value=FetchResult(None))
        poller = ProviderLimitPoller(claude, codex)

        poller.refresh(100)
        poller.refresh(399)
        self.assertEqual(claude.call_count, 1)
        poller.refresh(400)
        self.assertEqual(claude.call_count, 2)

    def test_poller_backs_off_repeated_transient_failures(self) -> None:
        claude = Mock(return_value=FetchResult(None))
        codex = Mock(return_value=FetchResult(None, unavailable=True))
        poller = ProviderLimitPoller(claude, codex)

        poller.refresh(100)
        poller.refresh(220)
        poller.refresh(340)
        self.assertEqual(claude.call_count, 2)
        poller.refresh(460)
        self.assertEqual(claude.call_count, 3)

    def test_an_unavailable_provider_backs_off_instead_of_reprobing(self) -> None:
        codex = Mock(
            return_value=FetchResult(
                None, unavailable=True, failure="service_unavailable"
            )
        )
        poller = ProviderLimitPoller(
            Mock(return_value=FetchResult({"windows": []})), codex
        )

        poller.refresh(0)  # first failure, wait 10s
        poller.refresh(10)  # second, wait 20s
        poller.refresh(20)
        self.assertEqual(codex.call_count, 2)
        poller.refresh(30)  # third, wait 40s
        self.assertEqual(codex.call_count, 3)
        poller.refresh(69)
        self.assertEqual(codex.call_count, 3)
        poller.refresh(70)
        self.assertEqual(codex.call_count, 4)

    def test_a_failure_that_never_reached_claude_retries_in_10_seconds(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult(None, failure="network_error"),
                FetchResult(None, unavailable=True, failure="credentials_unavailable"),
                FetchResult({"windows": [{"used_percent": 8.0}]}),
            ]
        )
        poller = ProviderLimitPoller(
            claude, Mock(return_value=FetchResult({"windows": []}))
        )

        poller.refresh(0)
        poller.refresh(120)  # network error, wait 10s
        kept = poller.refresh(130)["claude"]  # keychain miss, wait 20s
        self.assertEqual(kept["windows"], [{"used_percent": 7.0}])
        self.assertEqual(kept["status"], "stale")
        poller.refresh(149)
        self.assertEqual(claude.call_count, 3)
        self.assertEqual(
            poller.refresh(150)["claude"]["windows"], [{"used_percent": 8.0}]
        )

    def test_a_keychain_miss_after_network_errors_keeps_the_limits(self) -> None:
        claude = Mock(
            side_effect=[
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult(None, failure="network_error"),
                FetchResult(None, failure="network_error"),
                FetchResult(None, unavailable=True, failure="credentials_unavailable"),
            ]
        )
        poller = ProviderLimitPoller(
            claude, Mock(return_value=FetchResult({"windows": []}))
        )

        poller.refresh(0)
        poller.refresh(120)
        poller.refresh(130)
        kept = poller.refresh(150)["claude"]
        self.assertEqual(claude.call_count, 4)
        self.assertEqual(kept["windows"], [{"used_percent": 7.0}])
        self.assertEqual(kept["status"], "stale")

    def test_a_restart_keeps_stale_limits_stale(self) -> None:
        stored = {
            "source": "provider_api",
            "status": "stale",
            "failure": "authentication_failed",
            "error_code": 401,
            "observed_at": "1970-01-01T00:01:40+00:00",
            "windows": [{"used_percent": 100.0}],
            "poll_state": {"next_at": 10_000.0, "last_polled_at": 100.0, "failures": 2},
        }
        poller = ProviderLimitPoller(
            Mock(),
            Mock(return_value=FetchResult({"windows": []})),
            initial_snapshots={"claude": stored},
        )

        restored = poller.refresh(200)["claude"]
        self.assertEqual(restored["status"], "stale")
        self.assertEqual(restored["failure"], "authentication_failed")
        self.assertEqual(restored["error_code"], 401)
        self.assertEqual(restored["windows"], [{"used_percent": 100.0}])

    def test_retry_jitter_stays_within_a_fifth_of_the_delay(self) -> None:
        with patch(
            "konvu_telemetry.provider_limits.random.uniform",
            side_effect=lambda low, high: high,
        ):
            self.assertEqual(
                provider_limits._transient_failure_delay("codex", None, 1, None), 12.0
            )
            self.assertEqual(
                provider_limits._transient_failure_delay(
                    "claude", "provider_error", 2, None
                ),
                288.0,
            )

    def test_a_success_after_unavailable_results_resets_the_backoff(self) -> None:
        codex = Mock(
            side_effect=[
                FetchResult(None, unavailable=True, failure="service_unavailable"),
                FetchResult(None, unavailable=True, failure="service_unavailable"),
                FetchResult({"windows": [{"used_percent": 7.0}]}),
                FetchResult({"windows": [{"used_percent": 8.0}]}),
            ]
        )
        poller = ProviderLimitPoller(
            Mock(return_value=FetchResult({"windows": []})), codex
        )

        poller.refresh(0)
        poller.refresh(120)
        recovered = poller.refresh(360)["codex"]
        self.assertEqual(recovered["windows"], [{"used_percent": 7.0}])
        self.assertEqual(recovered["poll_state"]["failures"], 0)
        poller.refresh(479)
        self.assertEqual(codex.call_count, 3)
        poller.refresh(480)
        self.assertEqual(codex.call_count, 4)

    def test_a_definitive_auth_failure_keeps_backing_off(self) -> None:
        claude = Mock(
            return_value=FetchResult(
                None,
                unavailable=True,
                failure="authentication_failed",
                error_code=401,
            )
        )
        poller = ProviderLimitPoller(
            claude, Mock(return_value=FetchResult({"windows": []}))
        )

        poller.refresh(100)  # wait 120s
        poller.refresh(220)  # wait 240s
        poller.refresh(460)  # definitive, wait 480s
        self.assertEqual(poller.refresh(940)["claude"]["status"], "unavailable")
        self.assertEqual(claude.call_count, 4)
        poller.refresh(1839)  # fourth failure waits the 900s ceiling
        self.assertEqual(claude.call_count, 4)
        poller.refresh(1840)
        self.assertEqual(claude.call_count, 5)

    def test_secure_file_does_not_follow_symlinks(self) -> None:
        if not hasattr(os, "O_NOFOLLOW"):
            self.skipTest("platform has no O_NOFOLLOW")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("secret")
            target.chmod(0o600)
            link = Path(directory) / "link"
            link.symlink_to(target)
            self.assertIsNone(_secure_file(link))

    def test_keychain_is_a_fallback_when_the_private_file_is_missing(self) -> None:
        with (
            patch(
                "konvu_telemetry.provider_limits.Path.home",
                return_value=Path("/missing"),
            ),
            patch("konvu_telemetry.provider_limits._keychain_credential") as keychain,
        ):
            keychain.return_value = '{"claudeAiOauth":{"accessToken":"token"}}'
            self.assertEqual(read_claude_access_token(), "token")

    def test_codex_executable_ignores_path_and_uses_a_validated_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            injected = home / "injected" / "codex"
            installed = home / ".local" / "bin" / "codex"
            injected.parent.mkdir()
            installed.parent.mkdir(parents=True)
            injected.write_text("untrusted")
            installed.write_text("trusted")
            injected.chmod(0o700)
            installed.chmod(0o700)
            with (
                patch.dict(os.environ, {"PATH": str(injected.parent)}),
                patch("konvu_telemetry.provider_limits.Path.home", return_value=home),
                patch.object(
                    Path,
                    "resolve",
                    autospec=True,
                    side_effect=lambda path, strict=False: (
                        path
                        if path == installed
                        else (_ for _ in ()).throw(FileNotFoundError())
                    ),
                ),
            ):
                self.assertEqual(_codex_executable(), str(installed))

    def test_codex_executable_rejects_a_writable_install(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            installed = home / ".local" / "bin" / "codex"
            installed.parent.mkdir(parents=True)
            installed.write_text("unsafe")
            installed.chmod(0o722)
            with (
                patch("konvu_telemetry.provider_limits.Path.home", return_value=home),
                patch.object(
                    Path,
                    "resolve",
                    autospec=True,
                    side_effect=lambda path, strict=False: (
                        path
                        if path == installed
                        else (_ for _ in ()).throw(FileNotFoundError())
                    ),
                ),
            ):
                self.assertIsNone(_codex_executable())

    def test_provider_results_are_the_only_account_quota_source(self) -> None:
        snapshot: dict[str, object] = {"sessions": []}
        fresh = {"source": "provider_api", "windows": [{"used_percent": 7.0}]}
        enrich_snapshot(
            snapshot,
            [],
            [],
            100.0,
            {"claude": fresh, "codex": None},
        )
        self.assertEqual(snapshot["account_quotas"], {"claude": fresh})

        snapshot = {"sessions": []}
        enrich_snapshot(snapshot, [], [], 100.0, {"claude": None, "codex": None})
        self.assertEqual(snapshot["account_quotas"], {})


if __name__ == "__main__":
    unittest.main()
