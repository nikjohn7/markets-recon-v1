"""Request helpers shared by the page routers."""
from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from marketsrecon.app.storage import DataDir
from marketsrecon.usage import UsageReport


def data(request: Request) -> DataDir:
    """The app's data directory (with its launcher as `data.launcher`)."""
    return request.app.state.data


def templates(request: Request) -> Jinja2Templates:
    return request.app.state.templates


def render(request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200) -> HTMLResponse:
    """Render a template; `request` and the form token are always in its context."""
    return templates(request).TemplateResponse(request, name, dict(context or {}), status_code=status_code)


def usage_html(request: Request, report: UsageReport) -> str:
    """The overview's autoescaped usage block for progress polling."""
    return templates(request).get_template("_model_usage.html").render(report=report)


def redirect(url: str) -> RedirectResponse:
    """A 303 redirect, for POST-redirect-GET."""
    return RedirectResponse(url, status_code=303)


def wants_json(request: Request) -> bool:
    """JSON for `.json` routes and for requests that accept JSON but not HTML."""
    if request.url.path.endswith(".json"):
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept
