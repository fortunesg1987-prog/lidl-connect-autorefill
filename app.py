#!/usr/bin/env python3
"""Automatic Lidl Connect 1 GB refill daemon."""

from __future__ import annotations

import argparse
import html
import json
import logging
import math
import os
import random
import re
import signal
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

API_BASE = "https://api.lidl-connect.de/api"
REFILL_OPTION_ID = "CCS_92061"
KNOWN_REFILL_ERROR_TEXT = (
    "Ein Fehler ist aufgetreten. Bitte wende dich unter Angabe des Fehlers "
    "an die LIDL Connect Kundenbetreuung unter der Rufnummer 0172 222 20 22"
)
LOG = logging.getLogger("lidl-autorefill")
ENV_CONFIG_OVERRIDES = {
    "LIDL_FAST_POLL_SAFETY_SECONDS": "fast_poll_safety_seconds",
    "LIDL_USAGE_RATE_SMOOTHING": "usage_rate_smoothing",
}
EVENT_PREFIX = "LIDL_AUTOFILL_EVENT "
EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_CREDENTIALS_REJECTED = 20
EXIT_CHECK_FAILED = 21

CONSUMPTIONS_QUERY = """query consumptions {
  consumptions {
    consumptionsForUnit {
      type left max
    }
  }
}"""

REFILL_MUTATION = """mutation bookTariffOptionsDirect(
  $bookTariffoptionsDirectInput: BookTariffoptionsDirectInput!
) {
  bookTariffoptionsDirect(
    bookTariffoptionsDirectInput: $bookTariffoptionsDirectInput
  ) {
    success
  }
}"""


class ConfigError(ValueError):
    pass


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str):
        message = (
            "Lidl Connect service unavailable (HTTP 503)"
            if status == 503
            else f"API returned HTTP {status}"
        )
        super().__init__(message)
        self.status = status
        self.body = body


class CredentialsRejected(ApiError):
    """The provider rejected the credentials or requires account action."""


def _validated_quota_values(
    bucket: dict[str, Any], status: int = 200
) -> tuple[float, float]:
    if not isinstance(bucket, dict):
        raise ApiError(status, "REFILLABLE_DATA bucket was not an object")
    raw_left = bucket.get("left")
    raw_maximum = bucket.get("max")
    if isinstance(raw_left, bool) or isinstance(raw_maximum, bool):
        raise ApiError(status, "REFILLABLE_DATA quota values were invalid")
    try:
        left = float(raw_left)
        maximum = float(raw_maximum)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ApiError(status, "REFILLABLE_DATA quota values were invalid") from exc
    if not math.isfinite(left) or not math.isfinite(maximum) or maximum <= 0:
        raise ApiError(status, "REFILLABLE_DATA quota values were not finite and valid")
    return left, maximum


@dataclass(frozen=True)
class Config:
    username: str
    password: str
    poll_interval_seconds: int = 60
    near_empty_poll_interval_seconds: int = 30
    near_empty_threshold_gb: float = 0.10
    refill_threshold_gb: float = 0.05
    fast_poll_safety_seconds: int = 60
    usage_rate_smoothing: float = 0.5
    activity_poll_interval_seconds: int = 10
    activity_pulse_duration_seconds: int = 120
    verification_delay_seconds: int = 10
    verification_attempts: int = 1
    # Legacy config key retained for compatibility; refill requests are not
    # gated by a local cooldown anymore.
    refill_cooldown_seconds: int = 300
    max_backoff_seconds: int = 1800
    token_refresh_margin_seconds: int = 120
    request_timeout_seconds: int = 30


def _secret(raw: dict[str, Any], name: str) -> str:
    direct = raw.get(name)
    env_name = raw.get(f"{name}_env")
    file_name = raw.get(f"{name}_file")
    choices = [direct is not None, env_name is not None, file_name is not None]
    if sum(choices) != 1:
        raise ConfigError(
            f"Set exactly one of {name}, {name}_env, or {name}_file"
        )
    if direct is not None:
        value = str(direct)
    elif env_name is not None:
        value = os.environ.get(str(env_name), "")
    else:
        try:
            value = Path(str(file_name)).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"Could not read {name}_file") from exc
    if not value:
        raise ConfigError(f"{name} is empty")
    return value


