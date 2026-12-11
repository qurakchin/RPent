# Copyright 2026 The RPent Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for structured Codex error classification in codex_errors.py."""

from __future__ import annotations

from enum import Enum
from types import SimpleNamespace
from typing import Any

import openai_codex
import pytest

from rpent.planner.stateless.codex_errors import (
    _NON_RETRYABLE_CODEX_CODES,
    _TRANSIENT_CODEX_CODES,
    CodexErrorClassification,
    classify_codex_error,
    classify_codex_failure,
    is_capacity_error,
)

NON_RETRYABLE_CODES: tuple[str, ...] = (
    "contextwindowexceeded",
    "sessionbudgetexceeded",
    "usagelimitexceeded",
    "apikeyspendlimitexceeded",
    "projectspendlimitexceeded",
    "organizationspendlimitexceeded",
    "modelnotfound",
    "cyberpolicy",
    "biopolicy",
    "misalignmentpolicyviolation",
    "toomanydenials",
    "unauthorized",
    "badrequest",
    "sandboxerror",
    "inferencehookdenied",
)

TRANSIENT_CODES: tuple[str, ...] = (
    "ratelimitexceeded",
    "flexunavailable",
    "serveroverloaded",
    "policycapacityunavailable",
    "internalservererror",
    "responsestreamdisconnected",
    "responsetoomanyfailedattempts",
    "httpconnectionfailed",
    "responsestreamconnectionfailed",
)


class _CodeEnum(Enum):
    RATE_LIMIT = "rate_limit_exceeded"
    UNAUTHORIZED = "Unauthorized"


class _FakeModelPayload:
    """Mimic a Pydantic model with ``model_fields`` for ``_collect_codex_info``."""

    model_fields = {"httpStatusCode": object(), "rateLimitExceeded": object()}

    def __init__(
        self,
        *,
        httpStatusCode: int | None = None,
        rateLimitExceeded: Any = None,
    ) -> None:
        self.httpStatusCode = httpStatusCode
        self.rateLimitExceeded = rateLimitExceeded


class _FakeRootWrapper:
    """Mimic a Pydantic RootModel unwrapped by ``rpent.planner.utils.sdk.unwrap``."""

    def __init__(self, root: Any) -> None:
        self.root = root


def test_codex_code_table_sizes() -> None:
    """Guard against accidental drops in the 15 non-retryable and 9 transient codes."""
    assert len(_NON_RETRYABLE_CODEX_CODES) == 15
    assert set(NON_RETRYABLE_CODES) == set(_NON_RETRYABLE_CODEX_CODES)
    assert len(_TRANSIENT_CODEX_CODES) == 9
    assert set(TRANSIENT_CODES) == set(_TRANSIENT_CODEX_CODES)


@pytest.mark.parametrize("code", NON_RETRYABLE_CODES)
def test_all_15_non_retryable_codex_codes(code: str) -> None:
    """Every non-retryable Codex error code classifies as non_retryable."""
    payload = {"codex_error_info": code}
    assert classify_codex_error(payload) == ("non_retryable", False)

    result = classify_codex_failure(payload, retry_count=2)
    assert result == CodexErrorClassification(
        kind="non_retryable",
        is_capacity=False,
        retryable=False,
        retry_kind=None,
    )


@pytest.mark.parametrize("code", TRANSIENT_CODES)
def test_all_9_transient_codex_codes(code: str) -> None:
    """Every transient Codex error code classifies as transient and retryable."""
    payload = {"codex_error_info": code}
    assert classify_codex_error(payload) == ("transient", False)

    result = classify_codex_failure(payload)
    assert result == CodexErrorClassification(
        kind="transient",
        is_capacity=False,
        retryable=True,
        retry_kind="timeout_or_other",
    )


def test_nested_codex_error_info_and_camelcase_normalization() -> None:
    """Support nested codex_error_info, camelCase keys, snake_case values, and Enums."""
    # camelCase codexErrorInfo + snake_case string
    assert classify_codex_error({"codexErrorInfo": "rate_limit_exceeded"}) == (
        "transient",
        False,
    )

    # Nested dict key inside codexErrorInfo (e.g. {"httpConnectionFailed": {"httpStatusCode": 503}})
    assert classify_codex_error(
        {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 503}}}
    ) == ("transient", False)

    # Nested under "error" -> "codexErrorInfo" -> "context_window_exceeded"
    assert classify_codex_error(
        {"error": {"codexErrorInfo": {"context_window_exceeded": {"limit": 128000}}}}
    ) == ("non_retryable", False)

    # Enum values inside codex_error_info
    assert classify_codex_error({"codex_error_info": _CodeEnum.RATE_LIMIT}) == (
        "transient",
        False,
    )
    assert classify_codex_error({"codex_error_info": _CodeEnum.UNAUTHORIZED}) == (
        "non_retryable",
        False,
    )

    # Unwrapped root model + model_fields object
    wrapped = _FakeRootWrapper(
        SimpleNamespace(
            codexErrorInfo=_FakeModelPayload(
                httpStatusCode=503, rateLimitExceeded={"retryAfter": 1}
            )
        )
    )
    assert classify_codex_error(wrapped) == ("transient", False)

    # Exception carrying codexErrorInfo and httpStatusCode attributes
    exc = RuntimeError("upstream failed")
    exc.codexErrorInfo = "organization_spend_limit_exceeded"  # type: ignore[attr-defined]
    assert classify_codex_error(exc) == ("non_retryable", False)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 451])
@pytest.mark.parametrize(
    "key", ["http_status_code", "httpStatusCode", "status_code", "statusCode"]
)
def test_http_4xx_non_retryable_statuses(status: int, key: str) -> None:
    """4xx statuses other than 408 and 429 are classified as non_retryable."""
    assert classify_codex_error({key: status}) == ("non_retryable", False)
    assert classify_codex_error({"codex_error_info": {key: status}}) == (
        "non_retryable",
        False,
    )


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
@pytest.mark.parametrize(
    "key", ["http_status_code", "httpStatusCode", "status_code", "statusCode"]
)
def test_http_408_429_5xx_transient_statuses(status: int, key: str) -> None:
    """408, 429, and 5xx statuses are classified as transient."""
    assert classify_codex_error({key: status}) == ("transient", False)
    assert classify_codex_error({"codexErrorInfo": {key: status}}) == (
        "transient",
        False,
    )


def test_non_retryable_takes_precedence_over_transient_and_capacity() -> None:
    """Permanent 4xx or non-retryable codes override transient/capacity hints."""
    mixed_status = {
        "codex_error_info": "ratelimitexceeded",
        "http_status_code": 401,
        "message": "Server at capacity, try again",
    }
    assert classify_codex_error(mixed_status) == ("non_retryable", False)
    assert is_capacity_error(mixed_status) is False

    mixed_code = {
        "codex_error_info": "bad_request",
        "httpStatusCode": 503,
        "message": "at capacity",
    }
    assert classify_codex_error(mixed_code) == ("non_retryable", False)
    assert classify_codex_failure(mixed_code, retry_count=3).retryable is False


def test_capacity_pattern_detection_and_fast_retry_kind() -> None:
    """Capacity error text triggers is_capacity=True and capacity_fast_retry."""
    payload = {
        "message": "The selected model is currently AT CAPACITY. Please retry.",
        "will_retry": True,
    }
    assert is_capacity_error(payload) is True
    assert classify_codex_error(payload) == ("transient", True)

    classification = classify_codex_failure(payload)
    assert classification == CodexErrorClassification(
        kind="transient",
        is_capacity=True,
        retryable=True,
        retry_kind="capacity_fast_retry",
    )

    # Nested additionalDetails text also triggers capacity detection.
    nested = {"error": {"additionalDetails": "Upstream pool at capacity"}}
    assert is_capacity_error(nested) is True
    assert classify_codex_failure(nested).retry_kind == "capacity_fast_retry"


