from __future__ import annotations

import copy
import datetime
import functools
import inspect
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from logging.handlers import WatchedFileHandler
from typing import Any, ParamSpec, TypeVar

from simple_logger.logger import get_logger

_FILE_MAX_BYTES: int = 104857600
_FILE_BACKUP_COUNT: int = 20

try:
    from simple_logger.logger import MultiProcessRotatingFileHandler as _RotatingFileHandler
except ImportError:
    _RotatingFileHandler = None

try:
    from simple_logger.logger import DuplicateFilter as _DuplicateFilter
except ImportError:
    _DuplicateFilter = None

try:
    from simple_logger.logger import RedactingFilter as _RedactingFilter
except ImportError:
    _RedactingFilter = None


def _init_module_logger() -> logging.Logger:
    raw_env_log_file = os.environ.get("TIMEOUT_SAMPLER_LOG_FILE")
    env_log_file = raw_env_log_file if raw_env_log_file and raw_env_log_file.strip() else None
    module_logger = logging.getLogger(name=__name__)
    preexisting_handlers = list(module_logger.handlers)
    try:
        configured_logger: logging.Logger = get_logger(name=__name__, filename=env_log_file)
        return configured_logger
    except OSError as exc:
        for handler in list(module_logger.handlers):
            if handler not in preexisting_handlers:
                module_logger.removeHandler(hdlr=handler)
                handler.close()
        fallback_logger: logging.Logger = get_logger(name=__name__)
        fallback_logger.warning(
            msg=(
                f"Failed to configure TIMEOUT_SAMPLER_LOG_FILE {env_log_file!r}: {exc}; falling back to console logging"
            )
        )
        return fallback_logger


LOGGER: logging.Logger = _init_module_logger()

P = ParamSpec("P")
R = TypeVar("R")
_E = TypeVar("_E", bound=Exception)

# A filter for matching exceptions: a substring to match against str(exception) or a callable returning True to ignore.
ExceptionFilter = str | Callable[[Exception], bool]
# Concrete mapping of exception classes to their filter lists.
ExceptionsDict = dict[type[Exception], list[ExceptionFilter]]

__all__ = ["ExceptionFilter", "ExceptionsDict", "TimeoutExpiredError", "TimeoutSampler", "TimeoutWatch", "retry"]


def _elapsed_time_log(elapsed_time: float) -> str:
    return f"Elapsed time: {elapsed_time} [{datetime.timedelta(seconds=elapsed_time)}]"


class _SafeWatchedFileHandler(WatchedFileHandler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record=record)
        except OSError:
            self.handleError(record=record)


def _is_same_log_path(path_a: str, path_b: str) -> bool:
    try:
        samefile_args = (path_a, path_b)
        return os.path.samefile(*samefile_args)
    except OSError:
        abs_a = (os.path.abspath(path=path_a),)
        abs_b = (os.path.abspath(path=path_b),)
        return os.path.normcase(*abs_a) == os.path.normcase(*abs_b)


def _run_filters(record: logging.LogRecord, filters: Sequence[Any]) -> logging.LogRecord | None:
    for log_filter in filters:
        filter_args = (record,)
        result = log_filter(*filter_args) if callable(log_filter) else log_filter.filter(*filter_args)
        if not result:
            return None
        if isinstance(result, logging.LogRecord):
            record = result
    return record


def _is_handler_writing_active_file(handler: logging.FileHandler, target_file: str) -> bool:
    if not _is_same_log_path(path_a=handler.baseFilename, path_b=target_file):
        return False
    if isinstance(handler, WatchedFileHandler) or (
        _RotatingFileHandler is not None and isinstance(handler, _RotatingFileHandler)
    ):
        return True
    if handler.stream is None:
        return True
    try:
        fstat_args = (handler.stream.fileno(),)
        stream_stat = os.fstat(*fstat_args)
        stat_args = (target_file,)
        path_stat = os.stat(*stat_args)
    except (OSError, ValueError):
        return False
    return (stream_stat.st_dev, stream_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino)


