from __future__ import annotations

import inspect
import re
from collections import Counter
from typing import NoReturn
from unittest.mock import MagicMock

import pytest

from timeout_sampler import ExceptionsDict, TimeoutExpiredError, TimeoutSampler, retry


class TestTimeoutSampler:
    @staticmethod
    def _raise_exception(runtime_exception):
        if runtime_exception:
            raise runtime_exception

    def _trigger_func_exception_during_iter(self, exceptions_dict, runtime_exception):
        for _ in TimeoutSampler(
            wait_timeout=1,
            sleep=1,
            func=self._raise_exception,
            exceptions_dict=exceptions_dict,
            print_log=False,
            runtime_exception=runtime_exception,
        ):
            continue

    @pytest.mark.parametrize(
        "test_params",
        [
            pytest.param(
                {
                    "init_exceptions_dict": {
                        KeyError: [],
                    },
                    "runtime_exception": ValueError(),
                },
                id="init_keyerror_raise_valueerror_with_no_msg",
            ),
            pytest.param(
                {
                    "init_exceptions_dict": {},
                    "runtime_exception": ValueError(),
                },
                id="init_any_exception_raise_valueerror_with_no_msg",
            ),
            pytest.param(
                {
                    "init_exceptions_dict": {
                        ValueError: ["allowed exception text"],
                    },
                    "runtime_exception": ValueError("test"),
                },
                id="init_valueerror_with_msg_raise_valueerror_with_invalid_msg",
            ),
            pytest.param(
                {
                    "init_exceptions_dict": {
                        KeyError: ["allowed exception text"],
                        IndexError: ["allowed exception text"],
                        ValueError: ["allowed exception text"],
                    },
                    "runtime_exception": IndexError("test"),
                },
                id="init_multi_exceptions_raise_allowed_with_invalid_msg",
            ),
        ],
    )
    def test_timeout_sampler_raises(self, test_params):
        with pytest.raises(TimeoutExpiredError):
            self._trigger_func_exception_during_iter(
                exceptions_dict=test_params.get("init_exceptions_dict"),
                runtime_exception=test_params.get("runtime_exception"),
            )

    @pytest.mark.parametrize(
        "test_params, expected",
        [
            pytest.param(
                {},
                {
                    "exception_log_regex": "^.*\nLast exception: N/A",
                },
                id="noargs_timeout_only",
            ),
            pytest.param(
                {
                    "runtime_exception": Exception(),
                },
                {
                    "exception_log_regex": "^.*\nLast exception: Exception:",
                },
                id="noargs_raise_exception_with_no_msg",
            ),
            pytest.param(
                {
                    "runtime_exception": ValueError(),
                },
                {
                    "exception_log_regex": "^.*\nLast exception: ValueError:",
                },
                id="noargs_raise_valueerror_with_no_msg",
            ),
            pytest.param(
                {
                    "init_exceptions_dict": {
                        ValueError: ["test"],
                    },
                    "runtime_exception": ValueError("test"),
                },
                {
                    "exception_log_regex": "^.*\nLast exception: ValueError: test",
                },
                id="init_valueerror_with_msg_raise_valueerror_with_allowed_msg",
            ),
            pytest.param(
                {
                    "init_exceptions_dict": {
                        KeyError: ["allowed exception text"],
                        IndexError: ["allowed exception text"],
                        ValueError: ["allowed exception text"],
                    },
                    "runtime_exception": IndexError("my allowed exception text"),
                },
                {
                    "exception_log_regex": ("^.*\nLast exception: IndexError: my allowed exception text"),
                },
                id="init_multi_exceptions_raise_allowed_with_allowed_msg",
            ),
        ],
    )
    def test_timeout_sampler_raises_timeout(self, test_params, expected):
        exception_match = None
        exception_log = None
        try:
            self._trigger_func_exception_during_iter(
                exceptions_dict=test_params.get("init_exceptions_dict"),
                runtime_exception=test_params.get("runtime_exception"),
            )
        except TimeoutExpiredError as exp:
            exception_log = str(exp)
            exception_match = re.compile(pattern=expected["exception_log_regex"], flags=re.DOTALL).match(
                string=exception_log
            )

        assert exception_match, f"Expected Regex: {expected['exception_log_regex']!r} Exception Log: {exception_log!r}"


