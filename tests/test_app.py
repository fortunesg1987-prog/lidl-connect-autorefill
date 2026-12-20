import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import (
    ApiError,
    Config,
    ConfigError,
    CredentialsRejected,
    EXIT_CHECK_FAILED,
    EXIT_CREDENTIALS_REJECTED,
    KNOWN_REFILL_ERROR_TEXT,
    RefillDaemon,
    _is_known_refill_response,
    check_readiness,
    load_config,
)


class FakeClient:
    def __init__(self, buckets, refill_status=500):
        self.buckets = iter(buckets)
        self.refill_status = refill_status
        self.refills = 0

    def refillable_bucket(self):
        return next(self.buckets)

    def request_refill(self):
        self.refills += 1
        return self.refill_status, {
            "errors": [{"extensions": {"magma_code": 1012, "process": "bookTariffoptionsDirect"}}]
        }


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def config(**changes):
    values = dict(
        username="49123",
        password="secret",
        verification_delay_seconds=1,
    )
    values.update(changes)
    return Config(**values)


class DaemonTests(unittest.TestCase):
    def test_does_not_refill_above_threshold(self):
        client = FakeClient([{"left": 0.5, "max": 1}])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)
        self.assertEqual(daemon.cycle(), 60)
        self.assertEqual(client.refills, 0)

    def test_invalid_quota_values_fail_readiness_and_never_refill(self):
        invalid_buckets = (
            {"left": float("nan"), "max": 1},
            {"left": 0, "max": float("nan")},
            {"left": float("inf"), "max": 1},
            {"left": 0, "max": 0},
            {"left": True, "max": 1},
        )
        for bucket in invalid_buckets:
            with self.subTest(bucket=bucket):
                with self.assertRaises(ApiError):
                    check_readiness(FakeClient([bucket]))

                client = FakeClient([bucket])
                daemon = RefillDaemon(config(), client, sleep=lambda _: None)
                with self.assertRaises(ApiError):
                    daemon.cycle()
                self.assertEqual(client.refills, 0)

    def test_uses_fast_poll_near_empty(self):
        client = FakeClient([{"left": 0.075, "max": 1}])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)
        with self.assertLogs("lidl-autorefill", level="INFO") as logs:
            self.assertEqual(daemon.cycle(), 30)
        self.assertIn("fixed near-empty threshold", "\n".join(logs.output))

    def test_subresolution_usage_rate_omits_remaining_time_estimate(self):
        clock = FakeClock()
        daemon = RefillDaemon(config(), FakeClient([]), clock=clock)
        daemon.last_usage_observation = (0, 0.5)
        daemon.usage_rate_gb_per_second = 1e-12
        clock.now = 60

        with self.assertLogs("lidl-autorefill", level="INFO") as logs:
            daemon._observe_usage(0.5)

        output = "\n".join(logs.output)
        self.assertIn("0.0 MB/min", output)
        self.assertIn("omitted below reportable precision", output)
        self.assertNotIn("estimated", output)
        self.assertEqual(daemon.usage_rate_gb_per_second, 0.0)

    def test_observed_usage_starts_and_expires_activity_pulse(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0.80, "max": 1},
            {"left": 0.75, "max": 1},
            {"left": 0.75, "max": 1},
            {"left": 0.75, "max": 1},
        ])
        daemon = RefillDaemon(
            config(),
            client,
            sleep=lambda _: None,
            clock=clock,
        )

        self.assertEqual(daemon.cycle(), 60)
        clock.now = 60
        self.assertEqual(daemon.cycle(), 10)
        clock.now = 179
        self.assertEqual(daemon.cycle(), 10)
        clock.now = 180
        self.assertEqual(daemon.cycle(), 60)

    def test_quota_increase_resets_rate_and_preserves_active_pulse(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0.80, "max": 1},
            {"left": 0.75, "max": 1},
            {"left": 0.90, "max": 1},
        ])
        daemon = RefillDaemon(
            config(),
            client,
            sleep=lambda _: None,
            clock=clock,
        )

        self.assertEqual(daemon.cycle(), 60)
        clock.now = 60
        self.assertEqual(daemon.cycle(), 10)
        self.assertGreater(daemon.activity_pulse_until, clock.now)
        clock.now = 70
        self.assertEqual(daemon.cycle(), 10)
        self.assertIsNone(daemon.usage_rate_gb_per_second)
        self.assertGreater(daemon.activity_pulse_until, clock.now)

    def test_rate_adjusted_threshold_triggers_refill_early(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0.30, "max": 1},
            {"left": 0.13, "max": 1},
            {"left": 0.13, "max": 1},
            {"left": 0.13, "max": 1},
            {"left": 0.13, "max": 1},
        ])
        daemon = RefillDaemon(
            config(),
            client,
            sleep=lambda _: None,
            clock=clock,
        )
        self.assertEqual(daemon.cycle(), 60)
        clock.now = 60
        with self.assertLogs("lidl-autorefill", level="INFO") as logs:
            self.assertEqual(daemon.cycle(), 0)
        output = "\n".join(logs.output)
        self.assertIn("Usage rate:", output)
        self.assertIn("rate-adjusted refill threshold", output)
        self.assertEqual(client.refills, 1)
        clock.now = 70
        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(client.refills, 2)

    def test_verifies_success_despite_http_500(self):
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 1, "max": 1},
        ])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)
        self.assertEqual(daemon.cycle(), 10)
        self.assertEqual(client.refills, 1)
        self.assertEqual(daemon.failures, 0)

    def test_waits_for_delayed_provisioning(self):
        client = FakeClient([
            {"left": 0.01, "max": 1},
            {"left": 0.01, "max": 1},
            {"left": 0.99, "max": 1},
        ])
        daemon = RefillDaemon(
            config(),
            client,
            sleep=lambda _: None,
            clock=FakeClock(),
        )
        self.assertEqual(daemon.cycle(), 0)
        daemon.clock.now = 10
        self.assertEqual(daemon.cycle(), 60)
        self.assertEqual(client.refills, 1)
        self.assertEqual(daemon.failures, 0)

    def test_unverified_refill_retries_on_next_low_quota_cycle(self):
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
        ])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)
        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(daemon.failures, 1)
        self.assertEqual(client.refills, 1)

        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(daemon.failures, 2)
        self.assertEqual(client.refills, 2)

    def test_failed_quota_read_does_not_delay_next_refill_attempt(self):
        class VerificationReadFailsOnce:
            def __init__(self):
                self.reads = 0
                self.refills = 0

            def refillable_bucket(self):
                self.reads += 1
                if self.reads == 2:
                    raise ApiError(503, "temporarily unavailable")
                return {"left": 0, "max": 1}

            def request_refill(self):
                self.refills += 1
                return 500, {}

        clock = FakeClock()

        def sleep(seconds):
            clock.now += seconds

        client = VerificationReadFailsOnce()
        daemon = RefillDaemon(
            config(),
            client,
            sleep=sleep,
            clock=clock,
        )

        with self.assertLogs("lidl-autorefill", level="ERROR") as logs:
            self.assertEqual(daemon.cycle(), 0)
        self.assertIn("Could not verify quota", "\n".join(logs.output))
        self.assertNotIn("No quota increase observed", "\n".join(logs.output))
        self.assertTrue(daemon.last_cycle_failed)
        self.assertEqual(client.refills, 1)

        clock.now = 2
        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(client.refills, 2)

    def test_delayed_refill_can_be_confirmed_after_fast_retries(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0.0, "max": 1},
            {"left": 0.0, "max": 1},
            {"left": 0.0, "max": 1},
            {"left": 0.0, "max": 1},
            {"left": 0.0, "max": 1},
            {"left": 1.0, "max": 1},
        ])
        daemon = RefillDaemon(
            config(verification_delay_seconds=10),
            client,
            sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
            clock=clock,
        )

        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(client.refills, 1)
        self.assertEqual(daemon.cycle(), 0)
        self.assertEqual(client.refills, 2)
        self.assertEqual(daemon.cycle(), 10)
        self.assertEqual(client.refills, 3)
        self.assertEqual(daemon.last_usage_observation, (30, 1.0))
        self.assertGreater(daemon.activity_pulse_until, clock.now)

    def test_run_retries_after_verification_without_an_extra_wait(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
            {"left": 1, "max": 1},
        ])
        daemon_holder = {}
        sleep_calls = []

        def sleep(seconds):
            sleep_calls.append(seconds)
            clock.now += seconds
            if len(sleep_calls) == 3:
                daemon_holder["daemon"].stop()

        daemon = RefillDaemon(
            config(verification_delay_seconds=1),
            client,
            sleep=sleep,
            clock=clock,
        )
        daemon_holder["daemon"] = daemon

        with patch("app._emit_event"):
            self.assertEqual(daemon.run(), 0)
        self.assertEqual(client.refills, 2)
        self.assertEqual(sleep_calls, [1, 1, 1])

    def test_confirmed_refill_starts_fast_pulse_from_new_quota_baseline(self):
        clock = FakeClock()
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 1, "max": 1},
            {"left": 0.99, "max": 1},
        ])

        def sleep(seconds):
            clock.now += seconds

        daemon = RefillDaemon(
            config(verification_delay_seconds=10),
            client,
            sleep=sleep,
            clock=clock,
        )

        self.assertEqual(daemon.cycle(), 10)
        self.assertEqual(daemon.last_usage_observation, (10, 1.0))
        self.assertEqual(daemon.usage_rate_gb_per_second, None)
        self.assertEqual(daemon.activity_pulse_until, 130)

        clock.now = 20
        self.assertEqual(daemon.cycle(), 10)
        self.assertEqual(daemon.last_usage_observation, (20, 0.99))
        self.assertAlmostEqual(daemon.usage_rate_gb_per_second, 0.001)

    def test_once_returns_failure_when_refill_is_unverified(self):
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 0, "max": 1},
        ])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)

        with patch("app._emit_event"):
            self.assertEqual(daemon.run(once=True), EXIT_CHECK_FAILED)

    def test_once_returns_success_when_refill_is_verified(self):
        client = FakeClient([
            {"left": 0, "max": 1},
            {"left": 1, "max": 1},
        ])
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)

        with patch("app._emit_event"):
            self.assertEqual(daemon.run(once=True), 0)

    def test_credentials_rejection_during_refill_verification_is_terminal(self):
        class VerificationRejectingClient:
            calls = 0
            refills = 0

            def refillable_bucket(self):
                self.calls += 1
                if self.calls == 1:
                    return {"left": 0, "max": 1}
                raise CredentialsRejected(401, "rejected during verification")

            def request_refill(self):
                self.refills += 1
                return 500, {}

        client = VerificationRejectingClient()
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)

        with patch("app._emit_event") as emit_event:
            self.assertEqual(daemon.run(once=True), EXIT_CREDENTIALS_REJECTED)
        self.assertEqual(client.refills, 1)
        event = emit_event.call_args.args[0]
        self.assertEqual(event["event"], "lifecycle")
        self.assertEqual(event["status"], "stopped")
        self.assertEqual(event["reason"], "credentials_rejected")
        self.assertFalse(event["retryable"])

    def test_credentials_rejection_after_readiness_emits_terminal_event(self):
        class RefreshRejectingClient:
            calls = 0

            def refillable_bucket(self):
                self.calls += 1
                if self.calls == 1:
                    return {"left": 0.5, "max": 1}
                raise CredentialsRejected(401, "rejected")

        client = RefreshRejectingClient()
        daemon = RefillDaemon(config(), client, sleep=lambda _: None)
        daemon.cycle()

        with patch("app._emit_event") as emit_event:
            self.assertEqual(daemon.run(once=True), EXIT_CREDENTIALS_REJECTED)
        self.assertEqual(emit_event.call_args.args[0]["event"], "lifecycle")
        self.assertEqual(emit_event.call_args.args[0]["reason"], "credentials_rejected")
        self.assertFalse(emit_event.call_args.args[0]["retryable"])

    def test_temporary_503_recovers_and_worker_becomes_ready(self):
        class RecoveringClient:
            calls = 0

            def refillable_bucket(self):
                self.calls += 1
                if self.calls == 1:
                    raise ApiError(503, "Maintenance")
                return {"left": 0.5, "max": 1}

        clock = FakeClock()
        client = RecoveringClient()
        daemon_holder = {}

        def sleep(seconds):
            clock.now += seconds
            if client.calls >= 2:
                daemon_holder["daemon"].stop()

        daemon = RefillDaemon(config(), client, sleep=sleep, clock=clock)
        daemon_holder["daemon"] = daemon
        with patch("app._emit_event") as emit_event:
            self.assertEqual(daemon.run(), 0)

        events = [call.args[0] for call in emit_event.call_args_list]
        self.assertEqual(events[0]["reason"], "lidl_check_failed")
        self.assertTrue(events[0]["retryable"])
        self.assertEqual(events[1]["status"], "ready")
        self.assertEqual(events[2]["status"], "stopped")

    def test_wait_loop_does_not_sleep_after_deadline_race(self):
        class JumpingClock:
            def __init__(self):
                self.calls = 0

            def __call__(self):
                self.calls += 1
                if self.calls >= 5:
                    daemon_holder["daemon"].stop()
                    return 61
                return 0

        client = FakeClient([{"left": 0.5, "max": 1}] * 3)
        daemon_holder = {}
        sleeps = []

        def sleep(seconds):
            self.assertGreaterEqual(seconds, 0)
            sleeps.append(seconds)
            daemon_holder["daemon"].stop()

        daemon = RefillDaemon(
            config(),
            client,
            sleep=sleep,
            clock=JumpingClock(),
        )
        daemon_holder["daemon"] = daemon

        with patch("app._emit_event"), patch("app.random.uniform", return_value=1.0):
            self.assertEqual(daemon.run(), 0)
        self.assertEqual(sleeps, [])

    def test_dry_run_never_mutates(self):
        client = FakeClient([{"left": 0, "max": 1}])
        daemon = RefillDaemon(config(), client, dry_run=True, sleep=lambda _: None)
        daemon.cycle()
        self.assertEqual(client.refills, 0)


