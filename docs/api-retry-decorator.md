# @retry Decorator API

The `retry` decorator wraps a function so it is automatically polled via [`TimeoutSampler`](api-timeout-sampler.html) until it returns a truthy value or the timeout expires.

## Import

```python
from timeout_sampler import retry
```

## Signature

```python
P = ParamSpec("P")
R = TypeVar("R")

def retry(
    wait_timeout: float,
    sleep: float,
    exceptions_dict: Mapping[type[Exception], Sequence[ExceptionFilter]] | None = None,
    print_log: bool = True,
    print_func_log: bool = True,
    print_func_args: bool = True,
    sensitive_keys: frozenset[str] | set[str] | None = None,
    log_context: str = "",
    log_file: str | os.PathLike[str] | None = None,
    logger: logging.Logger | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]
```

## Static Typing (`mypy`)

`@retry` is a typed decorator. It uses `ParamSpec` and `TypeVar` to preserve the decorated function's parameter and return types, so the decorated function keeps its original signature for type checkers. It is compatible with `mypy --disallow-untyped-decorators`.

`timeout_sampler` ships a PEP 561 `py.typed` marker, so these types are available to type checkers without a stub package.

## Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `wait_timeout` | `float` | *(required)* | Maximum time in seconds to keep retrying the decorated function. |
| `sleep` | `float` | *(required)* | Time in seconds to wait between each call to the decorated function. |
| `exceptions_dict` | `Mapping[type[Exception], Sequence[ExceptionFilter]] \| None` | `None` | Exception filter map. Accepts `ExceptionsDict`, `dict[type[Exception], list[str]]`, or any mapping of exception classes to filter sequences. Values can be substring strings or callables that receive the exception and return truthy to ignore. When `None`, defaults to `{Exception: []}` (all exceptions ignored). See [How Exception Matching Works](exception-matching-logic.html). |
| `print_log` | `bool` | `True` | When `True`, logs elapsed time and timeout configuration. See [Controlling Log Output](controlling-logging.html). |
| `print_func_log` | `bool` | `True` | When `True`, includes function module and name in log output. |
| `print_func_args` | `bool` | `True` | When `True` (and `print_func_log` is also `True`), includes function arguments and keyword arguments in log output. |
| `sensitive_keys` | `frozenset[str] \| set[str] \| None` | `None` | Additional keys to redact from logged kwargs (case-insensitive exact match). Merged with the built-in default sensitive keys (`authorization`, `token`, `access_token`, `password`, `secret`, `api_key`, `apikey`). |
| `log_context` | `str` | `""` | Outcome label used in the final log line for success, non-retried exception, or timeout. When empty, the label defaults to `Function: module.function`. Retries are not logged. See [Controlling Log Output](controlling-logging.html). |
| `log_file` | `str \| os.PathLike[str] \| None` | `None` | Write sampler logs to this file path in addition to console output. Accepts `str` or `pathlib.Path`. Empty or whitespace-only values raise `ValueError`; invalid types raise `TypeError`. |
| `logger` | `logging.Logger \| None` | `None` | Route all sampler logs through a caller-provided `logging.Logger`. Stdlib loggers without a `.success()` method fall back to `.info()` for success outcomes. Values that are not `logging.Logger` instances raise `TypeError`. |

> **Note:** `log_file` and `logger` are mutually exclusive. Passing both raises `ValueError` at initialization time.

## Parameter Mapping to TimeoutSampler

Every `@retry` parameter maps directly to a [`TimeoutSampler`](api-timeout-sampler.html) constructor parameter of the same name. The decorator also forwards the decorated function's positional arguments as `func_args` and keyword arguments as `**func_kwargs`.

| `@retry` parameter | `TimeoutSampler` parameter |
|---|---|
| `wait_timeout` | `wait_timeout` |
| `sleep` | `sleep` |
| `exceptions_dict` | `exceptions_dict` |
| `print_log` | `print_log` |
| `print_func_log` | `print_func_log` |
| `print_func_args` | `print_func_args` |
| `sensitive_keys` | `sensitive_keys` |
| `log_context` | `log_context` |
| `log_file` | `log_file` |
| `logger` | `logger` |
| *(decorated function)* | `func` |
| *(positional args at call time)* | `func_args` |
| *(keyword args at call time)* | `**func_kwargs` |

## Return Value

The decorator returns the first **truthy** value returned by the decorated function. If the function never returns a truthy value within `wait_timeout` seconds, a [`TimeoutExpiredError`](api-exceptions.html) is raised.

> **Note:** A return value of `False`, `None`, `0`, `""`, `[]`, `{}`, or any other falsy value is treated as a failed attempt and triggers another retry. Only truthy values cause `@retry` to stop and return.

## Exceptions

| Exception | Condition |
|---|---|
| [`TimeoutExpiredError`](api-exceptions.html) | Raised when the decorated function does not return a truthy value within `wait_timeout` seconds, or when an unmatched exception is raised by the function. |