def _get_ancestor_file_handlers(target_file: str) -> tuple[list[logging.FileHandler], list[logging.FileHandler]]:
    active: list[logging.FileHandler] = []
    stale: list[logging.FileHandler] = []
    current: logging.Logger | None = LOGGER.parent if LOGGER.propagate else None
    while current is not None:
        for handler in list(current.handlers):
            if isinstance(handler, logging.FileHandler) and _is_same_log_path(
                path_a=handler.baseFilename, path_b=target_file
            ):
                if _is_handler_writing_active_file(handler=handler, target_file=target_file):
                    active.append(handler)
                else:
                    stale.append(handler)
        current = current.parent if current.propagate else None
    return active, stale


def _find_caller(stacklevel: int) -> tuple[str, int, str, str | None]:
    # Python 3.10's logging.currentframe skips 2 extra frames via sys._getframe(3); 3.11+ uses sys._getframe(1).
    adjusted_stacklevel = stacklevel if sys.version_info < (3, 11) else stacklevel + 2
    find_caller_args = (False, adjusted_stacklevel)
    try:
        return LOGGER.findCaller(*find_caller_args)
    except (TypeError, ValueError):
        return "(unknown file)", 0, "(unknown function)", None


def _dispatch_event(
    level: int,
    msg: str,
    file_handler: logging.FileHandler | None,
    stacklevel: int,
) -> None:
    if (
        (file_handler is None and LOGGER.disabled)
        or LOGGER.manager.disable >= level
        or level < LOGGER.getEffectiveLevel()
    ):
        return
    fn, lno, func, sinfo = _find_caller(stacklevel=stacklevel)
    record = LOGGER.makeRecord(
        name=LOGGER.name,
        level=level,
        fn=fn,
        lno=lno,
        msg=msg,
        args=(),
        exc_info=None,
        func=func,
        sinfo=sinfo,
    )

    file_record: logging.LogRecord = record
    console_record: logging.LogRecord | None = None if LOGGER.disabled else copy.copy(x=record)

    for log_filter in list(LOGGER.filters):
        if _DuplicateFilter is not None and type(log_filter) is _DuplicateFilter:
            if console_record is not None:
                console_record = _run_filters(record=console_record, filters=[log_filter])
            continue

        if _RedactingFilter is not None and isinstance(log_filter, _RedactingFilter):
            redacted_file = _run_filters(record=file_record, filters=[log_filter])
            if redacted_file is None:
                return
            file_record = redacted_file
            if console_record is not None:
                console_record = _run_filters(record=console_record, filters=[log_filter])
            continue

        # Custom or stateful filter (including _DuplicateFilter subclasses): run ONCE per event
        # so stateful filters never diverge between file and console.
        prev_msg = file_record.msg
        filtered_file = _run_filters(record=file_record, filters=[log_filter])
        if filtered_file is None:
            return
        file_record = filtered_file
        if console_record is not None and file_record.msg != prev_msg:
            console_record.msg = file_record.msg

    target_file = file_handler.baseFilename if file_handler is not None else None
    active_ancestor_files, stale_ancestor_files = (
        ([], []) if (LOGGER.disabled or target_file is None) else _get_ancestor_file_handlers(target_file=target_file)
    )

    handled_by_file = False
    if active_ancestor_files:
        for ancestor_handler in active_ancestor_files:
            if file_record.levelno >= ancestor_handler.level:
                ancestor_args = (file_record,)
                ancestor_handler.handle(*ancestor_args)
        handled_by_file = True
    elif file_handler is not None and file_record.levelno >= file_handler.level:
        if stale_ancestor_files:
            for stale_handler in stale_ancestor_files:
                if file_record.levelno < stale_handler.level:
                    continue
                stale_filters = [
                    f
                    for f in list(stale_handler.filters)
                    if _DuplicateFilter is None or type(f) is not _DuplicateFilter
                ]
                candidate = (
                    _run_filters(record=copy.copy(x=file_record), filters=stale_filters)
                    if stale_filters
                    else file_record
                )
                if candidate is not None:
                    file_args = (candidate,)
                    file_handler.handle(*file_args)
        else:
            file_args = (file_record,)
            file_handler.handle(*file_args)
        handled_by_file = True

    if console_record is None:
        return

    handled_ancestors = [*active_ancestor_files, *stale_ancestor_files]
    found = len(handled_ancestors)
    current: logging.Logger | None = LOGGER
    while current is not None:
        for handler in list(current.handlers):
            if current is LOGGER and isinstance(handler, logging.FileHandler):
                continue
            if handler in handled_ancestors:
                continue
            found += 1
            if console_record.levelno >= handler.level:
                handle_args = (console_record,)
                handler.handle(*handle_args)
        current = current.parent if current.propagate else None

    if (
        found == 0
        and not handled_by_file
        and logging.lastResort is not None
        and console_record.levelno >= logging.lastResort.level
    ):
        last_resort_args = (console_record,)
        logging.lastResort.handle(*last_resort_args)