def test_sampler():
    sampler = TimeoutSampler(wait_timeout=1, sleep=1, print_log=False, func=lambda: True)
    for sample in sampler:
        if sample:
            return

    pytest.fail("Sampler rise timeout")


def test_sampler_lambda_with_logging():
    """Top-level lambda with print_log=True should not crash on qualname parsing."""
    sampler = TimeoutSampler(wait_timeout=1, sleep=1, print_log=True, func=lambda: True)
    for sample in sampler:
        if sample:
            return

    pytest.fail("Sampler rise timeout")


def test_log_context_does_not_log_on_retry(caplog):
    call_count = 0

    def flaky_success():
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ConnectionError("ssh down")
        return True

    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=flaky_success,
        log_context="SSH connectivity to test-vm",
        exceptions_dict={ConnectionError: []},
        print_func_log=False,
    ):
        if sample:
            break

    assert caplog.text.count("SSH connectivity to test-vm succeeded after") == 1
    assert "failed after" not in caplog.text
    assert "timed out after" not in caplog.text
    assert "Elapsed time:" not in caplog.text


def test_log_context_logs_success_when_elapsed_time_is_zero(caplog, monkeypatch):
    mock_watch = MagicMock()
    mock_watch.remaining_time.side_effect = [2.0, 2.0]

    monkeypatch.setattr("timeout_sampler.TimeoutWatch", lambda timeout: mock_watch)

    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=lambda: True,
        log_context="SSH connectivity to test-vm",
        print_func_log=False,
    ):
        if sample:
            break

    assert "SSH connectivity to test-vm succeeded after 0.0 [0:00:00]." in caplog.text


def test_log_context_logs_non_retried_exception(caplog):
    def always_fails():
        raise ValueError("unexpected")

    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=2,
            sleep=0,
            func=always_fails,
            log_context="SSH connectivity to test-vm",
            exceptions_dict={ConnectionError: []},
            print_func_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert "SSH connectivity to test-vm failed after" in caplog.text
    assert "[last exception: unexpected]" in caplog.text
    assert "Elapsed time:" not in caplog.text
    assert error_info.value.elapsed_time is not None
    assert error_info.value.last_exp is not None


def test_log_context_logs_timeout_with_elapsed_time_on_exception(caplog):
    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=2,
            sleep=0,
            func=lambda: (_ for _ in ()).throw(ConnectionError("ssh down")),
            log_context="SSH connectivity to test-vm",
            exceptions_dict={ConnectionError: []},
            print_func_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert "SSH connectivity to test-vm timed out after" in caplog.text
    assert "[last exception: ssh down]" in caplog.text
    assert "succeeded after" not in caplog.text
    assert "Elapsed time:" not in caplog.text
    assert error_info.value.elapsed_time is not None
    assert error_info.value.last_exp is not None


def test_timeout_without_exception_omits_last_exception_suffix(caplog):
    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=1,
            sleep=0.2,
            func=lambda: False,
            print_func_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert "timed out after" in caplog.text
    assert "[last exception:" not in caplog.text
    assert error_info.value.last_exp is None


def test_without_log_context_uses_func_name_on_success(caplog):
    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=lambda: True,
        print_func_log=False,
    ):
        if sample:
            break

    assert "succeeded after" in caplog.text
    assert "Elapsed time:" not in caplog.text


def test_without_log_context_uses_func_name_on_failure(caplog):
    def always_fails():
        raise ValueError("unexpected")

    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=2,
            sleep=0,
            func=always_fails,
            exceptions_dict={ConnectionError: []},
            print_func_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert "Function: tests.test_timeout_sampler.always_fails failed after" in caplog.text
    assert "[last exception: unexpected]" in caplog.text
    assert "Elapsed time:" not in caplog.text
    assert error_info.value.elapsed_time is not None


def test_without_log_context_uses_module_qualified_name_on_success(caplog):
    def ready():
        return True

    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=ready,
        print_func_log=False,
    ):
        if sample:
            break

    assert "Function: tests.test_timeout_sampler.ready succeeded after" in caplog.text
    assert "Elapsed time:" not in caplog.text


