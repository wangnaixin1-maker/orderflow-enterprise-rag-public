from asyncio import CancelledError


def classify_trace_outcome(error: BaseException | None) -> dict:
    if error is None:
        outcome = "SUCCESS"
        error_code = None

    elif isinstance(error, TimeoutError):
        outcome = "FAILED"
        error_code = "TIMEOUT"

    elif isinstance(error, GeneratorExit):
        outcome = "CANCELLED"
        error_code = "STREAM_CLOSED"

    elif isinstance(error, CancelledError):
        outcome = "CANCELLED"
        error_code = "TASK_CANCELLED"

    elif isinstance(error, Exception):
        outcome = "FAILED"
        error_code = "OPERATION_FAILED"

    else:
        raise ValueError("输入不在本题约定的范围内")

    return {
        "outcome": outcome,
        "error_code": error_code,
    }