def _call_success(target_logger: logging.Logger | _IterFileLogger, msg: str) -> None:
    if isinstance(target_logger, _IterFileLogger):
        target_logger.success(msg=msg)
        return
    success_fn = getattr(target_logger, "success", None)
    if callable(success_fn):
        try:
            sig = inspect.signature(obj=success_fn)
        except (TypeError, ValueError):
            sig = None

        if sig is not None:
            bind_args = (msg,)
            try:
                bound = sig.bind(*bind_args)
            except TypeError:
                try:
                    bound = sig.bind(msg=msg)
                except TypeError:
                    target_logger.info(msg=msg)
                    return
            success_fn(*bound.args, **bound.kwargs)
            return

        args = (msg,)
        success_fn(*args)
        return

    target_logger.info(msg=msg)


class _IterFileLogger:
    """Per-iteration logger writing filtered records to an isolated file handler and LOGGER's console chain."""

    def __init__(self, file_handler: logging.FileHandler | None) -> None:
        self._file_handler: logging.FileHandler | None = file_handler

    def info(self, msg: str) -> None:
        _dispatch_event(level=logging.INFO, msg=msg, file_handler=self._file_handler, stacklevel=2)

    def warning(self, msg: str) -> None:
        _dispatch_event(level=logging.WARNING, msg=msg, file_handler=self._file_handler, stacklevel=2)

    def error(self, msg: str) -> None:
        _dispatch_event(level=logging.ERROR, msg=msg, file_handler=self._file_handler, stacklevel=2)

    def success(self, msg: str) -> None:
        success_level = logging.getLevelName(level="SUCCESS")
        level = (
            success_level
            if callable(getattr(LOGGER, "success", None)) and isinstance(success_level, int)
            else logging.INFO
        )
        _dispatch_event(level=level, msg=msg, file_handler=self._file_handler, stacklevel=2)

    def close(self) -> None:
        handler = self._file_handler
        self._file_handler = None
        if handler is not None:
            try:
                handler.close()
            except OSError:
                pass


def _open_file_handler(log_file: str) -> logging.FileHandler:
    formatter = LOGGER.handlers[0].formatter if LOGGER.handlers else None
    file_handler: logging.FileHandler
    if _RotatingFileHandler is not None:
        # delay=False preserves group/ACL ownership during rollover in python-simple-logger.
        file_handler = _RotatingFileHandler(
            filename=log_file,
            maxBytes=_FILE_MAX_BYTES,
            backupCount=_FILE_BACKUP_COUNT,
        )
    else:
        file_handler = _SafeWatchedFileHandler(filename=log_file, mode="a", encoding="utf-8")
    if formatter is not None:
        file_handler.setFormatter(fmt=formatter)
    return file_handler


class TimeoutExpiredError(Exception):
    def __init__(self, value: str, last_exp: Exception | None = None, elapsed_time: float | None = None) -> None:
        super().__init__()
        self.value = value
        self.last_exp = last_exp
        self.elapsed_time = elapsed_time

    def __str__(self) -> str:
        msg = f"Timed Out: {self.value}."

        if self.elapsed_time:
            msg += f"\n{_elapsed_time_log(elapsed_time=self.elapsed_time)}"

        return msg