def test_without_log_context_uses_lambda_label_on_success(caplog):
    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=lambda: True,
        print_func_log=False,
    ):
        if sample:
            break

    assert "Function: lambda succeeded after" in caplog.text
    assert "Function: lambda:  " not in caplog.text
    assert "Elapsed time:" not in caplog.text


def test_partial_lambda_uses_lambda_label_on_success(caplog):
    import functools

    for sample in TimeoutSampler(
        wait_timeout=2,
        sleep=0,
        func=functools.partial(lambda: True),
        print_func_log=False,
    ):
        if sample:
            break

    assert "Function: lambda succeeded after" in caplog.text
    assert "Function: lambda:  " not in caplog.text


def test_sampler_negative():
    def _sampler():
        sampler = TimeoutSampler(
            wait_timeout=10,
            sleep=1,
            func=lambda: False,
            print_log=False,
        )
        for sample in sampler:
            if sample:
                return

    with pytest.raises(TimeoutExpiredError):
        _sampler()


# retry decorator tests


@retry(
    wait_timeout=1,
    sleep=1,
    print_log=False,
)
def always_succeeds():
    return True


@retry(
    wait_timeout=1,
    sleep=1,
    print_log=False,
)
def never_succeeds():
    return False


def test_decorator():
    always_succeeds()


def test_decorator_negative():
    with pytest.raises(TimeoutExpiredError):
        never_succeeds()


def test_retry_decorator_with_log_context(caplog):
    call_count = 0

    @retry(
        wait_timeout=2,
        sleep=0,
        exceptions_dict={ConnectionError: []},
        log_context="retry-check",
        print_func_log=False,
    )
    def flaky():
        nonlocal call_count
        call_count += 1
        if call_count < 2:
            raise ConnectionError("fail")
        return True

    flaky()
    assert call_count == 2
    assert "retry-check succeeded after" in caplog.text
    assert "Elapsed time:" not in caplog.text


# callable filter tests


class StatusError(Exception):
    """Exception with a status attribute for testing callable filters."""

    def __init__(self, status: int):
        self.status = status
        super().__init__(f"{status}")