> **Warning:** When `exceptions_dict` is `None` (the default), the internal `TimeoutSampler` uses `{Exception: []}`, which silently catches **all** exceptions during polling. Pass an explicit empty dict `{}` to let every exception propagate immediately.

## Examples

### Basic Usage

```python
from timeout_sampler import retry


@retry(wait_timeout=30, sleep=5)
def wait_for_service():
    response = requests.get("http://localhost:8080/health")
    return response.status_code == 200


# Polls every 5 seconds for up to 30 seconds.
# Returns True on success, raises TimeoutExpiredError on timeout.
wait_for_service()
```

### With Arguments

Arguments passed at call time are forwarded to the decorated function:

```python
from timeout_sampler import retry


@retry(wait_timeout=10, sleep=2)
def check_status(host, port, path="/health"):
    response = requests.get(f"http://{host}:{port}{path}")
    return response.ok


# 'host' and 'port' are forwarded as func_args;
# 'path' is forwarded as a keyword argument.
check_status("localhost", 8080, path="/ready")
```

### Filtering Specific Exceptions

```python
from timeout_sampler import retry


@retry(
    wait_timeout=20,
    sleep=3,
    exceptions_dict={ConnectionError: [], TimeoutError: ["timed out"]},
)
def fetch_data():
    return requests.get("http://api.example.com/data").json()


# ConnectionError with any message is ignored during polling.
# TimeoutError is ignored only if its message contains "timed out".
# All other exceptions propagate immediately.
result = fetch_data()
```

### Callable Exception Filters

Filter values can be callables that receive the exception instance and return a truthy value to ignore (retry):

```python
from timeout_sampler import retry


@retry(
    wait_timeout=60,
    sleep=1,
    exceptions_dict={HttpError: [lambda exc: exc.status >= 500]},
)
def make_request():
    return requests.get("http://api.example.com/data").json()


# Only retries on HTTP 5xx errors; 4xx errors propagate immediately.
result = make_request()
```

Callable and string filters can be combined in the same list:

```python
@retry(
    wait_timeout=60,
    sleep=1,
    exceptions_dict={HttpError: ["connection refused", lambda exc: exc.status >= 500]},
)
def make_request():
    return requests.get("http://api.example.com/data").json()
```

See [Filtering and Handling Exceptions](handling-exceptions.html) for the full exception matching semantics.

### Suppressing Log Output

```python
from timeout_sampler import retry


@retry(wait_timeout=5, sleep=1, print_log=False)
def quiet_check():
    return some_condition()
```

### Logging to a File or a Custom Logger

```python
import logging
from timeout_sampler import retry

my_logger = logging.getLogger("myapp.polling")


@retry(wait_timeout=30, sleep=5, log_file="/var/log/sampler.log")
def fetch_data():
    return requests.get("https://api.example.com/data").ok


@retry(wait_timeout=30, sleep=5, logger=my_logger)
def fetch_more():
    return requests.get("https://api.example.com/more").ok
```

`log_file` writes the sampler's logs to the given file in addition to the console. `logger` routes them through a `logging.Logger` you provide. The two parameters are mutually exclusive; passing both raises `ValueError` at initialization time. See [Controlling Log Output](controlling-logging.html) for details, including the `TIMEOUT_SAMPLER_LOG_FILE` environment variable.

### Redacting Sensitive Keys

```python
from timeout_sampler import retry


@retry(wait_timeout=30, sleep=2, sensitive_keys=frozenset({"x-custom-secret"}))
def call_api(headers):
    return requests.get("http://api.example.com", headers=headers).json()


# Keys like 'authorization', 'token', 'password' are redacted by default.
# 'x-custom-secret' is added to the redaction list.
call_api(headers={"Authorization": "Bearer tok", "x-custom-secret": "val"})  # pragma: allowlist secret
# Log output shows: {'Authorization': '***', 'x-custom-secret': '***'}
```

### Returning a Non-Boolean Truthy Value

```python
from timeout_sampler import retry


@retry(wait_timeout=15, sleep=2)
def get_items():
    items = fetch_items_from_queue()
    return items  # Returns the list when non-empty; retries on empty list


result = get_items()  # result is the first non-empty list returned
```

### Handling TimeoutExpiredError

```python
from timeout_sampler import retry, TimeoutExpiredError


@retry(wait_timeout=5, sleep=1)
def unreliable():
    return False


try:
    unreliable()
except TimeoutExpiredError as e:
    print(f"Gave up after {e.elapsed_time}s")
    print(f"Last exception: {e.last_exp}")
```

See [TimeoutExpiredError Reference](api-exceptions.html) for all available attributes on the exception.

## Related Pages

- [Retrying Functions with the @retry Decorator](using-the-retry-decorator.html)
- [TimeoutSampler API](api-timeout-sampler.html)
- [Filtering and Handling Exceptions](handling-exceptions.html)
- [Controlling Log Output](controlling-logging.html)
- [TimeoutExpiredError Reference](api-exceptions.html)
