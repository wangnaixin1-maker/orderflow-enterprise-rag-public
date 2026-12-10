from app.ai_client import stream_model_answer
import json


def format_sse_event(event_type: str, data: dict) -> str:
    """将事件类型和数据转换为一条 SSE 消息。"""
    data_dict = json.dumps(data, ensure_ascii=False)

    event_text = f"event: {event_type}\ndata: {data_dict}\n\n"

    return event_text





def stream_answer_parts(parts: list[str]):
       for part in parts:
        if part=="":
            continue
        yield part


if __name__ == "__main__":
    messages = [
        {
            "role": "user",
            "content": "请用中文，用三句话解释SKU、库存和库存流水。",
        }
    ]

    for text in stream_model_answer(messages):
        print(text, end="", flush=True)

    print()