class TestCallableExceptionFilter:
    @staticmethod
    def _raise_status_error(status: int) -> NoReturn:
        raise StatusError(status=status)

    @pytest.mark.parametrize(
        "exceptions_dict, status",
        [
            pytest.param(
                {StatusError: [lambda exc: exc.status >= 500]},
                502,
                id="test_callable_filter_ignores_matching_5xx",
            ),
            pytest.param(
                {StatusError: ["999", lambda exc: exc.status >= 500]},
                503,
                id="test_callable_and_string_filters_combined",
            ),
            pytest.param(
                {StatusError: ["502"]},
                502,
                id="test_string_filter_still_works",
            ),
            pytest.param(
                {StatusError: []},
                400,
                id="test_empty_list_still_matches_all",
            ),
        ],
    )
    def test_callable_filter_retries_until_timeout(self, exceptions_dict: ExceptionsDict, status: int) -> None:
        def _sampler():
            for _ in TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=self._raise_status_error,
                exceptions_dict=exceptions_dict,
                print_log=False,
                status=status,
            ):
                continue

        """Exception matching the filter should be ignored, retrying until timeout."""
        with pytest.raises(TimeoutExpiredError):
            _sampler()

    def test_callable_filter_retries_until_success(self) -> None:
        """Callable filter matches → retry → function eventually succeeds."""
        call_count = 0

        def flaky_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise StatusError(status=502)
            return "success"

        for sample in TimeoutSampler(
            wait_timeout=4,
            sleep=1,
            func=flaky_func,
            exceptions_dict={StatusError: [lambda exc: exc.status >= 500]},
            print_log=False,
        ):
            if sample == "success":
                break
        assert call_count == 2

    def test_callable_filter_raises_immediately_when_not_matched(self) -> None:
        """Callable returning False should raise TimeoutExpiredError immediately."""

        def _sampler():
            for _ in TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [lambda exc: exc.status >= 500]},
                print_log=False,
                status=400,
            ):
                continue

        with pytest.raises(TimeoutExpiredError) as exc_info:
            _sampler()
        assert exc_info.value.last_exp is not None
        assert exc_info.value.last_exp.status == 400

    def test_callable_filter_skips_on_attribute_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """Callable that raises (e.g. missing attribute) is skipped, not propagated."""

        def _sampler():
            for _ in TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [lambda exc: exc.no_such_attr >= 500]},
                print_log=False,
                status=502,
            ):
                continue

        with pytest.raises(TimeoutExpiredError) as exc_info:
            _sampler()
        assert exc_info.value.last_exp is not None
        assert "Callable filter" in caplog.text
        assert "treating as non-matching" in caplog.text
        assert exc_info.value.last_exp.status == 502

    def test_class_passed_as_filter_raises_type_error(self) -> None:
        """Passing an exception class instead of a callable should raise TypeError at init."""
        with pytest.raises(TypeError, match=r"contains a class.*instead of a callable"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [ValueError]},
                print_log=False,
                status=502,
            )

    @pytest.mark.parametrize(
        "invalid_filter",
        [
            pytest.param("", id="test_empty_string_filter_rejected"),
            pytest.param(123, id="test_int_filter_rejected"),
            pytest.param(None, id="test_none_filter_rejected"),
            pytest.param(12.5, id="test_float_filter_rejected"),
        ],
    )
    def test_invalid_filter_raises_type_error(self, invalid_filter: object) -> None:
        """Invalid filter items (empty string, non-str, non-callable) should raise TypeError at init."""
        with pytest.raises(TypeError):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [invalid_filter]},
                print_log=False,
                status=502,
            )

    @pytest.mark.parametrize(
        "invalid_key",
        [
            pytest.param(int, id="test_non_exception_class_rejected"),
            pytest.param("ValueError", id="test_string_key_rejected"),
            pytest.param(42, id="test_int_key_rejected"),
        ],
    )
    def test_invalid_exceptions_dict_key_raises_type_error(self, invalid_key: object) -> None:
        """exceptions_dict keys must be Exception subclasses."""
        with pytest.raises(TypeError, match="must be an Exception subclass"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=lambda: None,
                exceptions_dict={invalid_key: []},
                print_log=False,
            )

    @pytest.mark.parametrize(
        "invalid_dict",
        [
            pytest.param([], id="test_list_rejected"),
            pytest.param("not a dict", id="test_string_rejected"),
        ],
    )
    def test_non_dict_exceptions_dict_raises_type_error(self, invalid_dict: object) -> None:
        """exceptions_dict must be a dict."""
        with pytest.raises(TypeError, match="exceptions_dict must be a dict"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=lambda: None,
                exceptions_dict=invalid_dict,
                print_log=False,
            )


