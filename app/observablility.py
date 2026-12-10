from math import isfinite
from contextlib import contextmanager
from time import monotonic


from math import isfinite

from practice_132_outcome import classify_trace_outcome


def sanitize_trace_event(context: dict, event: dict) -> dict:
    if not isinstance(event, dict):
        raise ValueError
    if not isinstance(context, dict):
        raise ValueError

    conversation_id = context.get("conversation_id")
    operation = event.get("operation")
    duration_ms = event.get("duration_ms")
    prompt_eval_count = event.get("prompt_eval_count")
    eval_count = event.get("eval_count")
    outcome = event.get("outcome")
    error_code = event.get("error_code")



    result = {}
    operation_list = ["model", "tool", "retrieval","request","source_check"]
    outcome_list = ["SUCCESS", "FAILED", "CANCELLED"]
    error_code_list = [
        "TIMEOUT",
        "STREAM_CLOSED",
        "TASK_CANCELLED",
        "OPERATION_FAILED",
    ]

    run_id = context.get("run_id")
    if type(run_id) is int and run_id > 0:
        result["run_id"] = run_id
    if type(conversation_id) is int and conversation_id > 0:
        result["conversation_id"] = conversation_id
    if type(operation) is str and operation in operation_list:
        result["operation"] = operation
    if type(duration_ms) is int and duration_ms >= 0:
        result["duration_ms"] = duration_ms
    elif (
        type(duration_ms) is float
        and duration_ms >= 0
        and isfinite(duration_ms)
    ):
        result["duration_ms"] = duration_ms
    if type(prompt_eval_count) is int and prompt_eval_count >= 0:
        result["prompt_eval_count"] = prompt_eval_count
    if type(eval_count) is int and eval_count >= 0:
        result["eval_count"] = eval_count
    if type(outcome) is str and outcome in outcome_list:
        result["outcome"] = outcome
    if type(error_code) is str and error_code in error_code_list:
        result["error_code"] = error_code


    return result






@contextmanager
def observe_operation(
    operation: str,
    context: dict,
    *,
    recorder=None,
):
    now_first = monotonic()
    error=None

    try:
        yield  # 在这里执行with里面的业务代码
    except BaseException as exc:
        error = exc
        raise
    finally:
        # 业务成功或抛异常，都会执行这里
        try:
            second_time = monotonic()
            end_time = (second_time - now_first) * 1000
            error_list=classify_trace_outcome(error)

            event = {
                "operation": operation,
                "duration_ms": end_time,
                "outcome": error_list["outcome"],
                "error_code": error_list["error_code"],
            }

            clean_event = sanitize_trace_event(context, event)#筛选函数


            if recorder is not None:
                recorder(clean_event)

        except Exception:
            # 记录过程失败，不能影响业务
            pass


