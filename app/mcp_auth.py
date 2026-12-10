import os
import logging
from contextlib import asynccontextmanager

from jwt.exceptions import InvalidTokenError
from mcp.server.auth.provider import AccessToken, TokenVerifier

from app.security import decode_mcp_access_token

logger = logging.getLogger(__name__)


def load_mcp_secret_key() -> tuple[str, str]:
    """Process overrides Windows User configuration; never export the value."""
    secret_key = os.getenv("ORDERFLOW_MCP_SECRET_KEY")
    source = "process environment"
    if secret_key is None and os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                secret_key, _ = winreg.QueryValueEx(key, "ORDERFLOW_MCP_SECRET_KEY")
            source = "Windows User environment"
        except FileNotFoundError:
            pass

    if not isinstance(secret_key, str) or len(secret_key.strip()) < 32:
        raise RuntimeError("请配置至少32字符的ORDERFLOW_MCP_SECRET_KEY；参见scripts/start_mcp_workspace.ps1")
    return secret_key, source


def get_mcp_secret_key() -> str:
    """读取API与MCP服务端共享的签名配置。"""
    return load_mcp_secret_key()[0]


def log_mcp_configuration(component: str) -> None:
    key, source = load_mcp_secret_key()
    logger.info("MCP configuration component=%s pid=%s source=%s present=true length=%s", component, os.getpid(), source, len(key))


@asynccontextmanager
async def mcp_api_lifespan(app):
    # Fail before accepting model requests, including direct uvicorn/PyCharm starts.
    log_mcp_configuration("API")
    yield


def get_verified_mcp_user_id() -> int:
    """Only SDK-authenticated identity; never inspect model arguments for an actor."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    token = get_access_token()
    if token is None or not isinstance(token.subject, str) or not token.subject.isascii() or not token.subject.isdecimal():
        raise PermissionError("MCP调用者尚未通过认证")
    user_id = int(token.subject)
    if user_id <= 0:
        raise PermissionError("MCP调用者编号不合法")
    return user_id


class OrderFlowTokenVerifier(TokenVerifier):
    """将项目的MCP凭证核验接入SDK。"""

    def __init__(self, secret_key: str):
        self.secret_key = secret_key

    async def verify_token(
        self,
        token: str,
    ) -> AccessToken | None:
        try:
            payload = decode_mcp_access_token(
                token=token,
                secret_key=self.secret_key,
            )
        except InvalidTokenError:
            return None

        return AccessToken(
            token=token,
            client_id=payload["client_id"],
            subject=payload["sub"],
            scopes=payload["scope"].split(),
            expires_at=int(payload["exp"]),
            resource=payload["aud"],
            claims=payload,
        )