class TestSensitiveKeyRedaction:
    @pytest.mark.parametrize(
        "sampler_kwargs, must_not_contain, must_contain",
        [
            pytest.param(
                {"headers": {"Authorization": "Bearer secret-token", "Content-Type": "application/json"}},
                ["secret-token"],
                ["***", "application/json"],
                id="test_default_authorization_redacted",
            ),
            pytest.param(
                {"config": {"api_key": "my-api-key", "timeout": 30}},  # pragma: allowlist secret
                ["my-api-key"],
                ["***", "30"],
                id="test_nested_api_key_redacted",
            ),
            pytest.param(
                {"data": {"password": "hunter2", "username": "admin"}},  # pragma: allowlist secret
                ["hunter2"],
                ["***", "admin"],
                id="test_password_redacted",
            ),
            pytest.param(
                {
                    "sensitive_keys": frozenset({"my_secret_field"}),
                    "my_secret_field": "top-secret",  # pragma: allowlist secret
                    "safe_field": "visible",
                },
                ["top-secret"],
                ["visible"],
                id="test_custom_sensitive_keys",
            ),
            pytest.param(
                {
                    "sensitive_keys": frozenset({"x-custom-secret"}),
                    "headers": {
                        "Authorization": "Bearer default-secret",  # pragma: allowlist secret
                        "x-custom-secret": "custom-value",  # pragma: allowlist secret
                    },
                },
                ["default-secret", "custom-value"],
                ["***"],
                id="test_custom_keys_merged_with_defaults",
            ),
            pytest.param(
                {"args_list": [{"token": "secret-in-list"}]},  # pragma: allowlist secret
                ["secret-in-list"],
                ["***"],
                id="test_sensitive_key_in_list_of_dicts",
            ),
            pytest.param(
                {
                    "sensitive_keys": frozenset(),
                    "headers": {"Authorization": "Bearer still-redacted"},
                },
                ["still-redacted"],
                ["***"],
                id="test_empty_sensitive_keys_still_uses_defaults",
            ),
            pytest.param(
                {
                    "print_func_args": False,
                    "headers": {"Authorization": "Bearer secret"},
                },
                ["secret", "Kwargs"],
                [],
                id="test_print_func_args_false_hides_everything",
            ),
            pytest.param(
                {"pagination": {"nextPageToken": "abc123", "token_count": 42, "Authorization": "Bearer redact-me"}},
                ["redact-me"],
                ["abc123", "42", "nextPageToken", "token_count"],
                id="test_similar_named_keys_not_redacted",
            ),
            pytest.param(
                {"headers": {"AUTHORIZATION": "Bearer upper-secret", "Content-Type": "text/plain"}},
                ["upper-secret"],
                ["***", "text/plain"],
                id="test_uppercase_key_redacted",
            ),
            pytest.param(
                {
                    "sensitive_keys": frozenset({"X-My-Token"}),
                    "headers": {"X-My-Token": "custom-upper"},  # pragma: allowlist secret
                },
                ["custom-upper"],
                ["***"],
                id="test_custom_key_case_insensitive",
            ),
        ],
    )
    def test_sensitive_key_redaction(self, sampler_kwargs, must_not_contain, must_contain):
        """Sensitive kwargs should be redacted from log output based on configuration."""
        sampler = TimeoutSampler(wait_timeout=1, sleep=1, func=lambda: True, print_log=False, **sampler_kwargs)
        log_output = sampler._func_log
        for value in must_not_contain:
            assert value not in log_output, f"Value {value!r} should not appear in log"
        for value in must_contain:
            assert value in log_output, f"Value {value!r} should appear in log"

    def test_positional_args_redacted(self):
        """Sensitive keys in dicts passed as positional args should be redacted."""
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=1,
            func=lambda *args: True,
            print_log=False,
            func_args=({"Authorization": "Bearer pos-secret", "safe": "visible"},),  # pragma: allowlist secret
        )
        log_output = sampler._func_log
        assert "pos-secret" not in log_output, "Positional arg secret should be redacted"
        assert "visible" in log_output, "Non-sensitive positional arg should be visible"
        assert "***" in log_output, "Redacted placeholder should appear"

    def test_non_string_dict_keys_not_crash(self):
        """Dicts with non-string keys (int, tuple) should not crash _redact."""
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=1,
            func=lambda: True,
            print_log=False,
            data={1: "int-key-value", (2, 3): "tuple-key-value", "password": "secret123"},  # pragma: allowlist secret
        )
        log_output = sampler._func_log
        assert "int-key-value" in log_output, "Non-string key value should be visible"
        assert "tuple-key-value" in log_output, "Tuple key value should be visible"
        assert "secret123" not in log_output, "String sensitive key should still be redacted"
        assert "***" in log_output, "Redacted placeholder should appear"

    def test_deeply_nested_data_truncated(self):
        """Data nested deeper than 20 levels should be truncated, not cause a stack overflow."""
        nested = {"key": "value"}
        for _ in range(25):
            nested = {"level": nested}
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=1,
            func=lambda: True,
            print_log=False,
            data=nested,
        )
        log_output = sampler._func_log
        assert "<redacted: max depth exceeded>" in log_output

    @pytest.mark.parametrize(
        "invalid_keys",
        [
            pytest.param(frozenset({123, "valid"}), id="test_int_in_sensitive_keys"),
            pytest.param({None, "valid"}, id="test_none_in_sensitive_keys"),
            pytest.param(frozenset({True}), id="test_bool_in_sensitive_keys"),
        ],
    )
    def test_non_string_sensitive_key_raises_type_error(self, invalid_keys):
        """Passing non-string elements in sensitive_keys should raise TypeError."""
        with pytest.raises(TypeError, match="sensitive_keys must contain only strings"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=lambda: True,
                print_log=False,
                sensitive_keys=invalid_keys,
            )


