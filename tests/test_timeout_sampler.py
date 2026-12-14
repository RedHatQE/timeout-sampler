from __future__ import annotations

import re
import weakref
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


def _raise_once_then_return_falsy():
    """Build a function that raises ConnectionError on its first call and returns False afterwards."""
    calls = []

    def _func():
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("early fail")
        return False

    return _func


@pytest.mark.parametrize(
    "first_call_raises, expect_cause",
    [
        pytest.param(True, False, id="test_early_exception_then_falsy_has_no_cause"),
        pytest.param(False, True, id="test_falsy_then_final_exception_is_the_cause"),
    ],
)
def test_timeout_expired_error_cause_follows_final_attempt(first_call_raises, expect_cause):
    """Only an exception raised by the final attempt is chained as the cause of the timeout."""
    calls = []

    def _func():
        calls.append(1)
        # Either the first call raises and every later call returns, or the other way round.
        if (len(calls) == 1) == first_call_raises:
            raise ConnectionError("boom")
        return False

    def _sampler():
        for _ in TimeoutSampler(
            wait_timeout=1,
            sleep=0.05,
            func=_func,
            exceptions_dict={ConnectionError: []},
            print_log=False,
        ):
            continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    assert isinstance(error_info.value.last_exp, ConnectionError)
    assert "boom" in str(error_info.value)
    if expect_cause:
        assert error_info.value.__cause__ is error_info.value.last_exp
    else:
        assert error_info.value.__cause__ is None
        assert error_info.value.__context__ is None


def test_retry_decorator_does_not_chain_stale_exception():
    """The `retry` decorator goes through the same path and also ignores an exception from an earlier attempt."""

    flaky = _raise_once_then_return_falsy()

    @retry(wait_timeout=1, sleep=0.05, exceptions_dict={ConnectionError: []}, print_log=False)
    def _decorated():
        return flaky()

    with pytest.raises(TimeoutExpiredError) as error_info:
        _decorated()

    assert error_info.value.__cause__ is None
    assert isinstance(error_info.value.last_exp, ConnectionError)


def test_retry_decorator_chains_final_attempt_exception():
    """The `retry` decorator chains the exception raised by the final attempt as the cause of the timeout."""

    @retry(wait_timeout=1, sleep=0.05, exceptions_dict={ConnectionError: []}, print_log=False)
    def _always_fails():
        raise ConnectionError("ssh down")

    with pytest.raises(TimeoutExpiredError) as error_info:
        _always_fails()

    assert isinstance(error_info.value.__cause__, ConnectionError)
    assert error_info.value.__cause__ is error_info.value.last_exp


def test_timeout_expired_error_keeps_caller_context_after_earlier_exception():
    """A stale retried exception is not chained, and the exception the caller is handling is still shown."""
    flaky = _raise_once_then_return_falsy()

    def _sampler_inside_except():
        try:
            raise RuntimeError("caller was handling this")
        except RuntimeError:
            for _ in TimeoutSampler(
                wait_timeout=1,
                sleep=0.05,
                func=flaky,
                exceptions_dict={ConnectionError: []},
                print_log=False,
            ):
                continue

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler_inside_except()

    assert error_info.value.__cause__ is None
    assert isinstance(error_info.value.__context__, RuntimeError)
    assert error_info.value.__suppress_context__ is False


def test_sampler_does_not_keep_previous_result_alive_while_retrying():
    """A result that the caller discarded must not be held by the sampler while later calls raise."""

    class _Result:
        pass

    first_result_refs = []
    leaked = []

    def _return_once_then_raise():
        if not first_result_refs:
            result = _Result()
            first_result_refs.append(weakref.ref(result))
            return result
        if first_result_refs[0]() is not None:
            leaked.append(True)
        raise ConnectionError("later call fails")

    def _sampler():
        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0.05,
            func=_return_once_then_raise,
            exceptions_dict={ConnectionError: []},
            print_log=False,
        ):
            del sample

    with pytest.raises(TimeoutExpiredError) as error_info:
        _sampler()

    # `error_info` stays alive here, so the chained traceback (and the frame it references) is still reachable.
    assert isinstance(error_info.value.__cause__, ConnectionError)
    assert first_result_refs[0]() is None
    assert leaked == []
