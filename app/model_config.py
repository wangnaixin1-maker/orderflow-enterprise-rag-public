"""Trusted process configuration for the local Ollama structured/tool clients."""
from dataclasses import dataclass
import math
import os
from urllib.parse import urlsplit
import httpx


@dataclass(frozen=True)
class LocalModelSettings:
    name: str
    host: str
    timeout_seconds: float


def model_settings() -> LocalModelSettings:
    name=os.getenv('ORDERFLOW_MODEL_NAME','qwen3:1.7b')
    host=os.getenv('ORDERFLOW_MODEL_HOST','http://127.0.0.1:11434').rstrip('/')
    timeout=float(os.getenv('ORDERFLOW_MODEL_TIMEOUT_SECONDS','30'))
    parsed=urlsplit(host)
    if (not name.strip() or len(name)>200 or any(c in name for c in '\r\n\0')
            or parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in {'','/'} or parsed.query or parsed.fragment
            or not math.isfinite(timeout) or not 0<timeout<=120):
        raise ValueError('本机模型配置不合法')
    return LocalModelSettings(name,host,timeout)


def model_timeout(requested: float) -> httpx.Timeout:
    if type(requested) not in (int,float) or not math.isfinite(requested) or requested<=0:
        raise ValueError('模型等待时间必须为有限正数')
    limit=min(requested,model_settings().timeout_seconds)
    return httpx.Timeout(connect=min(5.0,limit),read=limit,write=min(5.0,limit),pool=min(5.0,limit))
