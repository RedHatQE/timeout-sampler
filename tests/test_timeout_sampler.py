from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import textwrap
import zipfile
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import MappingProxyType
from typing import NoReturn
from unittest.mock import MagicMock

import pytest
from simple_logger.logger import LOGGERS, SUCCESS, DuplicateFilter, RedactingFilter, get_logger

import timeout_sampler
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


# issue #112: PEP 561 marker and typed @retry tests


def test_py_typed_marker_exists():
    """PEP 561 marker must exist inside the package directory."""
    assert (Path(timeout_sampler.__file__).parent / "py.typed").is_file()


def test_retry_typed_function_with_args_retries_and_returns_value():
    """Typed @retry retries on falsy return and returns the typed truthy value."""
    call_count = 0

    @retry(wait_timeout=1.0, sleep=0.05, print_log=False)
    def typed_func(name: str, count: int = 0) -> str:
        """Return a greeting."""
        nonlocal call_count
        call_count += 1
        if call_count < 2:
            return ""
        return f"{name}-{count}"

    result = typed_func(name="value", count=2)
    assert result == "value-2"
    assert call_count == 2


def test_retry_typed_function_retries_on_ignored_exception():
    """Typed @retry retries on an ignored exception and returns the typed value."""
    call_count = 0

    @retry(
        wait_timeout=1.0,
        sleep=0.05,
        print_log=False,
        exceptions_dict={ConnectionError: []},
    )
    def typed_func(name: str) -> str:
        """Return the name once the connection stops failing."""
        nonlocal call_count
        call_count += 1
        if call_count < 2:
            raise ConnectionError(name)
        return name

    result = typed_func(name="value")
    assert result == "value"
    assert call_count == 2


def test_retry_preserves_function_metadata():
    """functools.wraps preserves __name__, __doc__ and __wrapped__ on the decorated function."""

    @retry(wait_timeout=1.0, sleep=0.05, print_log=False)
    def documented_func(name: str) -> str:
        """Original docstring."""
        return name

    assert documented_func.__name__ == "documented_func"
    assert documented_func.__doc__ == "Original docstring."
    assert documented_func.__wrapped__.__name__ == "documented_func"
    assert documented_func.__wrapped__(name="value") == "value"
    assert documented_func(name="value") == "value"


def test_float_wait_timeout_and_sleep_accepted():
    """Float wait_timeout and sleep are accepted by both @retry and TimeoutSampler."""

    @retry(wait_timeout=1.0, sleep=0.05, print_log=False)
    def typed_func(name: str) -> str:
        """Return the name."""
        return name

    assert typed_func(name="value") == "value"

    for sample in TimeoutSampler(wait_timeout=1.0, sleep=0.05, func=lambda: True, print_log=False):
        assert sample is True
        break


def test_retry_typed_function_never_truthy_raises_timeout_expired_error():
    """Typed @retry that never returns truthy raises TimeoutExpiredError."""

    @retry(wait_timeout=1.0, sleep=0, print_log=False)
    def never_truthy(name: str) -> str:
        """Never return a truthy value."""
        return ""

    with pytest.raises(TimeoutExpiredError):
        never_truthy(name="value")


VALID_RETRY_SOURCE = """
from timeout_sampler import ExceptionsDict, TimeoutSampler, retry

excs: dict[type[Exception], list[str]] = {ValueError: ["boom"]}
excs_alias: ExceptionsDict = ExceptionsDict({ValueError: ["boom"]})
excs_narrow = {ValueError: ["boom"]}
excs_union: dict[type[ValueError] | type[KeyError], list[str]] = {ValueError: ["boom"], KeyError: ["miss"]}


@retry(wait_timeout=1.0, sleep=0.1, print_log=False)
def greet(name: str, sleep: int = 1) -> str:
    return f"hello {name} and {sleep}"


result: str = greet("world", sleep=2)


@retry(wait_timeout=1.0, sleep=0.1, exceptions_dict=excs, print_log=False)
def greet_with_excs(name: str, sleep: int = 1) -> str:
    return f"hello {name} and {sleep}"


excs_result: str = greet_with_excs("world", sleep=2)


@retry(wait_timeout=1.0, sleep=0.1, exceptions_dict=excs_narrow, print_log=False)
def greet_with_excs_narrow(name: str, sleep: int = 1) -> str:
    return f"hello {name} and {sleep}"


narrow_result: str = greet_with_excs_narrow("world", sleep=2)


@retry(wait_timeout=1.0, sleep=0.1, exceptions_dict=excs_union, print_log=False)
def greet_with_excs_union(name: str, sleep: int = 1) -> str:
    return f"hello {name} and {sleep}"


union_result: str = greet_with_excs_union("world", sleep=2)
sampler = TimeoutSampler(wait_timeout=1.0, sleep=0.1, func=greet, exceptions_dict=excs, print_log=False)
sampler_alias = TimeoutSampler(wait_timeout=1.0, sleep=0.1, func=greet, exceptions_dict=excs_alias, print_log=False)
sampler_narrow = TimeoutSampler(
    wait_timeout=1.0, sleep=0.1, func=greet, exceptions_dict=excs_narrow, print_log=False
)
sampler_union = TimeoutSampler(
    wait_timeout=1.0, sleep=0.1, func=greet, exceptions_dict=excs_union, print_log=False
)
"""

INVALID_RETRY_SOURCE = """
from timeout_sampler import TimeoutSampler, retry


@retry(wait_timeout=1.0, sleep=0.1, print_log=False)
def greet(name: str, sleep: int = 1) -> str:
    return f"hello {name} and {sleep}"


result: int = greet(42, sleep=2)
sampler_bad = TimeoutSampler(wait_timeout=1.0, sleep=0.1, func=greet, exceptions_dict={int: ["boom"]})


@retry(wait_timeout=1.0, sleep=0.1, exceptions_dict={int: ["boom"]})  # retry_bad
def greet_bad_excs(name: str) -> str:
    return name
"""


def test_retry_mypy_disallow_untyped_decorators(tmp_path):
    """Wheel ships py.typed; typed @retry passes mypy --disallow-untyped-decorators in an isolated venv."""
    uv_bin = shutil.which(cmd="uv")
    if uv_bin is None:
        pytest.skip("uv not found on PATH")

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    dist_dir = tmp_path / "dist"
    build = subprocess.run(
        args=[uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
    )
    if build.returncode != 0:
        network_indicators = (
            "failed to fetch",
            "failed to download",
            "dns",
            "network",
            "connection",
            "timed out",
            "offline",
        )
        if any(indicator in build.stderr.lower() for indicator in network_indicators):
            pytest.skip(f"wheel build failed (offline): {build.stderr}")
        pytest.fail(f"wheel build failed:\n{build.stdout}\n{build.stderr}")

    wheel = next(dist_dir.glob("*.whl"))
    with zipfile.ZipFile(wheel) as zf:
        assert "timeout_sampler/py.typed" in zf.namelist(), "built wheel must ship the PEP 561 marker"

    venv_dir = tmp_path / "venv"
    subprocess.run(
        args=[uv_bin, "venv", "--no-project", str(venv_dir)],
        capture_output=True,
        check=True,
        text=True,
    )
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        args=[uv_bin, "pip", "install", "--python", str(venv_py), "--no-deps", str(wheel)],
        capture_output=True,
        check=True,
        text=True,
    )

    uvx_bin = shutil.which(cmd="uvx")
    mypy_cmd = None
    if uvx_bin is not None:
        pinned_mypy = [uvx_bin, "mypy==2.4.1"]  # pinned to match .pre-commit-config.yaml
        probe = subprocess.run(args=pinned_mypy + ["--version"], capture_output=True, check=False, text=True)
        if probe.returncode == 0:
            mypy_cmd = pinned_mypy
    if mypy_cmd is None:
        mypy_bin = shutil.which(cmd="mypy")
        if mypy_bin is not None:
            ver = subprocess.run(args=[mypy_bin, "--version"], capture_output=True, check=False, text=True)
            version_match = re.search(pattern=r"mypy\s+(\d+)\.(\d+)", string=ver.stdout)
            if (
                ver.returncode == 0
                and version_match is not None
                and (int(version_match.group(1)), int(version_match.group(2))) >= (1, 15)
            ):
                mypy_cmd = [mypy_bin]
    if mypy_cmd is None:
        pytest.skip("mypy >= 1.15 (or pinned uvx mypy==2.4.1) unavailable")

    valid_file = tmp_path / "valid_retry.py"
    valid_file.write_text(data=VALID_RETRY_SOURCE)
    invalid_file = tmp_path / "invalid_retry.py"
    invalid_file.write_text(data=INVALID_RETRY_SOURCE)

    mypy_ini = tmp_path / "mypy.ini"
    mypy_ini.write_text(data="[mypy]\n")

    clean_env = {k: v for k, v in os.environ.items() if k not in {"MYPYPATH", "PYTHONPATH", "MYPY_CONFIG_FILE_DIR"}}

    def _run_mypy(target: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            args=mypy_cmd
            + [
                "--config-file",
                str(mypy_ini),
                "--show-error-codes",
                "--python-executable",
                str(venv_py),
                "--disallow-untyped-decorators",
                "--no-error-summary",
                str(target),
            ],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            check=False,
            text=True,
        )

    valid_result = _run_mypy(target=valid_file)
    assert valid_result.returncode == 0, valid_result.stdout + valid_result.stderr

    invalid_result = _run_mypy(target=invalid_file)
    invalid_output = invalid_result.stdout + invalid_result.stderr
    assert invalid_result.returncode != 0
    invalid_lines = INVALID_RETRY_SOURCE.splitlines()
    sampler_bad_line = next(i + 1 for i, line in enumerate(invalid_lines) if "sampler_bad = " in line)
    retry_bad_line = next(i + 1 for i, line in enumerate(invalid_lines) if "# retry_bad" in line)
    error_lines = invalid_output.splitlines()
    assert any("[arg-type]" in line for line in error_lines)
    assert any("[assignment]" in line for line in error_lines)
    assert any(f":{sampler_bad_line}:" in line and "[type-var]" in line for line in error_lines)
    assert any(f":{retry_bad_line}:" in line and "[type-var]" in line for line in error_lines)
    assert "Untyped decorator" not in invalid_output
    assert "import-untyped" not in invalid_output


