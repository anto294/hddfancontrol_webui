"""Small HTTP helpers shared by the core API (web.py) and the gateway (gateway.py)."""

from __future__ import annotations

import json
from typing import Any

from aiohttp import web

from .codes import code_of


# ---------------------------
#   error_body
# ---------------------------
def error_body(code: str, problems: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """What an error answer says: a word that the web UI translates, and its code in docs/errors.md (ref); so each problem."""
    told = [{**problem, "ref": code_of(f"error.{problem['code']}")} for problem in problems or []]
    return {"error": code, "ref": code_of(f"error.{code}"), "problems": told}


# ---------------------------
#   json_error
# ---------------------------
def json_error(status: int, code: str, problems: list[dict[str, Any]] | None = None) -> web.Response:
    """Build an error answer that the web UI translates by its code."""
    return web.json_response(error_body(code, problems), status=status)


# ---------------------------
#   read_json
# ---------------------------
async def read_json(request: web.Request) -> Any:
    """Read the JSON body, or raise a 400 answer.

    Also for a body nested too deep for the parser (RecursionError), and
    for an integer past Python's limit of digits (a plain ValueError, of
    which JSONDecodeError and UnicodeDecodeError are subclasses), for a
    charset that Python does not know (LookupError), and for half a
    surrogate pair ("\\ud800"), a string that no file, hash or log can
    encode: a 500 would log a traceback for each request, before any login.
    """
    try:
        data = await request.json()
        json.dumps(data, ensure_ascii=False).encode()
        return data
    except (ValueError, LookupError, RecursionError) as err:
        raise web.HTTPBadRequest(text=json.dumps(error_body("invalid_json")), content_type="application/json") from err
