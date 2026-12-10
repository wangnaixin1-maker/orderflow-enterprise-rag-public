from types import SimpleNamespace
def extract_model_usage(response: object) -> dict:
    prompt_eval_count = getattr(response, "prompt_eval_count", None)
    eval_count=getattr(response, "eval_count", None)
    usage_details = {}

    if type(prompt_eval_count) is int and prompt_eval_count >= 0:
        usage_details["input"] = prompt_eval_count
    if type(eval_count) is int and eval_count >= 0:
        usage_details["output"] = eval_count
    return usage_details