def test_exceptions_dict_alias_constructs_concrete_dict():
    """Exported ExceptionsDict alias must construct plain dict instances at runtime (backward compatibility)."""
    assert type(ExceptionsDict()) is dict
    assert type(ExceptionsDict({StatusError: ["502"]})) is dict
    assert ExceptionsDict({ValueError: ["boom"]}) == {ValueError: ["boom"]}


def test_retry_kwargs_colliding_with_sampler_init_params(caplog):
    """@retry passes colliding kwargs to the wrapped function and still retries properly."""
    calls = []

    @retry(
        wait_timeout=1.0,
        sleep=0,
        exceptions_dict={ValueError: ["temporary"]},
        print_log=True,
        print_func_log=True,
        print_func_args=True,
    )
    def colliding_func(
        sleep: int,
        wait_timeout: float,
        func: str,
        log_context: str,
        func_args: str,
        print_log: bool,
        token: str,
    ) -> tuple[int, float, str, str, str, bool, str]:
        calls.append(sleep)
        if len(calls) == 1:
            raise ValueError("temporary failure")
        return (sleep, wait_timeout, func, log_context, func_args, print_log, token)

    result = colliding_func(
        sleep=5,
        wait_timeout=9.5,
        func="ok",
        log_context="user",
        func_args="my-args",
        print_log=False,
        token="super-secret-value",  # pragma: allowlist secret
    )
    assert result == (5, 9.5, "ok", "user", "my-args", False, "super-secret-value")
    assert calls == [5, 5]  # first call raised a filtered exception and was retried
    assert "super-secret-value" not in caplog.text
    assert "***" in caplog.text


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
        """exceptions_dict must be a dict or Mapping."""
        with pytest.raises(TypeError, match="exceptions_dict must be a dict"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=lambda: None,
                exceptions_dict=invalid_dict,
                print_log=False,
            )

    def test_mapping_and_sequence_exceptions_dict_accepted(self) -> None:
        """Read-only Mapping with tuple filters is accepted, copied to dict/list, and matches at runtime."""
        mapping = MappingProxyType(mapping={StatusError: ("502",)})
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0.1,
            func=self._raise_status_error,
            exceptions_dict=mapping,
            print_log=False,
            status=502,
        )
        assert isinstance(sampler.exceptions_dict, dict)
        assert isinstance(sampler.exceptions_dict[StatusError], list)
        assert sampler.exceptions_dict[StatusError] == ["502"]

        # The tuple filter still matches at runtime: StatusError("502") is retried until timeout.
        def _sampler_with_mapping():
            for _ in sampler:
                continue

        with pytest.raises(TimeoutExpiredError) as exc_info:
            _sampler_with_mapping()
        assert exc_info.value.last_exp is not None
        assert exc_info.value.last_exp.status == 502

    @pytest.mark.parametrize(
        "invalid_value",
        [
            pytest.param("502", id="test_str_value_rejected"),
            pytest.param(b"502", id="test_bytes_value_rejected"),
            pytest.param({"502"}, id="test_set_value_rejected"),
            pytest.param(123, id="test_int_value_rejected"),
        ],
    )
    def test_invalid_exceptions_dict_value_raises_type_error(self, invalid_value: object) -> None:
        """exceptions_dict values must be sequences of filters (strings and bytes rejected)."""
        with pytest.raises(TypeError, match="must be a sequence of filters"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=1,
                func=lambda: None,
                exceptions_dict={StatusError: invalid_value},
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


# logging support tests


class _ListHandler(logging.Handler):
    """In-memory logging handler capturing records for assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _BytesPathLike(os.PathLike):
    """PathLike whose __fspath__ returns bytes — must be rejected with TypeError."""

    def __fspath__(self) -> bytes:
        return b"/tmp/bytes-path.log"


class _FalsyLogger(logging.Logger):
    """Falsy logger — truthiness checks must not swap it for the module LOGGER.

    CPython's Logger.callHandlers skips handlers of falsy loggers (`while c:`), so
    dispatched warnings are captured by overriding .warning() instead of a handler.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.warning_messages: list[str] = []

    def __bool__(self) -> bool:
        return False

    def warning(self, msg: str, *args: object, **kwargs: object) -> None:
        self.warning_messages.append(msg)


class _MessageParamSuccessLogger(logging.Logger):
    """Logger whose .success() names its parameter 'message' instead of 'msg'."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.success_messages: list[str] = []

    def success(self, message: str) -> None:
        self.success_messages.append(message)


class _ZeroArgSuccessLogger(logging.Logger):
    """Logger whose .success() takes no arguments — forces the .info() fallback."""

    def success(self) -> None:
        # Intentionally incompatible arity: calling it with a message raises TypeError.
        ...


class _NameOnlyInitLogger(logging.Logger):
    """Logger whose __init__ accepts only 'name' — file logger creation must not pass extra kwargs."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)


class _KeywordOnlyMsgSuccessLogger(logging.Logger):
    """Logger whose .success() takes msg as a keyword-only argument."""

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.success_messages: list[str] = []

    def success(self, *, msg: str) -> None:
        self.success_messages.append(msg)


class _SuccessRaisesTypeErrorLogger(logging.Logger):
    """Logger whose .success() body raises TypeError — must propagate, not fall back to .info()."""

    def success(self, msg: str) -> None:
        raise TypeError("success-body-type-error")


class _DenyInfoFilter(logging.Filter):
    """Handler-level filter blocking INFO records — stands in for an application console filter."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno != logging.INFO


class _DenyAllFilter(logging.Filter):
    """Logger-level filter rejecting every record — stands in for an application silencing the logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        return False


class _PositionalOnlyHandleHandler(logging.Handler):
    """Handler whose .handle() names its positional-only parameter 'rec' — not 'record'."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def handle(self, rec: logging.LogRecord, /) -> bool:
        self.records.append(rec)
        return True


class _StatefulFirstEventFilter(logging.Filter):
    """Stateful logger-level filter admitting only the first event — counts every call."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def filter(self, record: logging.LogRecord) -> bool:
        self.calls += 1
        return self.calls == 1


class _RedactingDuplicateFilter(DuplicateFilter):
    """DuplicateFilter subclass that also redacts — must still run for file records."""

    def filter(self, record: logging.LogRecord) -> bool:
        result = super().filter(record=record)
        record.msg = str(record.msg).replace("secretval", "REDACTED")
        return result


def _raise_value_error() -> NoReturn:
    raise ValueError("value-error-for-log-file-tests")


def _raise_connection_error() -> NoReturn:
    raise ConnectionError("connection-error-for-log-file-tests")


class TestLoggingSupport:
    """Tests for log_file / logger / TIMEOUT_SAMPLER_LOG_FILE logging support (issue #156)."""

    @staticmethod
    def _make_stdlib_logger(name: str) -> tuple[logging.Logger, _ListHandler]:
        # Direct instantiation is the point: getLogger() returns simple_logger's class with .success.
        stdlib_logger = logging.Logger(name=name)  # ruff: ignore[direct-logger-instantiation]
        handler = _ListHandler()
        stdlib_logger.addHandler(hdlr=handler)
        return stdlib_logger, handler

    @staticmethod
    def _messages_at_level(handler: _ListHandler, level: int) -> list[str]:
        return [record.getMessage() for record in handler.records if record.levelno == level]

    @staticmethod
    def _spy_open_file_handlers(monkeypatch: pytest.MonkeyPatch) -> list[logging.FileHandler]:
        opened_handlers: list[logging.FileHandler] = []
        original_open = timeout_sampler._open_file_handler

        def _spy_open(log_file: str) -> logging.FileHandler:
            handler = original_open(log_file=log_file)
            opened_handlers.append(handler)
            return handler

        monkeypatch.setattr("timeout_sampler._open_file_handler", _spy_open)
        return opened_handlers

    @staticmethod
    def _spy_iter_file_loggers(monkeypatch: pytest.MonkeyPatch) -> list[timeout_sampler._IterFileLogger]:
        created: list[timeout_sampler._IterFileLogger] = []

        class _SpyIterFileLogger(timeout_sampler._IterFileLogger):
            # Subclass, not a wrapper: isinstance checks in __iter__ must still match.
            def __init__(self, file_handler: logging.FileHandler | None) -> None:
                super().__init__(file_handler=file_handler)
                created.append(self)

        monkeypatch.setattr(timeout_sampler, "_IterFileLogger", _SpyIterFileLogger)
        return created

    @staticmethod
    def _run_sampler_subprocess(
        code: str,
        tmp_path: Path,
        env_log_file: str | None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        if env_log_file is None:
            env.pop("TIMEOUT_SAMPLER_LOG_FILE", None)
        else:
            env["TIMEOUT_SAMPLER_LOG_FILE"] = env_log_file
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{env.get('PYTHONPATH', '')}"
        cmd = [sys.executable, "-c", code]
        # [cmd] packed: run's popenargs are positional-only, FCN001 requires no bare positional args.
        return subprocess.run(*[cmd], env=env, cwd=tmp_path, capture_output=True, text=True, check=True)

    @staticmethod
    def _raise_status_error(status: int) -> NoReturn:
        raise StatusError(status=status)

    # ------------------------------------------------ TIMEOUT_SAMPLER_LOG_FILE

    @pytest.mark.parametrize(
        "filename",
        [
            pytest.param("env.log", id="plain"),
            pytest.param(" spaced.log ", id="leading_trailing_whitespace"),
        ],
    )
    def test_env_var_log_file_creates_file(self, tmp_path: Path, filename: str) -> None:
        log_file = tmp_path / filename
        code = textwrap.dedent(
            text="""\
            import timeout_sampler

            for sample in timeout_sampler.TimeoutSampler(
                wait_timeout=1, sleep=0, func=lambda: True, print_func_log=False
            ):
                if sample:
                    break
            """
        )
        self._run_sampler_subprocess(code=code, tmp_path=tmp_path, env_log_file=str(log_file))

        assert log_file.exists()
        if filename != filename.strip():
            # Leading/trailing whitespace is part of the filename — nothing normalized away.
            assert not (tmp_path / filename.strip()).exists()
        content = log_file.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "succeeded after" in content

    @pytest.mark.parametrize(
        "env_value",
        [
            pytest.param(None, id="unset"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="whitespace"),
        ],
    )
    def test_env_var_disabled_creates_no_file(self, tmp_path: Path, env_value: str | None) -> None:
        code = textwrap.dedent(
            text="""\
            import logging

            import timeout_sampler

            has_file_handler = any(
                isinstance(handler, logging.FileHandler) for handler in timeout_sampler.LOGGER.handlers
            )
            print(f"HAS_FILE_HANDLER={has_file_handler}")
            for sample in timeout_sampler.TimeoutSampler(
                wait_timeout=1, sleep=0, func=lambda: True, print_func_log=False
            ):
                if sample:
                    break
            """
        )
        result = self._run_sampler_subprocess(code=code, tmp_path=tmp_path, env_log_file=env_value)

        assert "HAS_FILE_HANDLER=False" in result.stdout
        assert list(tmp_path.iterdir()) == []

    def test_env_var_unwritable_path_falls_back_to_console(self, tmp_path: Path) -> None:
        env_log_file = tmp_path / "missing_dir" / "env.log"
        code = textwrap.dedent(
            text="""\
            import timeout_sampler

            handler_count = len(timeout_sampler.LOGGER.handlers)
            handler_types = [type(handler).__name__ for handler in timeout_sampler.LOGGER.handlers]
            print(f"HANDLER_COUNT={handler_count}")
            print(f"HANDLER_TYPES={handler_types}")
            for sample in timeout_sampler.TimeoutSampler(
                wait_timeout=1, sleep=0, func=lambda: True, print_func_log=False
            ):
                if sample:
                    break
            print("SAMPLER_DONE=1")
            """
        )
        result = self._run_sampler_subprocess(code=code, tmp_path=tmp_path, env_log_file=str(env_log_file))

        assert "HANDLER_COUNT=1" in result.stdout
        assert "HANDLER_TYPES=['StreamHandler']" in result.stdout
        assert "falling back to console logging" in result.stderr
        assert "SAMPLER_DONE=1" in result.stdout
        assert not env_log_file.exists()

    def test_env_var_failure_preserves_preexisting_handler(self, tmp_path: Path) -> None:
        env_log_file = tmp_path / "missing_dir" / "env.log"
        code = textwrap.dedent(
            text="""\
            import logging

            class ListHandler(logging.Handler):
                def __init__(self):
                    super().__init__()
                    self.records = []

                def emit(self, record):
                    self.records.append(record)

            preexisting_handler = ListHandler()
            logging.getLogger(name="timeout_sampler").addHandler(hdlr=preexisting_handler)

            import timeout_sampler

            handlers = timeout_sampler.LOGGER.handlers
            print(f"PREEXISTING_PRESENT={preexisting_handler in handlers}")
            print(f"HANDLER_TYPES={[type(handler).__name__ for handler in handlers]}")
            stream_handlers = [
                handler
                for handler in handlers
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)
            ]
            print(f"STREAM_HANDLER_COUNT={len(stream_handlers)}")

            for sample in timeout_sampler.TimeoutSampler(
                wait_timeout=1, sleep=0, func=lambda: True, print_func_log=False
            ):
                if sample:
                    break
            messages = [record.getMessage() for record in preexisting_handler.records]
            print(f"HAS_FALLBACK_WARNING={any('falling back to console logging' in m for m in messages)}")
            print(f"HAS_WAITING={any('Waiting for' in m for m in messages)}")
            print(f"HAS_SUCCEEDED={any('succeeded after' in m for m in messages)}")
            """
        )
        result = self._run_sampler_subprocess(code=code, tmp_path=tmp_path, env_log_file=str(env_log_file))

        # The pre-existing application handler survives the failed env-file setup and keeps receiving records.
        assert "PREEXISTING_PRESENT=True" in result.stdout
        assert "HANDLER_TYPES=['ListHandler', 'StreamHandler']" in result.stdout
        # Exactly one console handler: the fallback did not duplicate it.
        assert "STREAM_HANDLER_COUNT=1" in result.stdout
        assert "HAS_FALLBACK_WARNING=True" in result.stdout
        assert "HAS_WAITING=True" in result.stdout
        assert "HAS_SUCCEEDED=True" in result.stdout
        assert not env_log_file.exists()

    # ------------------------------------------------------- log_file argument

    @pytest.mark.parametrize(
        "as_path, func, exceptions_dict, expected_line, expect_timeout",
        [
            pytest.param(False, lambda: True, None, "succeeded after", False, id="str_success"),
            pytest.param(True, lambda: True, None, "succeeded after", False, id="path_success"),
            pytest.param(False, _raise_value_error, {ConnectionError: []}, "failed after", True, id="str_failure"),
            pytest.param(True, _raise_value_error, {ConnectionError: []}, "failed after", True, id="path_failure"),
            pytest.param(
                False,
                _raise_connection_error,
                {ConnectionError: []},
                "timed out after",
                True,
                id="str_timeout",
            ),
            pytest.param(
                True,
                _raise_connection_error,
                {ConnectionError: []},
                "timed out after",
                True,
                id="path_timeout",
            ),
        ],
    )
    def test_log_file_writes_outcome_lines(
        self,
        tmp_path: Path,
        as_path: bool,
        func: Callable,
        exceptions_dict: ExceptionsDict | None,
        expected_line: str,
        expect_timeout: bool,
    ) -> None:
        log_file = tmp_path / "outcome.log"
        sampler = TimeoutSampler(
            wait_timeout=0.2 if expect_timeout else 1,
            sleep=0,
            func=func,
            exceptions_dict=exceptions_dict,
            print_func_log=False,
            log_file=log_file if as_path else str(log_file),
        )

        with pytest.raises(TimeoutExpiredError) if expect_timeout else nullcontext():
            for sample in sampler:
                if sample:
                    break

        content = log_file.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert expected_line in content

    @pytest.mark.parametrize("as_path", [pytest.param(False, id="str"), pytest.param(True, id="path")])
    def test_file_handler_closed_after_break(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, as_path: bool
    ) -> None:
        log_file = tmp_path / "closed.log"
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        created_loggers = self._spy_iter_file_loggers(monkeypatch=monkeypatch)
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_file if as_path else str(log_file),
        )
        for sample in sampler:
            if sample:
                break

        assert len(opened_handlers) == 1
        assert len(created_loggers) == 1
        assert opened_handlers[0].stream is None
        assert created_loggers[0]._file_handler is None

    def test_file_handler_closed_after_timeout(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        log_file = tmp_path / "closed-timeout.log"
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        created_loggers = self._spy_iter_file_loggers(monkeypatch=monkeypatch)
        sampler = TimeoutSampler(
            wait_timeout=0.2,
            sleep=0,
            func=lambda: False,
            print_func_log=False,
            log_file=log_file,
        )

        def _run_until_timeout() -> None:
            for _ in sampler:
                continue

        with pytest.raises(TimeoutExpiredError):
            _run_until_timeout()

        assert len(opened_handlers) == 1
        assert len(created_loggers) == 1
        assert opened_handlers[0].stream is None
        assert created_loggers[0]._file_handler is None

    @pytest.mark.parametrize(
        "rel_path, open_fails",
        [
            pytest.param("lazy.log", False, id="existing_parent_dir"),
            pytest.param("missing_dir/lazy.log", True, id="missing_parent_dir"),
        ],
    )
    def test_log_file_opened_lazily(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        rel_path: str,
        open_fails: bool,
    ) -> None:
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        # LOGGER does not propagate: capture via a direct handler — caplog needs pytest 9 for that.
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        log_path = tmp_path / rel_path
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_path,
        )

        # Construction opens no file and attaches no file handler to the sampler's logger.
        assert not log_path.exists()
        assert opened_handlers == []

        try:
            for sample in sampler:
                if sample:
                    break
            console_messages = [record.getMessage() for record in console_handler.records]
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        if open_fails:
            # Unwritable path: a warning is logged and polling still completes without raising OSError.
            assert any("Failed to open log_file" in msg for msg in console_messages)
            assert not log_path.exists()
        else:
            assert log_path.exists()
            assert "Waiting for" in log_path.read_text(encoding="utf-8")
        assert any("succeeded after" in msg for msg in console_messages)
        assert all(handler not in sampler._logger.handlers for handler in opened_handlers)

    def test_log_file_external_rotation_reopens_file(self, tmp_path: Path) -> None:
        log_path = tmp_path / "active.log"
        rotated_path = tmp_path / "rotated.log"
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_path,
        )

        iterator = iter(sampler)
        assert next(iterator)  # Startup line is flushed to the active file.
        os.replace(src=log_path, dst=rotated_path)  # External rotation (logrotate-style rename)
        iterator.close()  # Success outcome is logged after the rotation.

        assert "Waiting for" in rotated_path.read_text(encoding="utf-8")
        active_content = log_path.read_text(encoding="utf-8")
        assert "succeeded after" in active_content
        assert "Waiting for" not in active_content

    def test_iterating_same_sampler_twice_appends_and_closes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log_file = tmp_path / "twice.log"
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        created_loggers = self._spy_iter_file_loggers(monkeypatch=monkeypatch)
        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_file,
        )
        for _ in range(2):
            for sample in sampler:
                if sample:
                    break
            assert all(handler.stream is None for handler in opened_handlers)
            assert all(iter_logger._file_handler is None for iter_logger in created_loggers)

        assert len(opened_handlers) == 2
        assert len(created_loggers) == 2
        content = log_file.read_text(encoding="utf-8")
        assert content.count("Waiting for") == 2
        assert content.count("succeeded after") == 2

    def test_log_file_isolation_between_samplers(self, tmp_path: Path) -> None:
        loggers_before = set(LOGGERS)
        a_log = tmp_path / "a.log"
        b_log = tmp_path / "b.log"
        sampler_a = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            log_context="sampler-a",
            print_func_log=False,
            log_file=a_log,
        )
        sampler_b = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            log_context="sampler-b",
            print_func_log=False,
            log_file=b_log,
        )

        # Interleave: start both generators before finishing either.
        iter_a = iter(sampler_a)
        iter_b = iter(sampler_b)
        assert next(iter_a)
        assert next(iter_b)
        for sample in iter_a:
            if sample:
                break
        for sample in iter_b:
            if sample:
                break
        # Close explicitly: the local iterator references keep generators alive past the asserts.
        iter_a.close()
        iter_b.close()

        a_content = a_log.read_text(encoding="utf-8")
        b_content = b_log.read_text(encoding="utf-8")
        assert "sampler-a succeeded after" in a_content
        assert "sampler-b" not in a_content
        assert "sampler-b succeeded after" in b_content
        assert "sampler-a" not in b_content
        # Per-sampler file loggers are not registered in simple_logger's registry.
        assert "timeout_sampler" in loggers_before
        assert set(LOGGERS) == loggers_before

    @pytest.mark.parametrize("as_path", [pytest.param(False, id="str"), pytest.param(True, id="path")])
    def test_retry_decorator_log_file(self, tmp_path: Path, as_path: bool) -> None:
        log_file = tmp_path / "retry.log"

        @retry(
            wait_timeout=1,
            sleep=0,
            print_func_log=False,
            log_file=log_file if as_path else str(log_file),
        )
        def eventually_true():
            return True

        eventually_true()

        content = log_file.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "succeeded after" in content

    def test_retry_repeated_calls_append_without_handler_leaks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        log_file = tmp_path / "retry-repeated.log"
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        created_loggers = self._spy_iter_file_loggers(monkeypatch=monkeypatch)

        @retry(wait_timeout=1, sleep=0, print_func_log=False, log_file=log_file)
        def eventually_true():
            return True

        eventually_true()
        eventually_true()

        assert len(created_loggers) == 2
        assert len(opened_handlers) == 2
        assert all(handler.stream is None for handler in opened_handlers)
        assert all(iter_logger._file_handler is None for iter_logger in created_loggers)
        content = log_file.read_text(encoding="utf-8")
        assert content.count("Waiting for") == 2
        assert content.count("succeeded after") == 2

    # -------------------------------------------------------- logger argument

    @pytest.mark.parametrize(
        "func, exceptions_dict, expected_level, expected_line, expect_timeout, wait_timeout",
        [
            pytest.param(lambda: True, None, logging.INFO, "succeeded after", False, 1, id="stdlib_success_info"),
            pytest.param(
                _raise_value_error,
                {ConnectionError: []},
                logging.ERROR,
                "failed after",
                True,
                1,
                id="stdlib_failure_error",
            ),
            pytest.param(
                _raise_connection_error,
                {ConnectionError: []},
                logging.ERROR,
                "timed out after",
                True,
                0.2,
                id="stdlib_timeout_error",
            ),
        ],
    )
    def test_custom_stdlib_logger_outcomes(
        self,
        func: Callable,
        exceptions_dict: ExceptionsDict | None,
        expected_level: int,
        expected_line: str,
        expect_timeout: bool,
        wait_timeout: float,
    ) -> None:
        stdlib_logger, handler = self._make_stdlib_logger(name="test_stdlib_outcomes")
        assert not hasattr(stdlib_logger, "success")

        with pytest.raises(TimeoutExpiredError) if expect_timeout else nullcontext():
            for sample in TimeoutSampler(
                wait_timeout=wait_timeout,
                sleep=0,
                func=func,
                exceptions_dict=exceptions_dict,
                print_func_log=False,
                logger=stdlib_logger,
            ):
                if sample:
                    break

        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert any("Waiting for" in msg for msg in info_messages)
        outcome_messages = self._messages_at_level(handler=handler, level=expected_level)
        assert any(expected_line in msg for msg in outcome_messages)

    def test_custom_logger_logs_callable_filter_warning(self) -> None:
        stdlib_logger, handler = self._make_stdlib_logger(name="test_stdlib_filter_warning")

        def _run_until_error() -> None:
            for _ in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [lambda exc: exc.missing_attribute >= 500]},
                print_log=False,
                logger=stdlib_logger,
                status=502,
            ):
                continue

        with pytest.raises(TimeoutExpiredError):
            _run_until_error()

        warning_messages = self._messages_at_level(handler=handler, level=logging.WARNING)
        assert any("Callable filter" in msg for msg in warning_messages)

    def test_falsy_custom_logger_receives_callable_filter_warning(self) -> None:
        falsy_logger = _FalsyLogger(name="test_falsy_logger")
        assert not falsy_logger

        def _run_until_error() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=self._raise_status_error,
                exceptions_dict={StatusError: [lambda exc: exc.missing_attribute >= 500]},
                print_log=False,
                logger=falsy_logger,
                status=502,
            ):
                continue

        module_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=module_handler)
        try:
            with pytest.raises(TimeoutExpiredError):
                _run_until_error()

            assert any("Callable filter" in msg for msg in falsy_logger.warning_messages)
            assert not [record for record in module_handler.records if "Callable filter" in record.getMessage()]
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=module_handler)

    def test_custom_logger_logs_redaction_warning_on_circular_reference(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        stdlib_logger, handler = self._make_stdlib_logger(name="test_stdlib_redaction_warning")
        circular: dict = {}
        circular["self"] = circular
        # Keep recursing past the depth guard so the real RecursionError path runs.
        monkeypatch.setattr(TimeoutSampler, "_MAX_REDACT_DEPTH", 5000)

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda **kwargs: True,
            print_func_log=True,
            print_func_args=True,
            logger=stdlib_logger,
            data=circular,
        ):
            if sample:
                break

        warning_messages = self._messages_at_level(handler=handler, level=logging.WARNING)
        assert any("circular reference" in msg for msg in warning_messages)

    def test_simple_logger_instance_success_level(self) -> None:
        sl_logger = get_logger(name="test_simple_logger_success")
        handler = _ListHandler()
        sl_logger.addHandler(hdlr=handler)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                logger=sl_logger,
            ):
                if sample:
                    break

            assert SUCCESS == 32
            success_messages = self._messages_at_level(handler=handler, level=SUCCESS)
            assert any("succeeded after" in msg for msg in success_messages)
        finally:
            # get_logger() caches instances: drop our handler so repeated runs in the same
            # process never accumulate stale handlers/records.
            sl_logger.removeHandler(hdlr=handler)

    def test_custom_logger_success_param_named_message(self) -> None:
        custom_logger = _MessageParamSuccessLogger(name="test_success_message_param")
        handler = _ListHandler()
        custom_logger.addHandler(hdlr=handler)

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            logger=custom_logger,
        ):
            if sample:
                break

        assert any("succeeded after" in msg for msg in custom_logger.success_messages)
        # .success() handled the message — the .info() fallback never fired.
        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert not [msg for msg in info_messages if "succeeded after" in msg]

    def test_incompatible_success_signature_falls_back_to_info(self) -> None:
        custom_logger = _ZeroArgSuccessLogger(name="test_zero_arg_success")
        handler = _ListHandler()
        custom_logger.addHandler(hdlr=handler)

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            logger=custom_logger,
        ):
            if sample:
                break

        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert any("succeeded after" in msg for msg in info_messages)

    def test_name_only_init_logger_subclass_writes_log_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        log_file = tmp_path / "name-only-init.log"
        monkeypatch.setattr(
            timeout_sampler,
            "LOGGER",
            _NameOnlyInitLogger(name="test_name_only_logger"),
        )

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_file,
        ):
            if sample:
                break

        content = log_file.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "succeeded after" in content

    def test_retry_decorator_with_custom_logger(self) -> None:
        stdlib_logger, handler = self._make_stdlib_logger(name="test_stdlib_retry")

        @retry(wait_timeout=1, sleep=0, print_func_log=False, logger=stdlib_logger)
        def eventually_true():
            return True

        eventually_true()

        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert any("succeeded after" in msg for msg in info_messages)

    def test_retry_forwards_logger_and_log_file_kwargs_to_func(self) -> None:
        @retry(wait_timeout=1, sleep=0, print_log=False)
        def fn(logger: str | None = None, log_file: str | None = None) -> tuple[str | None, str | None]:
            return (logger, log_file)

        # Call-site logger/log_file kwargs belong to func — the decorator must not consume them.
        assert fn(logger="app-logger", log_file="app.log") == ("app-logger", "app.log")

    def test_retry_log_file_does_not_shadow_call_log_file_kwarg(self, tmp_path: Path) -> None:
        sampler_log = tmp_path / "sampler.log"

        @retry(wait_timeout=1, sleep=0, print_func_log=False, log_file=sampler_log)
        def fn(log_file: str | None = None) -> str | None:
            return log_file

        assert fn(log_file="target.log") == "target.log"
        assert not (tmp_path / "target.log").exists()

        content = sampler_log.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "succeeded after" in content

    # ------------------------------------------------------ __init__ validation

    def test_log_file_and_logger_are_mutually_exclusive(self, tmp_path: Path) -> None:
        custom_logger = logging.getLogger(name="test_exclusive")

        with pytest.raises(ValueError, match="Cannot specify both"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_log=False,
                log_file=str(tmp_path / "unused.log"),
                logger=custom_logger,
            )

        @retry(
            wait_timeout=1,
            sleep=0,
            print_log=False,
            log_file=str(tmp_path / "unused-retry.log"),
            logger=custom_logger,
        )
        def decorated():
            return True

        with pytest.raises(ValueError, match="Cannot specify both"):
            decorated()

    @pytest.mark.parametrize(
        "invalid_log_file, expected_error, expected_match",
        [
            pytest.param("", ValueError, r"log_file must be a non-empty path", id="log_file_empty"),
            pytest.param("   ", ValueError, r"log_file must be a non-empty path", id="log_file_whitespace"),
            pytest.param("\t\n", ValueError, r"log_file must be a non-empty path", id="log_file_tab_newline"),
            pytest.param(
                "/tmp/bad\x00path.log",
                ValueError,
                r"log_file must be a non-empty path",
                id="log_file_nul_character",
            ),
            pytest.param(123, TypeError, r"log_file must be a str or os.PathLike", id="log_file_int"),
            pytest.param(True, TypeError, r"log_file must be a str or os.PathLike", id="log_file_bool"),
            pytest.param(b"/tmp/x.log", TypeError, r"log_file must be a str or os.PathLike", id="log_file_bytes"),
            pytest.param(
                _BytesPathLike(),
                TypeError,
                r"log_file must represent a string path",
                id="log_file_pathlike_bytes",
            ),
        ],
    )
    def test_invalid_log_file_raises(
        self,
        invalid_log_file: object,
        expected_error: type[Exception],
        expected_match: str,
    ) -> None:
        with pytest.raises(expected_error, match=expected_match):
            TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_log=False,
                log_file=invalid_log_file,
            )

    @pytest.mark.parametrize(
        "invalid_logger",
        [
            pytest.param("not-a-logger", id="logger_string"),
            pytest.param(123, id="logger_int"),
            pytest.param(object(), id="logger_object"),
        ],
    )
    def test_invalid_logger_raises(self, invalid_logger: object) -> None:
        with pytest.raises(TypeError, match=r"logger must be a logging\.Logger"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_log=False,
                logger=invalid_logger,
            )

    def test_invalid_exceptions_dict_with_log_file_creates_no_file(self, tmp_path: Path) -> None:
        log_file = tmp_path / "never-created.log"
        with pytest.raises(TypeError, match="exceptions_dict must be a dict"):
            TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                exceptions_dict="not-a-dict",
                print_log=False,
                log_file=log_file,
            )

        assert not log_file.exists()
        assert list(tmp_path.iterdir()) == []

    # ------------------------------------------ Qodo review fixes (log file support)

    def test_open_file_handler_falls_back_to_safe_watched_handler(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(timeout_sampler, "_RotatingFileHandler", None)
        log_path = tmp_path / "safe-watched.log"
        handler = timeout_sampler._open_file_handler(log_file=str(log_path))
        try:
            assert isinstance(handler, timeout_sampler._SafeWatchedFileHandler)
            assert handler.stream is not None
        finally:
            handler.close()

        assert handler.stream is None

    def test_safe_watched_file_handler_emit_oserror_does_not_crash_polling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(timeout_sampler, "_RotatingFileHandler", None)
        log_path = tmp_path / "poll.log"
        handled_errors: list[logging.LogRecord] = []
        reopen_calls: list[int] = []
        original_open = timeout_sampler._open_file_handler

        def _spy_open(log_file: str) -> logging.FileHandler:
            handler = original_open(log_file=log_file)
            original_handle_error = handler.handleError
            # _SafeWatchedFileHandler API — typed as FileHandler, hence the mypy ignore.
            original_reopen = handler.reopenIfNeeded  # type: ignore[attr-defined]

            def _spy_handle_error(record: logging.LogRecord) -> None:
                handled_errors.append(record)
                original_handle_error(record=record)

            def _failing_reopen() -> None:
                reopen_calls.append(1)
                if len(reopen_calls) >= 2:
                    raise OSError("simulated reopen failure")
                original_reopen()

            monkeypatch.setattr(handler, "handleError", _spy_handle_error)
            monkeypatch.setattr(handler, "reopenIfNeeded", _failing_reopen)
            return handler

        monkeypatch.setattr("timeout_sampler._open_file_handler", _spy_open)

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_path,
        ):
            if sample:
                break

        # The OSError raised while reopening during the second emit was routed to handleError;
        # polling completed cleanly without the exception escaping.
        assert len(reopen_calls) == 2
        assert handled_errors
        assert any("succeeded after" in record.getMessage() for record in handled_errors)
        assert "Waiting for" in log_path.read_text(encoding="utf-8")

    def test_keyword_only_msg_success_recorded_as_success(self) -> None:
        custom_logger = _KeywordOnlyMsgSuccessLogger(name="test_keyword_only_success")
        handler = _ListHandler()
        custom_logger.addHandler(hdlr=handler)

        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            logger=custom_logger,
        ):
            if sample:
                break

        assert any("succeeded after" in msg for msg in custom_logger.success_messages)
        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert not [msg for msg in info_messages if "succeeded after" in msg]

    def test_success_body_type_error_not_masked_by_info_fallback(self) -> None:
        custom_logger = _SuccessRaisesTypeErrorLogger(name="test_success_raises_type_error")
        handler = _ListHandler()
        custom_logger.addHandler(hdlr=handler)

        iterator = iter(
            TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                logger=custom_logger,
            )
        )
        assert next(iterator)
        with pytest.raises(TypeError, match="success-body-type-error"):
            iterator.close()

        # The body TypeError propagated — it was not retried as an .info() fallback message.
        info_messages = self._messages_at_level(handler=handler, level=logging.INFO)
        assert not [msg for msg in info_messages if "succeeded after" in msg]

    def test_iter_file_logger_does_not_clear_manager_cache(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clear_cache_calls: list[str] = []
        original_clear_cache = logging.Logger.manager._clear_cache  # type: ignore[attr-defined]

        def _spy_clear_cache() -> None:
            clear_cache_calls.append("cleared")
            original_clear_cache()

        monkeypatch.setattr(logging.Logger.manager, "_clear_cache", _spy_clear_cache)

        # Control: setLevel() goes through the manager cache, so the spy is wired up.
        timeout_sampler.LOGGER.setLevel(level=timeout_sampler.LOGGER.level)
        assert clear_cache_calls
        clear_cache_calls.clear()

        sampler = TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            print_log=False,
            log_file=tmp_path / "no-cache-clear.log",
        )

        # Constructing AND iterating leave the shared manager cache alone: the per-iterator
        # file logger assigns .level directly instead of calling setLevel().
        for sample in sampler:
            if sample:
                break

        assert not clear_cache_calls
        assert (tmp_path / "no-cache-clear.log").exists()

    @pytest.mark.skipif(
        timeout_sampler._RotatingFileHandler is None,
        reason="MultiProcessRotatingFileHandler is not available in python-simple-logger",
    )
    def test_rotating_file_handler_uses_delay_false(self, tmp_path: Path) -> None:
        log_path = tmp_path / "delay-false.log"
        handler = timeout_sampler._open_file_handler(log_file=str(log_path))
        try:
            assert isinstance(handler, timeout_sampler._RotatingFileHandler)
            # delay=False keeps the stream open across emits, preserving group/ACL ownership on rollover.
            assert handler.delay is False
            assert handler.stream is not None
        finally:
            handler.close()

    @pytest.mark.parametrize(
        "mechanism",
        [
            pytest.param("threshold", id="threshold"),
            pytest.param("filter", id="filter"),
        ],
    )
    def test_console_handler_threshold_and_filters_preserved(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mechanism: str,
    ) -> None:
        log_path = tmp_path / "console-gating.log"
        console_handler = timeout_sampler.LOGGER.handlers[0]
        assert isinstance(console_handler, logging.StreamHandler)
        assert not isinstance(console_handler, logging.FileHandler)
        emitted_records: list[logging.LogRecord] = []
        original_emit = console_handler.emit

        def _spy_emit(record: logging.LogRecord) -> None:
            emitted_records.append(record)
            original_emit(record=record)

        monkeypatch.setattr(console_handler, "emit", _spy_emit)
        original_level = console_handler.level
        added_filter: logging.Filter | None = None
        try:
            if mechanism == "threshold":
                console_handler.setLevel(level=logging.ERROR)
            else:
                added_filter = _DenyInfoFilter()
                console_handler.addFilter(filter=added_filter)

            def _run_until_failed() -> None:
                for _ in TimeoutSampler(
                    wait_timeout=1,
                    sleep=0,
                    func=_raise_value_error,
                    exceptions_dict={ConnectionError: []},
                    print_func_log=False,
                    log_file=log_path,
                ):
                    continue

            with pytest.raises(TimeoutExpiredError):
                _run_until_failed()
        finally:
            console_handler.setLevel(level=original_level)
            if added_filter is not None:
                console_handler.removeFilter(filter=added_filter)

        # The console handler object is reused by the file logger: its threshold/filter gates console output.
        emitted_levels = [record.levelno for record in emitted_records]
        assert logging.INFO not in emitted_levels
        assert any(record.levelno == logging.ERROR for record in emitted_records)
        assert any("failed after" in record.getMessage() for record in emitted_records)
        # The file handler is separate — it still receives the INFO startup and the outcome record.
        content = log_path.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "failed after" in content

    def test_open_file_handler_value_error_warns_and_completes_polling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _raise_value_error_open(log_file: str) -> logging.FileHandler:
            raise ValueError("simulated invalid path")

        monkeypatch.setattr("timeout_sampler._open_file_handler", _raise_value_error_open)
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        log_path = tmp_path / "never-opened.log"
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            console_messages = [record.getMessage() for record in console_handler.records]
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        # A ValueError while opening the log file at iteration start is downgraded to a warning;
        # polling still completes.
        assert any("Failed to open log_file" in msg for msg in console_messages)
        assert any("simulated invalid path" in msg for msg in console_messages)
        assert any("succeeded after" in msg for msg in console_messages)
        assert not log_path.exists()

    def test_duplicate_filter_state_does_not_leak_into_log_file(self, tmp_path: Path) -> None:
        # Sampler A runs console-only (no log_file): its records flow through LOGGER's
        # logger-level and console-handler DuplicateFilters.
        for _ in range(2):
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                log_context="dup-source",
                print_func_log=False,
            ):
                if sample:
                    break
        # Identical consecutive records leave the console DuplicateFilter with a pending
        # "repeated N times" annotation for the next differing record.
        for _ in range(3):
            timeout_sampler.LOGGER.info(msg="dup-source repeated message")

        b_log = tmp_path / "b.log"
        for sample in TimeoutSampler(
            wait_timeout=1,
            sleep=0,
            func=lambda: True,
            log_context="dup-check",
            print_func_log=False,
            log_file=b_log,
        ):
            if sample:
                break

        # The per-iterator file logger is isolated: no dedup annotations, no sampler-A messages.
        content = b_log.read_text(encoding="utf-8")
        assert "[DuplicateFilter:" not in content
        assert "dup-source" not in content
        assert content.count("Waiting for") == 1
        assert content.count("dup-check succeeded after") == 1

    def test_logger_disabled_suppresses_console_not_file(self, tmp_path: Path) -> None:
        log_path = tmp_path / "disabled.log"
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        original_disabled = timeout_sampler.LOGGER.disabled
        timeout_sampler.LOGGER.disabled = True
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            console_records = list(console_handler.records)
        finally:
            timeout_sampler.LOGGER.disabled = original_disabled
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        # LOGGER.disabled gates the console chain; the isolated file logger still writes.
        assert console_records == []
        content = log_path.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "succeeded after" in content

    def test_logger_level_filter_applied_to_console_and_file(self, tmp_path: Path) -> None:
        log_path = tmp_path / "deny-all.log"
        deny_all = _DenyAllFilter()
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        timeout_sampler.LOGGER.addFilter(filter=deny_all)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            console_records = list(console_handler.records)
        finally:
            timeout_sampler.LOGGER.removeFilter(filter=deny_all)
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        # A logger-level filter returning False gates the console chain AND the file records.
        assert console_records == []
        content = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        assert "Waiting for" not in content
        assert "succeeded after" not in content

    def test_redacting_filter_masks_credentials_in_console_and_file(self, tmp_path: Path) -> None:
        log_path = tmp_path / "redact.log"
        console_handler = _ListHandler()
        redacting_filter = RedactingFilter(patterns=["password", "token"])
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        timeout_sampler.LOGGER.addFilter(filter=redacting_filter)

        def _raise_credential_error() -> NoReturn:
            raise ValueError("auth failed with password=supersecret123")  # pragma: allowlist secret

        def _run_until_timeout() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=_raise_credential_error,
                print_func_log=False,
                log_file=log_path,
            ):
                continue

        try:
            with pytest.raises(TimeoutExpiredError):
                _run_until_timeout()
            console_text = "\n".join(record.getMessage() for record in console_handler.records)
        finally:
            timeout_sampler.LOGGER.removeFilter(filter=redacting_filter)
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        file_text = log_path.read_text(encoding="utf-8")
        for text, label in ((console_text, "console"), (file_text, "file")):
            assert "*****" in text, f"Credentials should be masked in {label} output"
            assert "supersecret123" not in text, (
                f"Raw credentials must not appear in {label} output"
            )  # pragma: allowlist secret
        assert "timed out after" in file_text

    def test_custom_handler_positional_only_handle_param(self, tmp_path: Path) -> None:
        log_path = tmp_path / "positional-only.log"
        custom_handler = _PositionalOnlyHandleHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=custom_handler)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            captured = list(custom_handler.records)
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=custom_handler)

        # .handle(record) is passed positionally: a positional-only 'rec' parameter must not raise TypeError.
        messages = [record.getMessage() for record in captured]
        assert any("Waiting for" in msg for msg in messages)
        assert any("succeeded after" in msg for msg in messages)
        assert "succeeded after" in log_path.read_text(encoding="utf-8")

    def test_logging_disable_mid_poll_stops_file_writes(self, tmp_path: Path) -> None:
        log_path = tmp_path / "mute.log"
        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
                log_context="mute-test",
            )
        )
        assert next(iterator)  # Startup line is flushed before logging.disable() takes effect.
        try:
            logging.disable(level=logging.CRITICAL)
            iterator.close()
        finally:
            logging.disable(level=logging.NOTSET)

        content = log_path.read_text(encoding="utf-8")
        assert "Waiting for" in content
        assert "mute-test succeeded after" not in content

    @pytest.mark.parametrize(
        "rel_path",
        [
            pytest.param("source-loc.log", id="normal_success"),
            pytest.param("missing_dir/source-loc.log", id="file_open_failure"),
        ],
    )
    def test_console_records_carry_real_source_location(self, tmp_path: Path, rel_path: str) -> None:
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        log_path = tmp_path / rel_path
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            captured = list(console_handler.records)
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        assert captured
        for record in captured:
            # Real caller info from timeout_sampler, not the findCaller fallback (OS-independent).
            assert Path(record.pathname).parts[-2:] == ("timeout_sampler", "__init__.py")
            assert record.pathname != "(unknown file)"
            assert record.lineno > 0
            assert record.funcName == "__iter__"

    def test_root_file_handler_same_path_does_not_duplicate_file_logs(self, tmp_path: Path) -> None:
        log_path = tmp_path / "dedup.log"
        root_file_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root = logging.getLogger()
        root.addHandler(hdlr=root_file_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
                log_context="dedup-test",
            ):
                if sample:
                    break
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=root_file_handler)
            root_file_handler.close()

        content = log_path.read_text(encoding="utf-8")
        assert content.count("Waiting for") == 1
        assert content.count("dedup-test succeeded after") == 1

    def test_last_resort_receives_file_open_failure_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        log_path = tmp_path / "missing_dir" / "out.log"
        original_handlers = list(timeout_sampler.LOGGER.handlers)
        original_propagate = timeout_sampler.LOGGER.propagate
        last_resort_handler = _ListHandler()
        last_resort_handler.setLevel(level=logging.WARNING)
        for handler in original_handlers:
            timeout_sampler.LOGGER.removeHandler(hdlr=handler)
        timeout_sampler.LOGGER.propagate = False
        monkeypatch.setattr(logging, "lastResort", last_resort_handler)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            captured = list(last_resort_handler.records)
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            for handler in original_handlers:
                timeout_sampler.LOGGER.addHandler(hdlr=handler)

        # No handlers on LOGGER: the file-open failure warning falls through to logging.lastResort.
        assert any("Failed to open log_file" in record.getMessage() for record in captured)

    def test_propagate_true_delivers_records_to_root_handlers(self, tmp_path: Path) -> None:
        log_path = tmp_path / "missing_dir" / "propagate.log"
        root_handler = _ListHandler()
        root = logging.getLogger()
        root.addHandler(hdlr=root_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            root_messages = [record.getMessage() for record in root_handler.records]
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=root_handler)

        # Both the file-open failure warning and the normal poll/outcome logs reach the root handler.
        assert any("Failed to open log_file" in msg for msg in root_messages)
        assert any("Waiting for" in msg for msg in root_messages)
        assert any("succeeded after" in msg for msg in root_messages)
        assert not log_path.exists()

    def test_close_oserror_does_not_mask_timeout_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        log_path = tmp_path / "close-fails.log"
        original_open = timeout_sampler._open_file_handler

        def _spy_open_with_failing_close(log_file: str) -> logging.FileHandler:
            handler = original_open(log_file=log_file)
            original_close = handler.close

            def _close_raising_oserror() -> None:
                # The underlying stream is closed first: no file descriptors leak in this test.
                original_close()
                raise OSError("disk full on close")

            monkeypatch.setattr(handler, "close", _close_raising_oserror)
            return handler

        monkeypatch.setattr("timeout_sampler._open_file_handler", _spy_open_with_failing_close)

        def _run_until_timeout() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=lambda: False,
                print_func_log=False,
                log_file=log_path,
            ):
                continue

        # TimeoutExpiredError propagates; the OSError from file_handler.close() is swallowed.
        with pytest.raises(TimeoutExpiredError):
            _run_until_timeout()

        content = log_path.read_text(encoding="utf-8")
        assert "timed out after" in content

    def test_overlapping_iterators_do_not_duplicate_file_logs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        log_path = tmp_path / "overlap.log"
        opened_handlers = self._spy_open_file_handlers(monkeypatch=monkeypatch)
        sampler = TimeoutSampler(
            wait_timeout=2,
            sleep=0,
            func=lambda: True,
            print_func_log=False,
            log_file=log_path,
            log_context="overlap",
        )

        it1 = iter(sampler)
        it2 = iter(sampler)
        assert next(it1)
        assert next(it2)
        it1.close()
        it2.close()

        # Each iterator writes its own startup+outcome pair exactly once to the shared file.
        assert len(opened_handlers) == 2
        assert all(handler.stream is None for handler in opened_handlers)
        content = log_path.read_text(encoding="utf-8")
        assert content.count("Waiting for") == 2
        assert content.count("overlap succeeded after") == 2

    def test_ancestor_file_handler_redaction_without_duplication(self, tmp_path: Path) -> None:
        # Finding #1: a root FileHandler on the same path keeps its handler-level redaction,
        # and the outcome line reaches the file exactly once (the per-iteration handler defers).
        log_path = tmp_path / "ancestor-redact.log"
        root_file_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root_file_handler.addFilter(filter=RedactingFilter(patterns=["password"]))
        root = logging.getLogger()
        root.addHandler(hdlr=root_file_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True

        def _raise_password_error() -> NoReturn:
            raise ValueError("password=rootsecret99")  # pragma: allowlist secret

        def _run_until_failure() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=_raise_password_error,
                print_func_log=False,
                log_file=log_path,
                exceptions_dict={},
            ):
                continue

        try:
            with pytest.raises(TimeoutExpiredError):
                _run_until_failure()
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=root_file_handler)
            root_file_handler.close()

        content = log_path.read_text(encoding="utf-8")
        assert "rootsecret99" not in content
        assert "*****" in content
        assert content.count("failed after") == 1

    def test_lowering_logger_level_mid_poll_admits_outcome_in_file(self, tmp_path: Path) -> None:
        # Finding #3: the level gate is evaluated per event, so a mid-poll level drop
        # admits the outcome line while the startup line stays dropped.
        log_path = tmp_path / "level-drop.log"
        original_level = timeout_sampler.LOGGER.level
        timeout_sampler.LOGGER.setLevel(level=logging.ERROR)
        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
                log_context="level-drop",
            )
        )
        try:
            assert next(iterator)  # Startup INFO (20) is below ERROR (40) — dropped.
            timeout_sampler.LOGGER.setLevel(level=logging.INFO)
            iterator.close()  # SUCCESS (32) now clears the INFO (20) threshold.
        finally:
            timeout_sampler.LOGGER.setLevel(level=original_level)

        content = log_path.read_text(encoding="utf-8")
        assert "Waiting for" not in content
        assert "level-drop succeeded after" in content

    def test_file_handled_records_skip_last_resort(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Finding #4: when log_file handled the record, logging.lastResort must not receive a copy.
        log_path = tmp_path / "file-only.log"
        original_handlers = list(timeout_sampler.LOGGER.handlers)
        original_propagate = timeout_sampler.LOGGER.propagate
        last_resort_handler = _ListHandler()
        last_resort_handler.setLevel(level=logging.WARNING)
        for handler in original_handlers:
            timeout_sampler.LOGGER.removeHandler(hdlr=handler)
        timeout_sampler.LOGGER.propagate = False
        monkeypatch.setattr(logging, "lastResort", last_resort_handler)

        def _raise_boom() -> NoReturn:
            raise ValueError("boom")

        def _run_until_failure() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=_raise_boom,
                print_func_log=False,
                log_file=log_path,
                exceptions_dict={},
            ):
                continue

        try:
            with pytest.raises(TimeoutExpiredError):
                _run_until_failure()
            captured = list(last_resort_handler.records)
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            for handler in original_handlers:
                timeout_sampler.LOGGER.addHandler(hdlr=handler)

        assert "failed after" in log_path.read_text(encoding="utf-8")
        assert captured == []

    def test_stateful_logger_filter_runs_once_per_event(self, tmp_path: Path) -> None:
        # Finding #5: logger-level filters run once per event; file and console share the verdict.
        log_path = tmp_path / "stateful-filter.log"
        console_handler = _ListHandler()
        stateful_filter = _StatefulFirstEventFilter()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        timeout_sampler.LOGGER.addFilter(filter=stateful_filter)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
                log_context="stateful-filter",
            ):
                if sample:
                    break
            console_messages = [record.getMessage() for record in console_handler.records]
        finally:
            timeout_sampler.LOGGER.removeFilter(filter=stateful_filter)
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        assert stateful_filter.calls == 2  # startup + outcome — not once per destination.
        file_content = log_path.read_text(encoding="utf-8")
        assert any("Waiting for" in msg for msg in console_messages)
        assert "Waiting for" in file_content
        assert not any("succeeded after" in msg for msg in console_messages)
        assert "succeeded after" not in file_content

    def test_duplicate_filter_subclass_redaction_reaches_file(self, tmp_path: Path) -> None:
        # Finding #6: a DuplicateFilter subclass overriding filter() still runs for file records.
        log_path = tmp_path / "subclass-redact.log"
        redacting_duplicate = _RedactingDuplicateFilter()
        timeout_sampler.LOGGER.addFilter(filter=redacting_duplicate)

        def _raise_token_error() -> NoReturn:
            raise ValueError("token=secretval")  # pragma: allowlist secret

        def _run_until_failure() -> None:
            for _ in TimeoutSampler(
                wait_timeout=0.2,
                sleep=0,
                func=_raise_token_error,
                print_func_log=False,
                log_file=log_path,
                exceptions_dict={},
            ):
                continue

        try:
            with pytest.raises(TimeoutExpiredError):
                _run_until_failure()
        finally:
            timeout_sampler.LOGGER.removeFilter(filter=redacting_duplicate)

        content = log_path.read_text(encoding="utf-8")
        assert "secretval" not in content
        assert "REDACTED" in content

    def test_positional_only_find_caller_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Finding #7: _find_caller passes findCaller args positionally — a positional-only
        # override must not crash polling, and its caller metadata must reach the records.
        log_path = tmp_path / "find-caller.log"

        def pos_only_find_caller(stack_info: bool = False, stacklevel: int = 1, /) -> tuple[str, int, str, None]:
            return ("custom.py", 42, "custom_fn", None)

        monkeypatch.setattr(timeout_sampler.LOGGER, "findCaller", pos_only_find_caller)
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
            ):
                if sample:
                    break
            captured = list(console_handler.records)
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)

        assert captured
        for record in captured:
            assert record.pathname == "custom.py"
            assert record.lineno == 42
            assert record.funcName == "custom_fn"
        assert "succeeded after" in log_path.read_text(encoding="utf-8")

    def test_redacting_filter_redacts_duplicatefilter_quoted_credentials_on_console(self, tmp_path: Path) -> None:
        # Finding #1: RedactingFilter runs after DuplicateFilter, so credentials quoted inside a
        # [DuplicateFilter: ...] console annotation are masked; the file record bypasses DuplicateFilter.
        log_path = tmp_path / "redact-dup.log"
        original_filters = list(timeout_sampler.LOGGER.filters)
        duplicate_filter = DuplicateFilter()
        redacting_filter = RedactingFilter(patterns=["password"])
        timeout_sampler.LOGGER.filters = [duplicate_filter, redacting_filter]
        for _ in range(3):
            # Seeds DuplicateFilter state: the raw credential is stored and repeated twice.
            timeout_sampler.LOGGER.info(msg="password=dupsecret42")  # pragma: allowlist secret
        console_handler = _ListHandler()
        timeout_sampler.LOGGER.addHandler(hdlr=console_handler)
        try:
            for sample in TimeoutSampler(
                wait_timeout=1,
                sleep=0,
                func=lambda: True,
                log_file=log_path,
                log_context="redact-dup",
            ):
                if sample:
                    break
            console_text = "\n".join(record.getMessage() for record in console_handler.records)
        finally:
            timeout_sampler.LOGGER.removeHandler(hdlr=console_handler)
            timeout_sampler.LOGGER.filters = original_filters

        file_text = log_path.read_text(encoding="utf-8")
        assert any("Waiting for" in record.getMessage() for record in console_handler.records)
        assert "dupsecret42" not in console_text  # pragma: allowlist secret
        # The quoted credential was masked — RedactingFilter ran after DuplicateFilter's annotation.
        assert "*****" in console_text
        assert "[DuplicateFilter:" not in file_text
        assert "dupsecret42" not in file_text  # pragma: allowlist secret

    def test_matching_ancestor_file_handler_receives_consecutive_repeated_records(self, tmp_path: Path) -> None:
        # Finding #2: DuplicateFilter drops only console records — a matching ancestor FileHandler
        # on the sampler's path receives both identical startup lines, unannotated.
        log_path = tmp_path / "repeat-check.log"
        root_file_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root = logging.getLogger()
        root.addHandler(hdlr=root_file_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        duplicate_filter = DuplicateFilter()
        timeout_sampler.LOGGER.propagate = True
        timeout_sampler.LOGGER.addFilter(filter=duplicate_filter)
        try:
            for _ in range(2):
                for sample in TimeoutSampler(
                    wait_timeout=1,
                    sleep=0,
                    func=lambda: True,
                    print_func_log=False,
                    log_file=log_path,
                    log_context="repeat-check",
                ):
                    if sample:
                        break
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            timeout_sampler.LOGGER.removeFilter(filter=duplicate_filter)
            root.removeHandler(hdlr=root_file_handler)
            root_file_handler.close()

        content = log_path.read_text(encoding="utf-8")
        assert content.count("Waiting for 1 seconds") == 2  # not dropped by DuplicateFilter
        assert "[DuplicateFilter:" not in content

    def test_rotated_ancestor_handler_does_not_strand_outcome_log(self, tmp_path: Path) -> None:
        # Finding #3: after external rotation the plain ancestor no longer matches the active path,
        # so the sampler's rotation-aware handler reopens the replacement file and writes the outcome.
        log_path = tmp_path / "rotate-ancestor.log"
        rotated_path = tmp_path / "rotate-ancestor.log.1"
        root_file_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root = logging.getLogger()
        root.addHandler(hdlr=root_file_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=lambda: True,
                print_func_log=False,
                log_file=log_path,
                log_context="rotate-ancestor",
            )
        )
        try:
            assert next(iterator)  # Startup reaches the ancestor while it still matches the active file.
            os.replace(src=log_path, dst=rotated_path)
            iterator.close()
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=root_file_handler)
            root_file_handler.close()

        assert "Waiting for" in rotated_path.read_text(encoding="utf-8")
        assert "rotate-ancestor succeeded after" in log_path.read_text(encoding="utf-8")

    def test_rotated_ancestor_handler_preserves_redaction_in_replacement_file(self, tmp_path: Path) -> None:
        # Finding 52ea977f: after external rotation the stale ancestor handler no longer receives records,
        # but its redaction filter must still apply to the record written to the replacement file.
        log_path = tmp_path / "rotate-redact.log"
        rotated_path = tmp_path / "rotate-redact.log.1"
        root_file_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root_file_handler.addFilter(filter=RedactingFilter(patterns=["password"]))
        root = logging.getLogger()
        root.addHandler(hdlr=root_file_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        calls = iter(range(2))

        def func() -> bool:
            if next(calls) == 1:
                raise ValueError("password=rotsecret99")  # pragma: allowlist secret
            return False

        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=func,
                exceptions_dict={},
                log_file=log_path,
                log_context="rotate-redact",
            )
        )
        try:
            assert not next(iterator)  # Startup log written while the ancestor still matches the active file.
            os.replace(src=log_path, dst=rotated_path)
            with pytest.raises(TimeoutExpiredError):
                next(iterator)  # Non-retried failure is logged to the replacement file.
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=root_file_handler)
            root_file_handler.close()

        assert log_path.exists()
        content = log_path.read_text(encoding="utf-8")
        assert "failed after" in content
        assert "*****" in content
        assert "rotsecret99" not in content

    def test_rotated_ancestor_handlers_with_complementary_filters_both_write(self, tmp_path: Path) -> None:
        # Finding 731e9b7c: after rotation, two stale ancestor handlers with complementary level
        # filters must not veto each other — each record still reaches the replacement file via
        # the handler whose filter admits it.
        log_path = tmp_path / "rotate-comp.log"
        rotated_path = tmp_path / "rotate-comp.log.1"
        handler_below_error = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        handler_below_error.addFilter(filter=lambda record: record.levelno < logging.ERROR)
        handler_error_and_up = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        handler_error_and_up.addFilter(filter=lambda record: record.levelno >= logging.ERROR)
        root = logging.getLogger()
        root.addHandler(hdlr=handler_below_error)
        root.addHandler(hdlr=handler_error_and_up)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True

        def fail() -> bool:
            raise ValueError("boom")

        try:
            iterator = iter(
                TimeoutSampler(
                    wait_timeout=2,
                    sleep=0,
                    func=lambda: True,
                    log_file=log_path,
                    log_context="comp-ok",
                )
            )
            assert next(iterator)  # Startup logged while both ancestor handlers are still active.
            os.replace(src=log_path, dst=rotated_path)
            iterator.close()  # SUCCESS is admitted only by the level-below-ERROR handler.

            with pytest.raises(TimeoutExpiredError):
                # ERROR failure is admitted only by the level-at-or-above-ERROR handler.
                list(
                    TimeoutSampler(
                        wait_timeout=2,
                        sleep=0,
                        func=fail,
                        exceptions_dict={},
                        log_file=log_path,
                        log_context="comp-fail",
                    )
                )
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=handler_below_error)
            root.removeHandler(hdlr=handler_error_and_up)
            handler_below_error.close()
            handler_error_and_up.close()

        content = log_path.read_text(encoding="utf-8")
        assert "comp-ok succeeded after" in content
        assert "comp-fail failed after" in content

    def test_rotated_multi_ancestor_handlers_preserve_first_handler_redaction(self, tmp_path: Path) -> None:
        # Finding 153205fb: with two ancestor handlers after rotation, the filter-less second handler
        # must still see the already-masked record, so the replacement file never leaks the secret.
        log_path = tmp_path / "rotate-multi-redact.log"
        rotated_path = tmp_path / "rotate-multi-redact.log.1"
        redacting_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        redacting_handler.addFilter(filter=RedactingFilter(patterns=["password"]))
        plain_handler = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        root = logging.getLogger()
        root.addHandler(hdlr=redacting_handler)
        root.addHandler(hdlr=plain_handler)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        calls = iter(range(2))

        def func() -> bool:
            if next(calls) == 1:
                raise ValueError("password=multirotsecret77")  # pragma: allowlist secret
            return False

        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=func,
                exceptions_dict={},
                log_file=log_path,
                log_context="multi-rot",
            )
        )
        try:
            assert not next(iterator)  # Startup log written while both ancestor handlers are still active.
            os.replace(src=log_path, dst=rotated_path)
            with pytest.raises(TimeoutExpiredError):
                next(iterator)  # Non-retried failure is logged to the replacement file.
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            root.removeHandler(hdlr=redacting_handler)
            root.removeHandler(hdlr=plain_handler)
            redacting_handler.close()
            plain_handler.close()

        assert log_path.exists()
        content = log_path.read_text(encoding="utf-8")
        assert "failed after" in content
        assert "*****" in content
        assert "multirotsecret77" not in content

    def test_rotated_stale_handler_replacement_record_isolated_from_next_handler(self, tmp_path: Path) -> None:
        # Finding 74598acb: after rotation, a stale handler's filter returning a replacement record must
        # not leak into the next stale handler; every stale handler filters the original file_record.
        log_path = tmp_path / "rotate-replace-iso.log"
        rotated_path = tmp_path / "rotate-replace-iso.log.1"

        def set_ctx_tag(record: logging.LogRecord) -> bool:
            record.ctx_tag = "ok"  # type: ignore[attr-defined]
            return True

        def replace_record(record: logging.LogRecord) -> logging.LogRecord:
            return logging.makeLogRecord(  # Replacement record OMITS ctx_tag.
                dict={
                    "name": record.name,
                    "levelno": record.levelno,
                    "levelname": record.levelname,
                    "msg": record.msg,
                    "args": (),
                }
            )

        def require_ctx_tag(record: logging.LogRecord) -> bool:
            return record.ctx_tag == "ok"  # type: ignore[attr-defined]  # AttributeError if fed the replacement.

        handler_one = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        handler_two = logging.FileHandler(filename=log_path, mode="a", encoding="utf-8")
        handler_one.addFilter(filter=replace_record)
        handler_two.addFilter(filter=require_ctx_tag)
        root = logging.getLogger()
        root.addHandler(hdlr=handler_one)
        root.addHandler(hdlr=handler_two)
        original_propagate = timeout_sampler.LOGGER.propagate
        timeout_sampler.LOGGER.propagate = True
        timeout_sampler.LOGGER.addFilter(filter=set_ctx_tag)
        calls = iter(range(2))

        def func() -> bool:
            if next(calls) == 1:
                raise ValueError("boom")
            return False

        iterator = iter(
            TimeoutSampler(
                wait_timeout=2,
                sleep=0,
                func=func,
                exceptions_dict={},
                log_file=log_path,
                log_context="replace-iso",
            )
        )
        try:
            assert not next(iterator)  # Startup log written while both ancestor handlers are still active.
            os.replace(src=log_path, dst=rotated_path)
            with pytest.raises(TimeoutExpiredError):
                # AttributeError from require_ctx_tag must not mask TimeoutExpiredError.
                next(iterator)  # Non-retried failure logged via both stale handlers to the replacement file.
        finally:
            timeout_sampler.LOGGER.propagate = original_propagate
            timeout_sampler.LOGGER.removeFilter(filter=set_ctx_tag)
            root.removeHandler(hdlr=handler_one)
            root.removeHandler(hdlr=handler_two)
            handler_one.close()
            handler_two.close()

        assert log_path.exists()
        content = log_path.read_text(encoding="utf-8")
        assert "replace-iso failed after" in content