@pytest.mark.parametrize(
    "exceptions_dict",
    [
        pytest.param({ConnectionError: []}, id="test_cause_after_timeout_with_retried_exception"),
        pytest.param({ValueError: []}, id="test_cause_on_non_retried_exception"),
    ],
)
def test_timeout_expired_error_chains_last_exception(exceptions_dict):
    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=1,
            sleep=0.1,
            func=lambda: (_ for _ in ()).throw(ConnectionError("ssh down")),
            exceptions_dict=exceptions_dict,
            print_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert isinstance(error_info.value.__cause__, ConnectionError)
    assert error_info.value.__cause__ is error_info.value.last_exp
    assert error_info.value.__cause__.__traceback__ is not None


def test_timeout_expired_error_has_no_cause_without_exception():
    def _sampler():
        for _ in TimeoutSampler(wait_timeout=1, sleep=0.2, func=lambda: False, print_log=False):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert error_info.value.__cause__ is None


def test_timeout_expired_error_keeps_caller_context_without_exception():
    def _sampler_inside_except():
        try:
            raise RuntimeError("caller was handling this")
        except RuntimeError:
            for _ in TimeoutSampler(wait_timeout=1, sleep=0.2, func=lambda: False, print_log=False):
                continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler_inside_except()

    assert isinstance(error_info.value.__context__, RuntimeError)
    assert error_info.value.__suppress_context__ is False


def _run_sampler_until_timeout(func, exceptions_dict=None, sleep=0.05, print_log=False, wait_timeout=1):
    for _ in TimeoutSampler(
        wait_timeout=wait_timeout,
        sleep=sleep,
        func=func,
        exceptions_dict=exceptions_dict,
        print_log=print_log,
        print_func_log=False,
    ):
        continue


def test_timeout_error_reports_attempts_when_func_never_raises(caplog):
    """A falsy-returning function reports its attempts and that none of them raised."""
    calls = []

    def _falsy():
        calls.append(1)
        return False

    with pytest.raises(TimeoutExpiredError) as error_info:
        _run_sampler_until_timeout(func=_falsy, print_log=True)

    assert error_info.value.attempts == len(calls)
    assert error_info.value.exception_counts == {}
    assert f"attempts: {len(calls)}, raised: 0" in caplog.text


def test_timeout_error_reports_exception_counts_per_type():
    """Raised exceptions are counted per exception class."""
    calls = []

    def _mixed():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("once")
        raise ConnectionError("always")

    with pytest.raises(TimeoutExpiredError) as error_info:
        _run_sampler_until_timeout(func=_mixed, exceptions_dict={ValueError: [], ConnectionError: []})

    assert error_info.value.attempts == len(calls)
    assert error_info.value.exception_counts == {"ConnectionError": len(calls) - 1, "ValueError": 1}


def test_non_retried_exception_reports_attempts(caplog):
    """An exception that is not retried is reported after a single attempt, without the timeout summary line."""

    def _raise_connection_error():
        raise ConnectionError("ssh down")

    with pytest.raises(TimeoutExpiredError) as error_info:
        _run_sampler_until_timeout(func=_raise_connection_error, exceptions_dict={ValueError: []}, print_log=True)

    assert error_info.value.attempts == 1
    assert error_info.value.exception_counts == {"ConnectionError": 1}
    assert "failed after" in caplog.text
    assert "attempts:" not in caplog.text


def test_timeout_expired_error_defaults_keep_backward_compatibility():
    """Existing callers that build the error without the new arguments get empty counts."""
    last_exp = ValueError("boom")

    error = TimeoutExpiredError(value="msg", last_exp=last_exp, elapsed_time=1.5)

    assert error.last_exp is last_exp
    assert error.elapsed_time == pytest.approx(1.5)
    assert error.attempts == 0
    assert error.exception_counts == {}
    assert str(error) == "Timed Out: msg.\nElapsed time: 1.5 [0:00:01.500000]"
    # New parameters are only appended, so positional callers of the old signature keep working.
    assert list(inspect.signature(TimeoutExpiredError).parameters)[:3] == ["value", "last_exp", "elapsed_time"]


