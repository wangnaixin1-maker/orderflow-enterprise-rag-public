"""Decode ordered event/data frames from the M1 streaming API."""
import json


def frames(lines):
    event = None
    data = []
    for line in lines:
        if not line:
            if event is None and not data:
                continue
            if event is None or not data:
                raise ValueError("incomplete SSE frame")
            body = json.loads("\n".join(data))
            if not isinstance(body, dict):
                raise ValueError("SSE payload must be a JSON object")
            yield event, body
            event, data = None, []
        elif line.startswith("event:"):
            if event is not None:
                raise ValueError("unexpected duplicate SSE event")
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line.startswith(":"):
            raise ValueError("unsupported SSE field")
    if event is not None or data:
        raise ValueError("unterminated SSE frame")