def test_exception_types_and_text_patterns() -> None:
    """Transport/network exceptions and known text patterns classify accurately."""
    for exc in (
        openai_codex.TransportClosedError("eof"),
        ConnectionResetError("reset"),
        TimeoutError("timed out"),
        BrokenPipeError("broken"),
        EOFError("unexpected eof"),
    ):
        assert classify_codex_error(exc) == ("transient", False)

    assert classify_codex_error("Invalid API key provided") == ("non_retryable", False)
    assert classify_codex_error("Codex post-accept interrupt timed out after 15s") == (
        "non_retryable",
        False,
    )
    assert classify_codex_error("Codex turn ended with unexpected status 'weird'") == (
        "non_retryable",
        False,
    )
    assert classify_codex_error("502 bad gateway from upstream") == (
        "transient",
        False,
    )


def test_unknown_error_retry_count_behavior() -> None:
    """Unknown errors are non-retryable at retry_count=0 but retryable if retried."""
    assert classify_codex_error("some unrecognized failure") == ("unknown", False)

    no_retries = classify_codex_failure("some unrecognized failure", retry_count=0)
    assert no_retries == CodexErrorClassification(
        kind="unknown",
        is_capacity=False,
        retryable=False,
        retry_kind=None,
    )

    with_retries = classify_codex_failure("some unrecognized failure", retry_count=1)
    assert with_retries == CodexErrorClassification(
        kind="unknown",
        is_capacity=False,
        retryable=True,
        retry_kind="timeout_or_other",
    )


@pytest.mark.parametrize(
    "text",
    [
        "401",
        "403",
        "HTTP 401",
        "HTTP status 403",
        "status code: 403",
        "unexpected status 401",
        "403 Forbidden",
        "401 Unauthorized",
    ],
)
def test_plain_text_non_retryable_http_status_regex(text: str) -> None:
    """Plain-text HTTP 401/403 messages classify as non_retryable."""
    assert classify_codex_error(text) == ("non_retryable", False)
    assert classify_codex_failure(text, retry_count=2).retryable is False


@pytest.mark.parametrize(
    "text",
    [
        "408",
        "429",
        "500",
        "502",
        "503",
        "504",
        "HTTP 503",
        "status_code=429",
        "status code: 504",
        "503 Service Unavailable",
        "429 Too Many Requests",
    ],
)
def test_plain_text_transient_http_status_regex(text: str) -> None:
    """Plain-text HTTP 408/429/5xx messages classify as transient."""
    assert classify_codex_error(text) == ("transient", False)
    assert classify_codex_failure(text).retryable is True


def test_exception_response_status_code_extraction() -> None:
    """httpx/requests-style exceptions carrying exc.response.status_code are classified."""

    class _WrappedHttpError(RuntimeError):
        def __init__(self, msg: str, status_code: int) -> None:
            super().__init__(msg)
            self.response = SimpleNamespace(status_code=status_code)

    assert classify_codex_error(_WrappedHttpError("request failed", 403)) == (
        "non_retryable",
        False,
    )
    assert classify_codex_error(_WrappedHttpError("request failed", 401)) == (
        "non_retryable",
        False,
    )
    assert classify_codex_error(_WrappedHttpError("request failed", 503)) == (
        "transient",
        False,
    )
    assert classify_codex_error(_WrappedHttpError("request failed", 429)) == (
        "transient",
        False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Request unauthorized for workspace",
        "403 access forbidden by policy",
        "Monthly quota exceeded for account",
        "Account usage limit exceeded",
        "You have hit your usage limit for today",
        "Organization spend limit exceeded",
        "error: usage_limit_exceeded for workspace",
        "api_key_spend_limit_exceeded",
        "session_budget_exceeded while running turn",
        "authentication_failed: bad token",
    ],
)
def test_non_retryable_text_tokens(text: str) -> None:
    """Quota, usage/spend limit, unauthorized, and forbidden texts are non_retryable."""
    assert classify_codex_error(text) == ("non_retryable", False)
    assert classify_codex_failure(text, retry_count=3).retryable is False
