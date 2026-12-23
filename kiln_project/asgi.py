"""ASGI config for Kiln (Django web/API app + embedded /mcp StreamableHTTP server)."""

from __future__ import annotations

import os
from typing import Any

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kiln_project.settings")

# Initialize Django before importing models/services used by the MCP server.
django_app = get_asgi_application()

from api.services.mcp_server import build_mcp_http_app  # noqa: E402

mcp_app = build_mcp_http_app()


def build_root_asgi_app(django_asgi_app: Any, mcp_asgi_app: Any) -> Any:
    """Create the root ASGI router dispatching /mcp to MCPServer and everything else to Django."""

    async def _application(scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await mcp_asgi_app(scope, receive, send)
            return

        if scope_type == "http":
            path = scope.get("path", "")
            if path in ("/mcp", "/mcp/"):
                if path == "/mcp/":
                    scope = dict(scope)
                    scope["path"] = "/mcp"
                    if scope.get("raw_path") == b"/mcp/":
                        scope["raw_path"] = b"/mcp"
                await mcp_asgi_app(scope, receive, send)
                return

        await django_asgi_app(scope, receive, send)

    return _application


application = build_root_asgi_app(django_app, mcp_app)