@pytest.mark.parametrize("counts_type", [Counter, dict])
def test_timeout_expired_error_copies_exception_counts(counts_type):
    """The error keeps a plain dict copy, so later changes to the caller's mapping do not leak into it."""
    counts = counts_type(ValueError=2)

    error = TimeoutExpiredError(value="msg", attempts=3, exception_counts=counts)
    counts["KeyError"] = 1

    assert type(error.exception_counts) is dict
    assert error.exception_counts == {"ValueError": 2}
    assert error.attempts == 3


def test_timeout_with_no_attempts_logs_no_summary_line(caplog):
    """When the deadline has already passed no attempt is made, so no empty summary line is logged."""
    calls = []

    with pytest.raises(TimeoutExpiredError) as error_info:
        _run_sampler_until_timeout(func=lambda: calls.append(1), print_log=True, wait_timeout=0)

    assert calls == []
    assert error_info.value.attempts == 0
    assert error_info.value.exception_counts == {}
    assert "attempts:" not in caplog.text
    assert "timed out after" in caplog.text


def test_timeout_summary_line_is_not_logged_when_print_log_is_disabled(caplog):
    """The summary line follows print_log, like the other timeout log lines."""
    with pytest.raises(TimeoutExpiredError):
        _run_sampler_until_timeout(func=lambda: False, print_log=False)

    assert "attempts:" not in caplog.text


def test_timeout_summary_line_is_logged_once_at_info_level(caplog):
    """The summary is supplementary, so it is logged once at INFO, leaving ERROR lines as they were."""
    with pytest.raises(TimeoutExpiredError):
        _run_sampler_until_timeout(func=lambda: False, print_log=True)

    summary_records = [record for record in caplog.records if "attempts:" in record.getMessage()]
    assert [record.levelname for record in summary_records] == ["INFO"]


def test_timeout_message_does_not_include_counts():
    """Counts are kept out of str(), which downstream tooling may parse."""

    def _raise_connection_error():
        raise ConnectionError("ssh down")

    with pytest.raises(TimeoutExpiredError) as error_info:
        _run_sampler_until_timeout(func=_raise_connection_error, exceptions_dict={ConnectionError: []})

    message = str(error_info.value)
    assert "attempts" not in message.lower()
    assert "Last exception: ConnectionError: ssh down." in message


@pytest.mark.parametrize(
    "attempts, exception_counts, expected",
    [
        pytest.param(4, {}, "attempts: 4, raised: 0", id="test_no_exceptions"),
        pytest.param(
            5,
            {"ValueError": 1, "KeyError": 3},
            "attempts: 5, raised: 4 (KeyError x3, ValueError x1)",
            id="test_most_frequent_first",
        ),
        pytest.param(
            5,
            {f"Error{index}": 1 for index in range(5)},
            "attempts: 5, raised: 5 (Error0 x1, Error1 x1, Error2 x1, Error3 x1, Error4 x1)",
            id="test_exactly_max_classes_has_no_suffix",
        ),
        pytest.param(
            6,
            {f"Error{index}": 1 for index in range(6)},
            "attempts: 6, raised: 6 (Error0 x1, Error1 x1, Error2 x1, Error3 x1, Error4 x1, +1 more)",
            id="test_one_class_over_max",
        ),
        pytest.param(
            7,
            {f"Error{index}": 1 for index in range(7)},
            "attempts: 7, raised: 7 (Error0 x1, Error1 x1, Error2 x1, Error3 x1, Error4 x1, +2 more)",
            id="test_two_classes_over_max",
        ),
    ],
)
def test_get_attempts_log_format(attempts, exception_counts, expected):
    """The summary lists the most frequent exception classes, capped, with the remainder summarized."""
    sampler = TimeoutSampler(wait_timeout=1, sleep=1, func=lambda: True)

    assert sampler._get_attempts_log(attempts=attempts, exception_counts=Counter(exception_counts)) == expected
