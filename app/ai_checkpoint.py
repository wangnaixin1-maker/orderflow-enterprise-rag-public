from pyexpat.errors import messages

from app.seed_incident_data import main


def build_checkpoint_state(state: dict) -> dict:
    """提取允许持久化的业务状态，排除本次执行的临时数据。"""
    if type(state) != dict:
        raise ValueError
    current_user_id=state["current_user_id"]
    if type(current_user_id) != int or current_user_id <= 0:
        raise ValueError
    messages=state["messages"]
    if type(messages) != list:
        raise ValueError
    tool_calls=state["tool_calls"]
    if type(tool_calls) != list:
        raise ValueError
    tool_results=state["tool_results"]
    if type(tool_results) != list:
        raise ValueError
    answers=state["answer"]
    if type(answers)!=str:
        raise ValueError
    model_call_count=state["model_call_count"]
    if type(model_call_count) != int or model_call_count < 0:
        raise ValueError
    max_model_calls=state["max_model_calls"]
    if type(max_model_calls)!=int or max_model_calls <= 0:
        raise ValueError
    if model_call_count>max_model_calls:
        raise ValueError
    return {
    "current_user_id": current_user_id,
    "messages":messages,
    "tool_calls": tool_calls,
    "tool_results":tool_results,
    "answer": answers,
    "model_call_count": model_call_count,
    "max_model_calls": max_model_calls,
}

def build_checkpoint_config(
    current_user_id: int,
    run_owner_id: int,
    run_id: int,
) -> dict:
    """校验运行归属，构造对应的检查点配置。"""
    if type(current_user_id)!=int or current_user_id <= 0:
        raise ValueError
    if type(run_owner_id)!=int or run_owner_id <= 0:
        raise ValueError
    if type(run_id)!=int or run_id <= 0:
        raise ValueError
    if current_user_id!=run_owner_id:
        raise PermissionError

    return {
        "configurable": {
            "thread_id": "orderflow-run:"+str(run_id),
        },
    }



if __name__ == "__main__":
    state = {
        "current_user_id": 9201,
        "messages": [
            {"role": "user", "content": "查询LAB-A的库存"},
        ],
        "tool_calls": [],
        "tool_results": [],
        "answer": "",
        "model_call_count": 0,
        "max_model_calls": 2,
        "deadline_at": 12345.0,
        "trace_context": {
            "trace_id": "synthetic-trace",
            "parent_span_id": "synthetic-parent",
        },
        "client": "仅表示运行资源的合成占位",
    }
    print(build_checkpoint_state(state))