def load_config(path: str) -> Config:
    try:
        raw = _parse_flat_yaml(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if os.environ.get("LIDL_USERNAME") and os.environ.get("LIDL_PASSWORD"):
            LOG.info(
                "No configuration file found; using LIDL_USERNAME and "
                "LIDL_PASSWORD with default settings"
            )
            raw = {
                "username_env": "LIDL_USERNAME",
                "password_env": "LIDL_PASSWORD",
            }
        else:
            raise ConfigError(
                "Configuration file is missing; either mount config.yaml or "
                "set both LIDL_USERNAME and LIDL_PASSWORD"
            ) from exc
    except OSError as exc:
        raise ConfigError(f"Could not load configuration: {exc}") from exc

    for env_name, config_name in ENV_CONFIG_OVERRIDES.items():
        if env_name in os.environ:
            raw[config_name] = _parse_scalar(os.environ[env_name])

    fields = {
        key: raw[key]
        for key in Config.__dataclass_fields__
        if key not in {"username", "password"} and key in raw
    }
    try:
        config = Config(
            username=_secret(raw, "username"),
            password=_secret(raw, "password"),
            **fields,
        )
    except TypeError as exc:
        raise ConfigError(f"Invalid configuration value: {exc}") from exc

    if "refill_cooldown_seconds" in raw:
        LOG.warning(
            "Ignoring refill_cooldown_seconds: the worker no longer imposes "
            "a local refill cooldown"
        )
    if config.verification_attempts != 1:
        LOG.warning(
            "Ignoring verification_attempts=%s; refill results are checked "
            "once before returning to fast polling",
            config.verification_attempts,
        )

    integer_settings = (
        "poll_interval_seconds",
        "near_empty_poll_interval_seconds",
        "fast_poll_safety_seconds",
        "activity_poll_interval_seconds",
        "activity_pulse_duration_seconds",
        "verification_delay_seconds",
        "verification_attempts",
        "refill_cooldown_seconds",
        "max_backoff_seconds",
        "token_refresh_margin_seconds",
        "request_timeout_seconds",
    )
    for name in integer_settings:
        value = getattr(config, name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{name} must be an integer")

    numeric_settings = (
        "refill_threshold_gb",
        "near_empty_threshold_gb",
        "usage_rate_smoothing",
    )
    for name in numeric_settings:
        value = getattr(config, name)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            raise ConfigError(f"{name} must be a finite number")

    if config.poll_interval_seconds < 1:
        raise ConfigError("poll_interval_seconds must be positive")
    if config.near_empty_poll_interval_seconds < 1:
        raise ConfigError("near_empty_poll_interval_seconds must be positive")
    if config.near_empty_poll_interval_seconds > config.poll_interval_seconds:
        raise ConfigError(
            "near_empty_poll_interval_seconds must not exceed poll_interval_seconds"
        )
    if config.refill_threshold_gb < 0:
        raise ConfigError("refill_threshold_gb cannot be negative")
    if config.near_empty_threshold_gb < config.refill_threshold_gb:
        raise ConfigError(
            "near_empty_threshold_gb must be >= refill_threshold_gb"
        )
    if config.verification_delay_seconds < 1:
        raise ConfigError("verification_delay_seconds must be positive")
    if config.activity_poll_interval_seconds < 1:
        raise ConfigError("activity_poll_interval_seconds must be positive")
    if config.activity_poll_interval_seconds >= config.poll_interval_seconds:
        raise ConfigError(
            "activity_poll_interval_seconds must be less than poll_interval_seconds"
        )
    if config.activity_pulse_duration_seconds < 1:
        raise ConfigError("activity_pulse_duration_seconds must be positive")
    if config.fast_poll_safety_seconds < 0:
        raise ConfigError("fast_poll_safety_seconds cannot be negative")
    if config.max_backoff_seconds < 1:
        raise ConfigError("max_backoff_seconds must be positive")
    if config.token_refresh_margin_seconds < 0:
        raise ConfigError("token_refresh_margin_seconds cannot be negative")
    if config.request_timeout_seconds < 1:
        raise ConfigError("request_timeout_seconds must be positive")
    if not 0 < config.usage_rate_smoothing <= 1:
        raise ConfigError("usage_rate_smoothing must be greater than 0 and at most 1")
    return config


def _parse_flat_yaml(text: str) -> dict[str, Any]:
    """Parse the intentionally flat, scalar-only configuration format."""
    result: dict[str, Any] = {}
    for line_number, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ConfigError(f"Invalid configuration at line {line_number}")
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if not key or not value:
            raise ConfigError(f"Invalid configuration at line {line_number}")
        if value[:1] in {"'", '"'}:
            if len(value) < 2 or value[-1] != value[0]:
                raise ConfigError(f"Unclosed quote at line {line_number}")
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        parsed = _parse_scalar(value)
        if key in result:
            raise ConfigError(f"Duplicate key {key!r} at line {line_number}")
        result[key] = parsed
    return result


def _parse_scalar(value: str) -> Any:
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if len(value) > 1 and value.startswith("0") and value.isdigit():
        # Preserve national phone numbers such as 015551234567.
        return value
    try:
        return float(value) if any(c in value for c in ".eE") else int(value)
    except ValueError:
        return value


class LidlClient:
    def __init__(self, config: Config):
        self.config = config
        self.token: str | None = None
        self.token_valid_until = 0.0
        self.ssl_context = ssl.create_default_context()

    def _post(
        self, path: str, payload: dict[str, Any], authenticated: bool = True
    ) -> tuple[int, dict[str, Any]]:
        if path not in {"/token", "/graphql"}:
            raise ValueError("Lidl API path is not in the worker allowlist")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": (
                "lidl-connect-autorefill/1.0 "
                "(+https://lidl-connect-autorefill.de)"
            ),
        }
        if authenticated:
            self.ensure_token()
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            f"{API_BASE}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=self.config.request_timeout_seconds,
                context=self.ssl_context,
            ) as response:
                body = response.read().decode("utf-8")
                content_type = response.headers.get("Content-Type", "unknown")
                return response.status, _parse_api_response(
                    response.status, path, content_type, body
                )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            content_type = exc.headers.get("Content-Type", "unknown")
            return exc.code, _parse_api_response(
                exc.code, path, content_type, body
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ApiError(0, str(exc)) from exc


    def login(self) -> None:
        status, body = self._post(
            "/token",
            {
                "grant_type": "password",
                "client_id": "lidl",
                "client_secret": "lidl",
                "username": self.config.username,
                "password": self.config.password,
                "captcha_code": "",
                "captcha_token": None,
            },
            authenticated=False,
        )
        if not isinstance(body, dict):
            raise ApiError(
                status,
                "Lidl Connect token endpoint returned a non-object response",
            )
        token = body.get("access_token")
        if status != 200 or not isinstance(token, str):
            if status in {400, 401, 403}:
                raise CredentialsRejected(
                    status, "Lidl Connect rejected authentication"
                )
            raise ApiError(status, _safe_error(body))
        expires_in = int(body.get("expires_in", 3600))
        self.token = token
        self.token_valid_until = time.monotonic() + expires_in
        LOG.info("Authenticated; token valid for approximately %d minutes", expires_in // 60)

    def ensure_token(self) -> None:
        margin = self.config.token_refresh_margin_seconds
        if not self.token or time.monotonic() >= self.token_valid_until - margin:
            self.login()

    def graphql(
        self, operation_name: str, query: str, variables: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        if operation_name == "consumptions":
            expected_query = CONSUMPTIONS_QUERY
            expected_variables: dict[str, Any] = {}
        elif operation_name == "bookTariffOptionsDirect":
            expected_query = REFILL_MUTATION
            expected_variables = {
                "bookTariffoptionsDirectInput": {
                    "bookTariffoptions": [
                        {"tariffoptionId": REFILL_OPTION_ID}
                    ]
                }
            }
        else:
            raise ValueError("GraphQL operation is not in the worker allowlist")
        if query != expected_query or variables != expected_variables:
            raise ValueError("GraphQL request is not in the worker allowlist")
        status, body = self._post(
            "/graphql",
            {
                "operationName": operation_name,
                "variables": variables,
                "query": query,
            },
        )
        if status in {401, 403}:
            self.token = None
            self.ensure_token()
            status, body = self._post(
                "/graphql",
                {
                    "operationName": operation_name,
                    "variables": variables,
                    "query": query,
                },
            )
        return status, body

    def refillable_bucket(self) -> dict[str, Any]:
        status, body = self.graphql("consumptions", CONSUMPTIONS_QUERY, {})
        if status != 200 or body.get("errors"):
            raise ApiError(status, _safe_error(body))
        try:
            buckets = body["data"]["consumptions"]["consumptionsForUnit"]
            bucket = next(
                bucket for bucket in buckets if bucket["type"] == "REFILLABLE_DATA"
            )
        except (KeyError, TypeError, StopIteration) as exc:
            raise ApiError(status, "REFILLABLE_DATA bucket was not present") from exc
        _validated_quota_values(bucket, status)
        return bucket

    def request_refill(self) -> tuple[int, dict[str, Any]]:
        return self.graphql(
            "bookTariffOptionsDirect",
            REFILL_MUTATION,
            {
                "bookTariffoptionsDirectInput": {
                    "bookTariffoptions": [{"tariffoptionId": REFILL_OPTION_ID}]
                }
            },
        )


def _safe_response_preview(value: str) -> str:
    """Make a short, best-effort redacted preview for temporary diagnostics."""
    preview = re.sub(
        r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", value
    )
    preview = re.sub(r"(?s)<[^>]+>", " ", preview)
    preview = html.unescape(preview)
    preview = re.sub(r"\s+", " ", preview).strip()
    preview = re.sub(
        r"(?i)([\"']?\b(?:password|passwort|token|access[_ -]?token|authorization|cookie|secret)\b[\"']?\s*[:=]\s*[\"']?)[^\s,;<>\"']+",
        r"\1[redacted]",
        preview,
    )
    preview = re.sub(
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", preview
    )
    preview = re.sub(
        r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        "[email]",
        preview,
    )
    preview = re.sub(
        r"(?<!\w)(?:\+?49|0)(?:[\s()./-]*\d){7,14}(?!\w)",
        "[phone]",
        preview,
    )
    preview = re.sub(r"\b[A-Za-z0-9_-]{40,}\b", "[long-value]", preview)
    return preview[:400]


def _parse_api_response(
    status: int, path: str, content_type: str, raw_body: str
) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        response_type = "non-JSON"
        preview_source = raw_body
    else:
        if isinstance(parsed, dict):
            return parsed
        response_type = type(parsed).__name__
        preview_source = parsed if isinstance(parsed, str) else raw_body

    LOG.warning(
        "Lidl API returned a %s response body (HTTP %d, endpoint=%s, "
        "content-type=%r, length=%d chars)",
        response_type,
        status,
        path,
        content_type,
        len(raw_body),
    )
    if LOG.isEnabledFor(logging.DEBUG):
        LOG.debug(
            "Sanitized Lidl response preview: %r",
            _safe_response_preview(preview_source),
        )
    return {"raw_error": f"{response_type} response body"}


def _safe_error(body: Any) -> str:
    """Return useful error metadata without dumping secrets or personal data."""
    if not isinstance(body, dict):
        return "unparseable response"
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0] if isinstance(errors[0], dict) else {}
        extensions = first.get("extensions", {})
        if isinstance(extensions, dict):
            code = extensions.get("magma_code")
            process = extensions.get("process")
            if code is not None or process is not None:
                return f"backend error (code={code}, process={process})"
            return "backend error without metadata"
    return "unexpected API response"


def _is_known_refill_response(status: int, body: Any) -> bool:
    """Recognize Lidl's repeatable generic 500 response after refill requests."""
    if status != 500 or not isinstance(body, dict):
        return False
    errors = body.get("errors")
    if not isinstance(errors, list):
        return False
    return any(
        isinstance(error, dict)
        and isinstance(error.get("message"), str)
        and error["message"].startswith(KNOWN_REFILL_ERROR_TEXT)
        for error in errors
    )


def _emit_event(event: dict[str, Any]) -> None:
    """Write the stable, machine-readable integration event to stdout."""
    versioned = {"schema_version": 1, **event}
    print(
        EVENT_PREFIX + json.dumps(versioned, separators=(",", ":")),
        flush=True,
    )


def _readiness_event(
    status: str,
    *,
    reason: str | None = None,
    retryable: bool | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "event": "readiness",
        "status": status,
    }
    if status == "ready":
        event.update(authenticated=True, quota_read=True)
    if reason is not None:
        event["reason"] = reason
    if retryable is not None:
        event["retryable"] = retryable
    return event


def check_readiness(client: LidlClient) -> None:
    """Authenticate and fetch the refillable quota without requesting a refill."""
    bucket = client.refillable_bucket()
    _validated_quota_values(bucket)


class RefillDaemon:
    def __init__(
        self,
        config: Config,
        client: LidlClient,
        *,
        dry_run: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.client = client
        self.dry_run = dry_run
        self.sleep = sleep
        self.clock = clock
        self.stopping = False
        self.stop_reason = "requested_stop"
        self.failures = 0
        self.last_cycle_failed = False
        self.last_usage_observation: tuple[float, float] | None = None
        self.usage_rate_gb_per_second: float | None = None
        self.activity_pulse_until = 0.0
        self.refill_needed_since: float | None = None
        self.last_refill_needed_observation_at: float | None = None
        self.refill_needed_observations = 0
        self.readiness_status: str | None = None
        self.has_been_ready = False

    def stop(self, *_: Any) -> None:
        self.stopping = True

    def _observe_usage(self, left: float) -> None:
        now = self.clock()
        previous = self.last_usage_observation
        self.last_usage_observation = (now, left)
        if previous is None:
            return
        previous_time, previous_left = previous
        elapsed = now - previous_time
        consumed = previous_left - left
        if elapsed <= 0:
            return
        if consumed < 0:
            # A refill or backend correction started a new bucket.
            pulse_was_active = now < self.activity_pulse_until
            self.usage_rate_gb_per_second = None
            if pulse_was_active:
                self.activity_pulse_until = (
                    now + self.config.activity_pulse_duration_seconds
                )
                LOG.info(
                    "Refill bucket increased; usage-rate estimate reset and "
                    "activity pulse continued for %d seconds",
                    self.config.activity_pulse_duration_seconds,
                )
            else:
                self.activity_pulse_until = 0.0
                LOG.info(
                    "Refill bucket increased; usage-rate estimate and expired "
                    "activity pulse reset"
                )
            return
        if consumed > 0:
            pulse_was_active = now < self.activity_pulse_until
            self.activity_pulse_until = now + self.config.activity_pulse_duration_seconds
            if not pulse_was_active:
                LOG.info(
                    "Quota use detected; entering %d-second polling pulses for "
                    "at least %d seconds",
                    self.config.activity_poll_interval_seconds,
                    self.config.activity_pulse_duration_seconds,
                )
        instantaneous = consumed / elapsed
        alpha = self.config.usage_rate_smoothing
        if self.usage_rate_gb_per_second is None:
            self.usage_rate_gb_per_second = instantaneous
        else:
            self.usage_rate_gb_per_second = (
                alpha * instantaneous
                + (1 - alpha) * self.usage_rate_gb_per_second
            )
        rate = self.usage_rate_gb_per_second
        if rate > 0:
            mb_per_minute = rate * 60 * 1000
            if mb_per_minute < 0.05:
                self.usage_rate_gb_per_second = 0.0
                LOG.info(
                    "Usage rate: 0.0 MB/min; remaining time omitted below "
                    "reportable precision"
                )
                return
            minutes_remaining = left / rate / 60
            LOG.info(
                "Usage rate: %.1f MB/min (smoothed); estimated %.1f minutes remaining",
                mb_per_minute,
                minutes_remaining,
            )
        else:
            LOG.info(
                "Usage rate: 0.0 MB/min; remaining time omitted below "
                "reportable precision"
            )

    def _rate_adjusted_refill_threshold(self) -> float | None:
        rate = self.usage_rate_gb_per_second
        if not rate or rate <= 0:
            return None
        lookahead = (
            self.config.poll_interval_seconds
            + self.config.fast_poll_safety_seconds
        )
        return self.config.refill_threshold_gb + rate * lookahead

    def _fast_poll_threshold(self) -> float:
        refill_threshold = self._rate_adjusted_refill_threshold()
        if refill_threshold is None:
            return self.config.near_empty_threshold_gb
        return max(self.config.near_empty_threshold_gb, refill_threshold)

    def _record_refill_needed(
        self, now: float, left: float, threshold: float
    ) -> None:
        previous_observation = self.last_refill_needed_observation_at
        if self.refill_needed_since is None:
            self.refill_needed_since = now
            self.refill_needed_observations = 0
        self.refill_needed_observations += 1
        needed_for = max(0.0, now - self.refill_needed_since)
        self.last_refill_needed_observation_at = now
        if previous_observation is None:
            LOG.warning(
                "Refill needed: %.3f GB left is at or below the current "
                "%.3f GB refill threshold; first observation",
                left,
                threshold,
            )
            return
        LOG.warning(
            "Refill still needed: quota remains below the current refill "
            "threshold after %.1f seconds; %.1f seconds since last low-quota "
            "observation",
            needed_for,
            now - previous_observation,
        )

    def _finish_refill_needed(self, now: float, outcome: str) -> None:
        if self.refill_needed_since is None:
            return
        needed_for = max(0.0, now - self.refill_needed_since)
        LOG.info(
            "Refill-needed period lasted %.1f seconds across %d low-quota "
            "observations; %s",
            needed_for,
            self.refill_needed_observations,
            outcome,
        )
        self.refill_needed_since = None
        self.last_refill_needed_observation_at = None
        self.refill_needed_observations = 0

    def cycle(self) -> float:
        self.last_cycle_failed = False
        before = self.client.refillable_bucket()
        left, maximum = _validated_quota_values(before)
        LOG.info("Refill bucket: %.3f GB left of %.3f GB", left, maximum)
        self._observe_usage(left)
        if self.readiness_status != "ready":
            _emit_event(_readiness_event("ready"))
            self.readiness_status = "ready"
            self.has_been_ready = True

        rate_adjusted_refill_threshold = self._rate_adjusted_refill_threshold()
        refill_trigger_threshold = self.config.refill_threshold_gb
        if rate_adjusted_refill_threshold is not None:
            refill_trigger_threshold = max(
                refill_trigger_threshold,
                rate_adjusted_refill_threshold,
            )

        if left > refill_trigger_threshold:
            self._finish_refill_needed(
                self.clock(), "rate-adjusted refill trigger no longer applies"
            )
            self.failures = 0
            fast_poll_threshold = self._fast_poll_threshold()
            if left <= fast_poll_threshold:
                if fast_poll_threshold > self.config.near_empty_threshold_gb:
                    LOG.info(
                        "Fast polling active: %.3f GB left is within the "
                        "rate-adjusted %.3f GB threshold",
                        left,
                        fast_poll_threshold,
                    )
                else:
                    LOG.info(
                        "Fast polling active: %.3f GB left is within the "
                        "fixed near-empty threshold of %.3f GB",
                        left,
                        fast_poll_threshold,
                    )
                if (
                    self.clock() < self.activity_pulse_until
                    or fast_poll_threshold > self.config.near_empty_threshold_gb
                ):
                    return min(
                        self.config.near_empty_poll_interval_seconds,
                        self.config.activity_poll_interval_seconds,
                    )
                return self.config.near_empty_poll_interval_seconds
            if self.clock() < self.activity_pulse_until:
                return self.config.activity_poll_interval_seconds
            return (
                self.config.near_empty_poll_interval_seconds
                if left <= self.config.near_empty_threshold_gb
                else self.config.poll_interval_seconds
            )

        now = self.clock()
        self._record_refill_needed(now, left, refill_trigger_threshold)

        if self.dry_run:
            LOG.warning("Dry run: refill would be requested now")
            return self.config.near_empty_poll_interval_seconds

        needed_for = max(0.0, now - self.refill_needed_since)
        if refill_trigger_threshold > self.config.refill_threshold_gb:
            LOG.warning(
                "Bucket is within the rate-adjusted refill threshold "
                "(%.3f GB <= %.3f GB); requesting a 1 GB refill after "
                "%.1f seconds in the refill-needed state",
                left,
                refill_trigger_threshold,
                needed_for,
            )
        else:
            LOG.warning(
                "Bucket is below the refill threshold; requesting a 1 GB refill "
                "after %.1f seconds in the refill-needed state",
                needed_for,
            )
        try:
            status, body = self.client.request_refill()
        except CredentialsRejected:
            raise
        except ApiError as exc:
            # A dropped response does not tell us whether Lidl accepted the
            # mutation. Check the quota before considering another attempt.
            status, body = exc.status, {}
            LOG.warning(
                "Refill request did not return a response (HTTP %d); "
                "verifying actual quota",
                status,
            )
        if _is_known_refill_response(status, body):
            LOG.warning(
                "Lidl returned the known generic HTTP 500 customer-service "
                "response after the refill request; this response does not "
                "establish failure, so quota verification continues"
            )
        elif status != 200 or body.get("errors"):
            LOG.warning(
                "Refill endpoint reported HTTP %d (%s); verifying actual quota",
                status,
                _safe_error(body),
            )
        self.sleep(self.config.verification_delay_seconds)
        try:
            after = self.client.refillable_bucket()
            new_left, _ = _validated_quota_values(after)
        except CredentialsRejected:
            raise
        except (ApiError, KeyError, TypeError, ValueError) as exc:
            LOG.warning("Immediate refill verification failed: %s", exc)
            new_left = left
        if new_left > left:
            LOG.info(
                "Quota increase observed after refill attempt: %.3f GB; "
                "worker cannot attribute its source",
                new_left,
            )
            now = self.clock()
            self.last_usage_observation = (now, new_left)
            self.usage_rate_gb_per_second = None
            self.activity_pulse_until = max(
                self.activity_pulse_until,
                now + self.config.activity_pulse_duration_seconds,
            )
            self._finish_refill_needed(now, "quota increased after a refill attempt")
            LOG.info(
                "Reset quota baseline and continued fast polling for %d seconds "
                "after refill",
                self.config.activity_pulse_duration_seconds,
            )
            self.failures = 0
            return self.config.activity_poll_interval_seconds

        self.failures += 1
        self.last_cycle_failed = True
        LOG.error(
            "No quota increase observed after refill attempt; checking again "
            "and retrying if still needed in approximately %d seconds",
            self.config.activity_poll_interval_seconds,
        )
        return min(
            self.config.activity_poll_interval_seconds,
            self.config.near_empty_poll_interval_seconds,
        )

    def run(self, once: bool = False) -> int:
        while not self.stopping:
            cycle_failed = False
            try:
                delay = self.cycle()
                cycle_failed = self.last_cycle_failed
            except CredentialsRejected:
                LOG.error("Lidl Connect rejected authentication; stopping worker")
                if self.has_been_ready:
                    _emit_event({
                        "event": "lifecycle",
                        "status": "stopped",
                        "reason": "credentials_rejected",
                        "retryable": False,
                    })
                else:
                    _emit_event(_readiness_event(
                        "failed",
                        reason="credentials_rejected",
                        retryable=False,
                    ))
                    self.readiness_status = "failed"
                return EXIT_CREDENTIALS_REJECTED
            except (ApiError, KeyError, TypeError, ValueError) as exc:
                self.failures += 1
                cycle_failed = True
                if not self.has_been_ready and self.readiness_status != "failed":
                    _emit_event(_readiness_event(
                        "failed",
                        reason="lidl_check_failed",
                        retryable=True,
                    ))
                    self.readiness_status = "failed"
                delay = min(
                    self.config.max_backoff_seconds,
                    30 * (2 ** min(self.failures - 1, 6)),
                )
                LOG.error("Check failed: %s; retrying in approximately %d seconds", exc, delay)
            if once:
                return EXIT_CHECK_FAILED if cycle_failed else EXIT_OK
            jittered = delay * random.uniform(0.9, 1.1)
            end = self.clock() + jittered
            while not self.stopping:
                remaining = end - self.clock()
                if remaining <= 0:
                    break
                self.sleep(min(1.0, remaining))
        _emit_event({
            "event": "lifecycle",
            "status": "stopped",
            "reason": self.stop_reason,
            "retryable": False,
        })
        return EXIT_OK


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/config/config.yaml")
    parser.add_argument("--once", action="store_true", help="perform one check and exit")
    parser.add_argument("--dry-run", action="store_true", help="never request a refill")
    parser.add_argument(
        "--check",
        action="store_true",
        help="authenticate and read the refillable quota without requesting a refill",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        LOG.error("%s", exc)
        _emit_event(_readiness_event(
            "failed",
            reason="invalid_configuration",
            retryable=False,
        ))
        return EXIT_CONFIG_ERROR
    client = LidlClient(config)
    if args.check:
        try:
            check_readiness(client)
        except CredentialsRejected:
            _emit_event(_readiness_event(
                "failed",
                reason="credentials_rejected",
                retryable=False,
            ))
            return EXIT_CREDENTIALS_REJECTED
        except (ApiError, KeyError, TypeError, ValueError):
            _emit_event(_readiness_event(
                "failed",
                reason="lidl_check_failed",
                retryable=True,
            ))
            return EXIT_CHECK_FAILED
        _emit_event(_readiness_event("ready"))
        return EXIT_OK
    daemon = RefillDaemon(config, client, dry_run=args.dry_run)
    signal.signal(signal.SIGTERM, daemon.stop)
    signal.signal(signal.SIGINT, daemon.stop)
    return daemon.run(once=args.once)


if __name__ == "__main__":
    sys.exit(main())
