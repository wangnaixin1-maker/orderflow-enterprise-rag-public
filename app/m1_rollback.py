"""Serve authorized M1 reads when the knowledge write path is paused."""

from starlette._utils import get_route_path
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


# These legacy route families can read knowledge without the M1 scope.
LEGACY_KNOWLEDGE_PATHS = ("/knowledge", "/documents", "/document-versions", "/document-processing-runs", "/ai")


class M1RollbackGateway:
    def __init__(self, legacy_app: ASGIApp, scoped_app: ASGIApp):
        self.legacy_app = legacy_app
        self.scoped_app = scoped_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.legacy_app(scope, receive, send)
            return
        path = get_route_path(scope)
        scoped = path == "/m1" or path.startswith("/m1/")
        legacy_knowledge = any(path == prefix or path.startswith(prefix + "/") for prefix in LEGACY_KNOWLEDGE_PATHS)
        if legacy_knowledge or (scoped and scope["method"] not in {"GET", "HEAD"}):
            response = JSONResponse({"detail": "KNOWLEDGE_ROLLBACK_ACTIVE"}, status_code=503,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        app = self.scoped_app if scoped else self.legacy_app
        await app(scope, receive, send)