class ConfigTests(unittest.TestCase):
    def test_rejects_invalid_timing_and_numeric_configuration(self):
        invalid_settings = (
            ("poll_interval_seconds", "0"),
            ("poll_interval_seconds", "1.5"),
            ("near_empty_poll_interval_seconds", "0"),
            ("near_empty_poll_interval_seconds", "61"),
            ("activity_poll_interval_seconds", "60"),
            ("activity_pulse_duration_seconds", "0"),
            ("verification_delay_seconds", "0"),
            ("max_backoff_seconds", "0"),
            ("token_refresh_margin_seconds", "-1"),
            ("request_timeout_seconds", "0"),
            ("fast_poll_safety_seconds", "-1"),
            ("refill_threshold_gb", "nan"),
        )
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.yaml"
            for name, value in invalid_settings:
                with self.subTest(name=name, value=value):
                    cfg.write_text(
                        "username: 015551234567\npassword: secret\n"
                        f"{name}: {value}\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_config(str(cfg))

    def test_legacy_refill_cooldown_setting_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.yaml"
            cfg.write_text(
                "username: 015551234567\npassword: secret\n"
                "refill_cooldown_seconds: 300\nverification_attempts: 6\n",
                encoding="utf-8",
            )
            with self.assertLogs("lidl-autorefill", level="WARNING") as logs:
                loaded = load_config(str(cfg))
        self.assertIn("no longer imposes a local refill cooldown", "\n".join(logs.output))
        self.assertIn("Ignoring verification_attempts=6", "\n".join(logs.output))
        self.assertFalse(hasattr(loaded, "refill_cooldown_seconds"))
        self.assertEqual(loaded.verification_attempts, 6)

    def test_environment_overrides_rate_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.yaml"
            cfg.write_text(
                "username: 015551234567\npassword: secret\n"
                "fast_poll_safety_seconds: 60\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "LIDL_FAST_POLL_SAFETY_SECONDS": "180",
                    "LIDL_USAGE_RATE_SMOOTHING": "0.25",
                },
                clear=True,
            ):
                loaded = load_config(str(cfg))
            self.assertEqual(loaded.fast_poll_safety_seconds, 180)
            self.assertEqual(loaded.usage_rate_smoothing, 0.25)

    def test_uses_environment_only_when_config_is_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing.yaml")
            with patch.dict(
                os.environ,
                {
                    "LIDL_USERNAME": "015551234567",
                    "LIDL_PASSWORD": "very-secret",
                },
                clear=True,
            ):
                loaded = load_config(missing)
            self.assertEqual(loaded.username, "015551234567")
            self.assertEqual(loaded.password, "very-secret")
            self.assertEqual(loaded.refill_threshold_gb, 0.05)

    def test_missing_config_without_environment_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = str(Path(directory) / "missing.yaml")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ConfigError):
                    load_config(missing)

    def test_loads_credentials_from_environment_and_file(self):
        with tempfile.TemporaryDirectory() as directory:
            password = Path(directory) / "password"
            password.write_text("very-secret\n", encoding="utf-8")
            cfg = Path(directory) / "config.yaml"
            cfg.write_text(
                f"username_env: TEST_LIDL_USER\npassword_file: {password}\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TEST_LIDL_USER": "49123"}):
                loaded = load_config(str(cfg))
            self.assertEqual(loaded.username, "49123")
            self.assertEqual(loaded.password, "very-secret")

    def test_rejects_ambiguous_secret_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.yaml"
            cfg.write_text(
                "username: one\nusername_env: TWO\npassword: secret\n",
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(str(cfg))


class ResponseClassificationTests(unittest.TestCase):
    def test_recognizes_known_generic_refill_500(self):
        body = {"errors": [{"message": KNOWN_REFILL_ERROR_TEXT + " (weitere Hinweise)"}]}
        self.assertTrue(_is_known_refill_response(500, body))

    def test_does_not_hide_other_server_errors(self):
        body = {"errors": [{"message": "A different backend error"}]}
        self.assertFalse(_is_known_refill_response(500, body))
        self.assertFalse(_is_known_refill_response(400, {
            "errors": [{"message": KNOWN_REFILL_ERROR_TEXT}]
        }))


if __name__ == "__main__":
    unittest.main()
