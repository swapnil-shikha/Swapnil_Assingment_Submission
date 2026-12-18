"""HTTP service exposing GET /tools, POST /tools/{tool_name}, and POST /reset."""

from __future__ import annotations

import json

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.schemas import ERROR_CODES_GUIDE, TOOL_DEFINITIONS
from app.store import DataStore
from app.tools import TOOL_REGISTRY, dispatch_tool

store = DataStore()


async def get_tools(request: Request) -> JSONResponse:
    """Return tool schemas, usage guidance, and error code meanings for the model."""
    return JSONResponse(
        {
            "tools": TOOL_DEFINITIONS,
            "error_codes": ERROR_CODES_GUIDE,
        }
    )


async def call_tool(request: Request) -> JSONResponse:
    """Execute one of the eight tools under strict caller authentication and policy rules."""
    tool_name = request.path_params["tool_name"]
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return JSONResponse(
            {
                "ok": False,
                "error": {
                    "code": "invalid_request",
                    "message": "Request body must be valid JSON.",
                },
            },
            status_code=400,
        )

    result = dispatch_tool(store, tool_name, payload)
    status_code = 404 if tool_name not in TOOL_REGISTRY else 200
    return JSONResponse(result, status_code=status_code)


async def reset_state(request: Request) -> JSONResponse:
    """Restore original dataset state and clear actions_log.jsonl."""
    store.reset()
    return JSONResponse({"ok": True, "data": {"reset": True}})


async def health(request: Request) -> JSONResponse:
    """Lightweight liveness check."""
    return JSONResponse({"ok": True, "now": store.now.isoformat()})


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/tools", get_tools, methods=["GET"]),
        Route("/tools/{tool_name}", call_tool, methods=["POST"]),
        Route("/reset", reset_state, methods=["POST"]),
    ]
)