class TimeoutSampler:
    """
    Samples the function output.

    This is a generator object that at first yields the output of callable.
    After the yield, it either raises instance of `TimeoutExpiredError` or
    sleeps `sleep` seconds.

    Yielding the output allows you to handle every value as you wish.

    exceptions_dict:
        exceptions_dict should be in the following format:
        {
            exception0: [exception0_msg0],
            exception1: [
                exception1_msg0,
                exception1_msg1
            ],
            exception2: [],
            exception3: [lambda exc: exc.status >= 500]
        }

        Values can be strings (matched against str(exception)) or callables
        (invoked with the exception, returning True to ignore/retry).

        If an exception is raised within `func`:
            Example exception inheritance:
                class Exception
                class AExampleError(Exception)
                class BExampleError(AExampleError)

            The raised exception's class will fall into one of three categories:
                1. An exception class specifically declared in exceptions_dict
                    exceptions_dict: {BExampleError: []}
                    raise: BExampleError
                    result: continue

                2. A child class inherited from an exception class in exceptions_dict
                    exceptions_dict: {AExampleError: []}
                    raise: BExampleError
                    result: continue

                3. Everything else, this will always re-raise the exception
                    exceptions_dict: {BExampleError: []}
                    raise: AExampleError
                    result: raise


    Args:
        wait_timeout (float): Time in seconds to wait for func to return a value equating to True
        sleep (float): Time in seconds between calls to func
        func (Callable): to be wrapped by TimeoutSampler
        exceptions_dict (Mapping[type[Exception], Sequence[ExceptionFilter]] | None): Exception handling definition
            (including `ExceptionsDict` and `dict[type[Exception], list[str]]`). Mapping whose keys are exception
            classes to match (using isinstance) and whose values are sequences of filters — strings (matched against
            str(exception)) or callables (invoked with the exception, returning True to ignore/retry). An empty
            sequence ignores all instances of that exception. See the format example above.
        print_log (bool): Log the startup waiting line and a final outcome line (succeeded / failed / timed out).
        print_func_log (bool): Add function call info to the startup waiting log
        print_func_args (bool): Include function arguments in log when print_func_log is True
        sensitive_keys (frozenset[str] | set[str] | None): Additional keys to redact from logged kwargs (case-insensitive exact match).
            Merged with the default sensitive keys (authorization, token, access_token, password, secret, api_key, apikey).
            Note: "token" matches any key named exactly "token" (any case) — keys like "nextPageToken" are not affected.
        log_context (str): Outcome label for success, non-retried exception or timeout. Retries are not logged.
            When empty, ``Function: module.function`` is used as the label (matching the waiting-log identity).
        func_args (tuple[Any] | None): Positional arguments passed to func.
        log_file (str | os.PathLike[str] | None): Path to a log file for this sampler instance.
            Logs are written to both console and this file. Mutually exclusive with ``logger``.
            When neither ``log_file`` nor ``logger`` is set, the default module logger is used
            (which respects the ``TIMEOUT_SAMPLER_LOG_FILE`` environment variable at import time).
        logger (logging.Logger | None): Custom ``logging.Logger`` instance to use instead of the
            default logger. Mutually exclusive with ``log_file``.

    Raises:
        ValueError: If both ``log_file`` and ``logger`` are provided, or if ``log_file`` is empty,
            whitespace, or contains a NUL character.
        TypeError: If ``sensitive_keys``, ``exceptions_dict``, ``log_file``, or ``logger`` has
            an invalid type.
    """

    _MAX_REDACT_DEPTH: int = 20

    _DEFAULT_SENSITIVE_KEYS: frozenset[str] = frozenset({
        "authorization",
        "token",
        "access_token",
        "password",
        "secret",
        "api_key",
        "apikey",
    })

    def __init__(
        self,
        wait_timeout: float,
        sleep: float,
        func: Callable[..., Any],
        exceptions_dict: Mapping[type[_E], Sequence[ExceptionFilter]] | None = None,
        print_log: bool = True,
        print_func_log: bool = True,
        print_func_args: bool = True,
        sensitive_keys: frozenset[str] | set[str] | None = None,
        log_context: str = "",
        func_args: tuple[Any, ...] | None = None,
        log_file: str | os.PathLike[str] | None = None,
        logger: logging.Logger | None = None,
        **func_kwargs: Any,
    ) -> None:
        self.wait_timeout = wait_timeout
        self.sleep = sleep
        self.func = func
        self.func_args = func_args or ()
        self.func_kwargs = func_kwargs or {}
        self.print_log = print_log
        self.print_func_log = print_func_log
        self.print_func_args = print_func_args
        if sensitive_keys is not None:
            for key in sensitive_keys:
                if not isinstance(key, str):
                    raise TypeError(f"sensitive_keys must contain only strings, got {type(key).__name__}: {key!r}")
            self.sensitive_keys = self._DEFAULT_SENSITIVE_KEYS | frozenset(key.lower() for key in sensitive_keys)
        else:
            self.sensitive_keys = self._DEFAULT_SENSITIVE_KEYS
        self.log_context = log_context
        self.exceptions_dict: ExceptionsDict = (
            self._validate_exceptions_dict(exceptions_dict=exceptions_dict)
            if exceptions_dict is not None
            else self._validate_exceptions_dict(exceptions_dict={Exception: []})
        )
        self._logger, self._log_file = self._resolve_logger(log_file=log_file, logger=logger)

    @staticmethod
    def _resolve_logger(
        log_file: str | os.PathLike[str] | None,
        logger: logging.Logger | None,
    ) -> tuple[logging.Logger, str | None]:
        if log_file is not None and logger is not None:
            raise ValueError("Cannot specify both 'log_file' and 'logger'")
        if logger is not None:
            if not isinstance(logger, logging.Logger):
                raise TypeError(f"logger must be a logging.Logger instance, got {type(logger).__name__}")
            return logger, None
        if log_file is not None:
            if not isinstance(log_file, (str, os.PathLike)):
                raise TypeError(f"log_file must be a str or os.PathLike, got {type(log_file).__name__}")
            log_file_path = os.fspath(path=log_file)
            if not isinstance(log_file_path, str):
                raise TypeError(f"log_file must represent a string path, got {type(log_file_path).__name__}")
            if not log_file_path.strip() or "\x00" in log_file_path:
                raise ValueError("log_file must be a non-empty path without NUL characters")
            return LOGGER, log_file_path
        return LOGGER, None

    def _log_success(self, msg: str, logger: logging.Logger | _IterFileLogger | None = None) -> None:
        _call_success(target_logger=self._logger if logger is None else logger, msg=msg)

    @staticmethod
    def _validate_exceptions_dict(exceptions_dict: Mapping[type[_E], Sequence[ExceptionFilter]]) -> ExceptionsDict:
        """Validate and return a defensive copy of exceptions_dict.

        Args:
            exceptions_dict (Mapping[type[Exception], Sequence[ExceptionFilter]]): Exception handling definition
                (Mapping of exception subclasses to filter sequences) to validate.

        Returns:
            ExceptionsDict: A validated defensive copy of the input.

        Raises:
            TypeError: If exceptions_dict isn't a Mapping, keys aren't Exception subclasses,
                values aren't sequences of filters (strings/bytes rejected), or filter items
                aren't strings/callables.
        """
        if not isinstance(exceptions_dict, Mapping):
            raise TypeError(f"exceptions_dict must be a dict or Mapping, got {type(exceptions_dict).__name__}")
        for key, value in exceptions_dict.items():
            if not isinstance(key, type) or not issubclass(key, Exception):
                raise TypeError(f"exceptions_dict key {key!r} must be an Exception subclass, got {type(key).__name__}")
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                raise TypeError(
                    f"exceptions_dict value for {key.__name__} must be a sequence of filters, got {type(value).__name__}"
                )
            for filter_item in value:
                if isinstance(filter_item, type):  # Must precede callable() check — classes are callable
                    raise TypeError(
                        f"exceptions_dict filter for {key.__name__} contains a class "
                        f"({filter_item.__name__}) instead of a callable or string. "
                        f"Use a lambda (e.g., lambda exc: exc.status >= 500) instead."
                    )
                elif isinstance(filter_item, str) and not filter_item:
                    raise TypeError(
                        f"exceptions_dict filter for {key.__name__} contains an "
                        f"empty string. Use a non-empty substring or a callable instead."
                    )
                elif not isinstance(filter_item, str) and not callable(filter_item):
                    raise TypeError(
                        f"exceptions_dict filter for {key.__name__} contains "
                        f"{type(filter_item).__name__} ({filter_item!r}) — expected str or callable."
                    )
        return {k: list(v) for k, v in exceptions_dict.items()}

    def _get_func_info(self, _func: Callable[..., Any], type_: str) -> Any:
        # If func is partial function.
        if getattr(_func, "func", None):
            return self._get_func_info(_func=_func.func, type_=type_)  # type: ignore

        res = getattr(_func, type_, None)
        if res:
            # If func is lambda function.
            if _func.__name__ == "<lambda>":
                if type_ == "__module__":
                    qualname_parts = _func.__qualname__.split(".")
                    return f"{res}.{qualname_parts[1]}" if len(qualname_parts) > 1 else res

                elif type_ == "__name__":
                    free_vars = _func.__code__.co_freevars
                    free_vars_str = f"{'.'.join(free_vars)}." if free_vars else ""
                    label = f"lambda: {free_vars_str}{'.'.join(_func.__code__.co_names)}".rstrip(" .")
                    return label if label != "lambda:" else "lambda"
            return res

    def _redact(self, data: Any, _depth: int = 0) -> Any:
        """Recursively redact values whose keys exactly match sensitive keys (case-insensitive).

        Traverses dicts, lists, and tuples up to a maximum depth. Dict values
        whose key (lowercased) appears in ``self.sensitive_keys`` are replaced
        with ``"***"``.

        Args:
            data: The data structure to redact. Supports dict, list, tuple, and
                scalar values.
            _depth: Current recursion depth (internal use). Data nested beyond
                ``_MAX_REDACT_DEPTH`` levels is replaced with a truncation sentinel.

        Returns:
            A redacted copy of *data* with the same structure.
        """
        if _depth > self._MAX_REDACT_DEPTH:
            return "<redacted: max depth exceeded>"
        try:
            if isinstance(data, dict):
                return {
                    key: "***"
                    if isinstance(key, str) and key.lower() in self.sensitive_keys
                    else self._redact(value, _depth=_depth + 1)
                    for key, value in data.items()
                }
            if isinstance(data, list):
                return [self._redact(item, _depth=_depth + 1) for item in data]
            if isinstance(data, tuple):
                return tuple(self._redact(item, _depth=_depth + 1) for item in data)
        except RecursionError:
            self._logger.warning(
                msg=f"Redaction failed due to circular reference in data; data type: {type(data).__name__}"
            )
            return "<redaction failed: circular reference>"
        return data

    @functools.cached_property
    def _func_log(self) -> str:
        _func_kwargs = (
            f"Kwargs: {self._redact(self.func_kwargs)}" if (self.print_func_args and self.func_kwargs) else ""
        )
        _func_args = f"Args: {self._redact(self.func_args)}" if (self.print_func_args and self.func_args) else ""
        _func_module = self._get_func_info(_func=self.func, type_="__module__")
        _func_name = self._get_func_info(_func=self.func, type_="__name__")
        return f"Function: {_func_module}.{_func_name} {_func_args} {_func_kwargs}".strip()

    def _log_label(self) -> str:
        if self.log_context:
            return self.log_context

        _func_name = self._get_func_info(_func=self.func, type_="__name__")
        if not _func_name:
            return "Function: sampler"

        # Lambdas already encode identity in __name__ (e.g. "lambda: True").
        # Use resolved _func_name so functools.partial(lambda…) still matches.
        if _func_name.startswith("lambda:") or _func_name == "lambda":
            return f"Function: {_func_name}"

        # Match waiting-log identity: module.name (same as _func_log without Args/Kwargs).
        # Skip __main__ — that is only the script entrypoint name, not a useful package path.
        _func_module = self._get_func_info(_func=self.func, type_="__module__")
        if _func_module and _func_module != "__main__":
            return f"Function: {_func_module}.{_func_name}"
        return f"Function: {_func_name}"

    def _outcome_log(
        self,
        elapsed_time: float,
        outcome: str,
        last_exp: Exception | None = None,
    ) -> str:
        msg = f"{self._log_label()} {outcome} after {elapsed_time} [{datetime.timedelta(seconds=elapsed_time)}]."
        if outcome != "succeeded" and last_exp is not None:
            msg += f" [last exception: {last_exp}]"
        return msg

    def __iter__(self) -> Any:
        """
        Call `func` and yield the result, or raise an exception on timeout.

        Yields:
            any: Return value from `func`

        Raises:
            TimeoutExpiredError: if `func` takes longer than `wait_timeout` seconds to return a value
        """
        file_handler: logging.FileHandler | None = None
        active_logger: logging.Logger | _IterFileLogger = self._logger
        if self._log_file is not None:
            try:
                file_handler = _open_file_handler(log_file=self._log_file)
            except (OSError, ValueError) as exc:
                _dispatch_event(
                    level=logging.WARNING,
                    msg=f"Failed to open log_file {self._log_file!r}: {exc}; continuing without file logging",
                    file_handler=None,
                    stacklevel=1,
                )
            active_logger = _IterFileLogger(file_handler=file_handler)
        try:
            timeout_watch = TimeoutWatch(timeout=self.wait_timeout)
            if self.print_log:
                log = (
                    f"Waiting for {self.wait_timeout} seconds"
                    f" [{datetime.timedelta(seconds=self.wait_timeout)}], retry every"
                    f" {self.sleep} seconds."
                )

                if self.print_func_log:
                    log += f" ({self._func_log})"

                active_logger.info(msg=log)

            last_exp = None
            elapsed_time = None
            while timeout_watch.remaining_time() > 0:
                try:
                    elapsed_time = self.wait_timeout - timeout_watch.remaining_time()
                    yield self.func(*self.func_args, **self.func_kwargs)
                    time.sleep(self.sleep)
                    elapsed_time = None

                except Exception as exp:  # noqa: BLE001
                    last_exp = exp
                    elapsed_time = self.wait_timeout - timeout_watch.remaining_time()

                    if not self._should_ignore_exception(exp=last_exp, logger=active_logger):
                        raise TimeoutExpiredError(
                            self._get_exception_log(exp=last_exp),
                            last_exp=last_exp,
                            elapsed_time=elapsed_time,
                        ) from last_exp

                    time.sleep(self.sleep)
                    elapsed_time = None

                finally:
                    if self.print_log and elapsed_time is not None:
                        if sys.exc_info()[0] is GeneratorExit:
                            outcome_msg = self._outcome_log(elapsed_time=elapsed_time, outcome="succeeded")
                            if isinstance(active_logger, _IterFileLogger):
                                active_logger.success(msg=outcome_msg)
                            else:
                                self._log_success(msg=outcome_msg, logger=active_logger)
                        else:
                            active_logger.error(
                                msg=self._outcome_log(elapsed_time=elapsed_time, outcome="failed", last_exp=last_exp)
                            )

            timeout_elapsed = self.wait_timeout - timeout_watch.remaining_time()
            if self.print_log:
                active_logger.error(
                    msg=self._outcome_log(elapsed_time=timeout_elapsed, outcome="timed out", last_exp=last_exp)
                )
            timeout_error = TimeoutExpiredError(
                value=self._get_exception_log(exp=last_exp),
                last_exp=last_exp,
                elapsed_time=timeout_elapsed,
            )
            if last_exp is None:
                # Plain raise: `from None` would suppress any context the caller is handling.
                raise timeout_error
            raise timeout_error from last_exp
        finally:
            if isinstance(active_logger, _IterFileLogger):
                active_logger.close()

    @staticmethod
    def _is_exception_matched(
        exp: Exception,
        exception_filters: list[ExceptionFilter],
        logger: logging.Logger | _IterFileLogger | None = None,
    ) -> bool:
        """
        Verify whether exception should be ignored during retry.

        Args:
            exp (Exception): Exception object raised by `func`
            exception_filters (list): Either an empty list allowing all exceptions,
                a list of strings to match against str(exception),
                or callables that receive the exception and return a truthy value to ignore.
                Callables must accept exactly one positional argument (the exception instance).
                Zero-arg or multi-arg callables will raise at runtime and be treated as non-matching.
            logger (logging.Logger | _IterFileLogger | None): Logger used for callable filter warnings.
                Defaults to the module ``LOGGER``.

        Returns:
            bool: True if exception should be ignored (retry), False otherwise
        """
        if not exception_filters:
            return True

        exp_str: str | None = None
        for filter_item in exception_filters:
            if callable(filter_item):
                try:
                    if filter_item(exp):
                        return True
                except Exception as filter_error:  # noqa: BLE001
                    active_logger = LOGGER if logger is None else logger
                    active_logger.warning(
                        msg=(
                            f"Callable filter {filter_item!r} raised {filter_error!r} "
                            f"for {type(exp).__name__}, treating as non-matching"
                        )
                    )
                    continue
            elif isinstance(filter_item, str):
                if exp_str is None:
                    exp_str = str(exp)
                if filter_item in exp_str:
                    return True
        return False

    def _should_ignore_exception(self, exp: Exception, logger: logging.Logger | _IterFileLogger | None = None) -> bool:
        """
        Verify whether exception should be ignored during execution of `func`

        Args:
            exp (Exception): Exception object raised by `func`
            logger (logging.Logger | _IterFileLogger | None): Logger used for callable filter warnings.

        Returns:
            bool: True if exp should be ignored (retry), False otherwise
        """

        for entry, exception_filters in self.exceptions_dict.items():
            if isinstance(exp, entry) and self._is_exception_matched(
                exp=exp, exception_filters=exception_filters, logger=self._logger if logger is None else logger
            ):
                return True

        return False

    def _get_exception_log(self, exp: Exception | None = None) -> str:
        """
        Get exception log message

        Args:
            exp (any): Raised exception

        Returns:
            str: Log message for exception
        """
        exp_name = exp.__class__.__name__ if exp else "N/A"
        last_exception_log = f"Last exception: {exp_name}"

        if exp:
            last_exception_log += f": {exp}"

        return f"{self.wait_timeout}\n{self._func_log if self.print_func_log else ''}\n{last_exception_log}"


