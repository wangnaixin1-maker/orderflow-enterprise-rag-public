from time import timezone

from pwdlib import PasswordHash
import secrets
import os
from datetime import datetime, timedelta, timezone

import jwt
from jwt.exceptions import InvalidTokenError

password_hasher=PasswordHash.recommended()
def hash_password(password):

    demo_hash = password_hasher.hash(password)
    return demo_hash

def verify_password(plain_password, hashed_password):
    result=password_hasher.verify(plain_password, hashed_password)
    return result
def create_access_token(user_id: int, secret_key: str) -> str:
    sub=str(user_id)
    expires_at=datetime.now(timezone.utc) + timedelta(minutes=30)
    payload={
        "sub": sub,
        "exp": expires_at,
    }
    token=jwt.encode(payload,secret_key,algorithm="HS256")
    return token
MCP_RESOURCE_URL = os.getenv("ORDERFLOW_MCP_RESOURCE_URL", "http://" + "127.0.0.1:8001/mcp")
MCP_TOKEN_ISSUER = "http://" + "127.0.0.1:8000"
MCP_CLIENT_ID = "orderflow-backend"
MCP_READ_SCOPE = "orderflow:tools:read"


def create_mcp_access_token(
    user_id: int,
    secret_key: str,
) -> str:
    """为已认证用户签发仅用于MCP只读工具的短期凭证。"""
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("用户编号必须为正整数")

    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("签名密钥不能为空")

    now = datetime.now(timezone.utc)

    payload = {
        "sub": str(user_id),
        "iss": MCP_TOKEN_ISSUER,
        "aud": MCP_RESOURCE_URL,
        "iat": now,
        "exp": now + timedelta(seconds=60),
        "client_id": MCP_CLIENT_ID,
        "scope": MCP_READ_SCOPE,
    }

    return jwt.encode(
        payload,
        secret_key,
        algorithm="HS256",
    )


def decode_mcp_access_token(
    token: str,
    secret_key: str,
) -> dict:
    """核验MCP凭证，成功返回声明字典，失败抛出异常。"""
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise ValueError("验签密钥不能为空")

    if not isinstance(token, str) or not token.strip():
        raise InvalidTokenError("MCP凭证为空")

    payload = jwt.decode(
        token,
        secret_key,
        algorithms=["HS256"],
        issuer=MCP_TOKEN_ISSUER,
        audience=MCP_RESOURCE_URL,
        options={
            "require": [
                "sub",
                "iss",
                "aud",
                "iat",
                "exp",
                "client_id",
                "scope",
            ],
            "strict_aud": True,
        },
    )

    subject = payload["sub"]

    if (
        not isinstance(subject, str)
        or not subject.isascii()
        or not subject.isdecimal()
        or len(subject) > 20
        or int(subject) <= 0
    ):
        raise InvalidTokenError("MCP用户编号不合法")

    if payload["client_id"] != MCP_CLIENT_ID:
        raise InvalidTokenError("MCP调用客户端不合法")

    if payload["scope"] != MCP_READ_SCOPE:
        raise InvalidTokenError("MCP调用范围不合法")

    if type(payload["iat"]) is not int or type(payload["exp"]) is not int or not 0 < payload["exp"] - payload["iat"] <= 60:
        raise InvalidTokenError("MCP凭证有效期不合法")

    return payload
if __name__ == "__main__":
    result=hash_password("123")
    result1 = verify_password("123", result)
    assert result1 == True, "正确密码却验证失败了"

    print(result1)