class TimeoutWatch:
    """
    A time counter allowing to determine the time remaining since the start
    of a given interval
    """

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.start_time = time.time()

    def remaining_time(self) -> int | float:
        """
        Return the remaining part of timeout since the object was created.
        """
        _remaining_time = self.start_time + self.timeout - time.time()
        return max(0, _remaining_time)


def retry(
    wait_timeout: float,
    sleep: float,
    exceptions_dict: Mapping[type[_E], Sequence[ExceptionFilter]] | None = None,
    print_log: bool = True,
    print_func_log: bool = True,
    print_func_args: bool = True,
    sensitive_keys: frozenset[str] | set[str] | None = None,
    log_context: str = "",
    log_file: str | os.PathLike[str] | None = None,
    logger: logging.Logger | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """
    Decorator for TimeoutSampler, For usage see TimeoutSampler.

    Args:
        wait_timeout (float): Time in seconds to wait for func to return a value equating to True
        sleep (float): Time in seconds between calls to func
        exceptions_dict (Mapping[type[Exception], Sequence[ExceptionFilter]] | None): Exception handling definition
            (including `ExceptionsDict` and `dict[type[Exception], list[str]]`)
        print_log (bool): Log the startup waiting line and a final outcome line
        print_func_log (bool): Add function call info to the startup waiting log
        print_func_args (bool): Include function arguments in log
        sensitive_keys (frozenset[str] | set[str] | None): Additional keys to redact from logged kwargs (case-insensitive exact match).
            Merged with the default sensitive keys.
        log_context (str): Outcome label for success, non-retried exception or timeout. Retries are not logged.
            When empty, ``Function: module.function`` is used as the label (matching the waiting-log identity).
        log_file (str | os.PathLike[str] | None): Path to a log file for each sampler run.
            Logs are written to both console and this file. Mutually exclusive with ``logger``.
            When neither ``log_file`` nor ``logger`` is set, the default module logger is used
            (which respects the ``TIMEOUT_SAMPLER_LOG_FILE`` environment variable at import time).
        logger (logging.Logger | None): Custom ``logging.Logger`` instance to use instead of the
            default logger. Mutually exclusive with ``log_file``.

    Returns:
        Callable[[Callable[P, R]], Callable[P, R]]: Decorator that wraps a callable to retry it until it returns a truthy value, preserving its parameter and return types.

    Raises:
        TimeoutExpiredError: When the decorated function fails to return a truthy value
            within the specified wait_timeout.
        ValueError: When the decorated function is called with both ``log_file`` and ``logger``
            set, or with an empty/whitespace ``log_file``.
        TypeError: When the decorated function is called with invalid ``sensitive_keys``,
            ``exceptions_dict``, ``log_file``, or ``logger`` types.

    Example:
        from timeout_sampler import retry

        @retry(wait_timeout=1, sleep=1)
        def always_succeeds() -> bool:
            return True
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            sampler = TimeoutSampler(
                func=func,
                wait_timeout=wait_timeout,
                sleep=sleep,
                exceptions_dict=exceptions_dict,
                print_log=print_log,
                print_func_log=print_func_log,
                print_func_args=print_func_args,
                sensitive_keys=sensitive_keys,
                log_context=log_context,
                func_args=args,
                log_file=log_file,
                logger=logger,
            )
            sampler.func_kwargs = kwargs
            for sample in sampler:
                if sample:
                    result: R = sample
                    return result

            # Unreachable: TimeoutSampler.__iter__ always raises TimeoutExpiredError when the loop exits.
            raise TimeoutExpiredError(value=f"{wait_timeout}")

        return wrapper

    return decorator
