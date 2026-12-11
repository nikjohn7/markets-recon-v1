"""The dashboard web app: FastAPI with server-rendered Jinja2 templates.

URL map (every router follows it; `bid` is a 12-hex batch ID, `sid` a summary ID):

    GET  /                                        home: new batch, how it works, setup check, recent summaries, batches
    GET  /batches/new                             new batch form
    POST /batches                                 create a draft batch from one upload (CSV and files, folder or .zip)
    GET  /batches/{bid}/setup                     draft: check, outputs, models and access, group notes, Review and start
    POST /batches/{bid}/files                     add or replace uploads (draft only)
    POST /batches/{bid}/models                    save the draft's choices; preset buttons without JavaScript
    POST /batches/{bid}/delete                    delete the batch and its summaries (refused while running)
    GET  /batches/{bid}/group-notes               group notes: preview, 1-call approval, resolved groups
    POST /batches/{bid}/group-notes               upload notes + preview grouping request
    POST /batches/{bid}/group-notes/approve       approve the 1-call grouping request and resolve it in the background
    POST /batches/{bid}/group-notes/remove        set the draft's notes and grouping records aside (nothing deleted)
    POST /batches/{bid}/plan                      freeze the plan -> redirect to the Review and start overview
    GET  /batches/{bid}                           overview in every state (draft redirects to /setup)
    GET  /batches/{bid}/progress.json             polling data for the running overview
    POST /batches/{bid}/approve                   Start: write the approval for the plan hash and safety cap, then
                                                  start (workers, optional rounds)
    POST /batches/{bid}/stop                      stop the batch
    POST /batches/{bid}/resume                    resume or continue with the next round (optionally a higher cap)
    GET  /batches/{bid}/results                   results table (?result=<id> opens the evidence panel; filters, search, paging)
    GET  /batches/{bid}/results/{result_id}       evidence panel
    GET  /batches/{bid}/failures                  failures
    GET  /batches/{bid}/sources/{source_id}/pages/{page}.png   one PDF page of a frozen input
    GET  /batches/{bid}/sources/{source_id}/document           frozen Markdown shown as text
    GET  /batches/{bid}/outputs                   outputs (exports + summary runs)
    GET  /batches/{bid}/downloads/{name}          results/failures spreadsheets and results.json
    GET  /batches/{bid}/summaries                 summary form
    POST /batches/{bid}/summaries                 freeze a summary plan with a generated ID, approve it and start it
    GET  /batches/{bid}/summaries/{sid}           summary page in every state
    POST /batches/{bid}/summaries/{sid}/approve   approve + start a summary that is ready to start
    POST /batches/{bid}/summaries/{sid}/delete    delete one summary (refused while running)
    POST /batches/{bid}/summaries/{sid}/stop
    POST /batches/{bid}/summaries/{sid}/resume
    GET  /batches/{bid}/summaries/{sid}/progress.json
    GET  /batches/{bid}/summaries/{sid}/downloads/{name}   binder, firm pages zip, digests zip

Routers: `routes_batches` (home, new batch, setup, group notes, plan),
`routes_overview` (overview states, approve, stop, resume, progress JSON),
`routes_results` (results, evidence, failures, page and document serving),
`routes_outputs` (outputs, downloads, summaries).

Request safety: requests must name an allowed host, and every non-GET
request must carry the per-installation form token as the form field
`csrf_token` or the header `X-CSRF-Token`. Responses forbid framing and
inline scripts; page scripts live in `/static`.
"""
from __future__ import annotations

import hmac
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from marketsrecon.app import formatting, routes_batches, routes_outputs, routes_overview, routes_results
from marketsrecon.app.errors import AppError, classify, invalid, not_found
from marketsrecon.app.storage import DataDir
from marketsrecon.app.web import render, wants_json
from marketsrecon.app.worker import ProcessLauncher

APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"
DEFAULT_HOSTS = ("localhost", "127.0.0.1", "testserver")
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; style-src-attr 'unsafe-inline'; "
    "script-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


async def require_form_token(request: Request) -> None:
    """Refuse a non-GET request without the installation's form token (403)."""
    if request.method in SAFE_METHODS:
        return
    expected = request.app.state.form_token
    supplied = request.headers.get("x-csrf-token")
    if not supplied:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get("csrf_token")
            supplied = value if isinstance(value, str) else None
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise AppError("invalid", "Request refused.", "The form token is missing or wrong. Reload the page and try again.", 403)


def _error_response(request: Request, error: AppError):
    if wants_json(request):
        return JSONResponse(error.as_json(), status_code=error.status_code)
    return render(request, "error.html", {"error": error}, status_code=error.status_code)


def create_app(data_dir: str | Path, *, launcher=None, allowed_hosts=None) -> FastAPI:
    """Build the app over `data_dir`; `launcher` defaults to `worker.ProcessLauncher()`."""
    data = DataDir(data_dir, launcher=launcher if launcher is not None else ProcessLauncher())
    app = FastAPI(
        title="Markets Recon", docs_url=None, redoc_url=None, openapi_url=None,
        dependencies=[Depends(require_form_token)],
    )
    hosts = [*DEFAULT_HOSTS, *(allowed_hosts or ())]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(dict.fromkeys(hosts)))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.autoescape = True
    formatting.register(templates.env)
    token = data.form_token()
    templates.env.globals["csrf_token"] = token

    app.state.data = data
    app.state.launcher = data.launcher
    app.state.templates = templates
    app.state.form_token = token
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        return _error_response(request, exc)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404:
            error = not_found()
        elif exc.status_code == 405:
            error = AppError("invalid", "Request refused.", "This address does not accept that request.", 405)
        else:
            error = AppError("service", "Request refused.", str(exc.detail), exc.status_code)
        return _error_response(request, error)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return _error_response(request, invalid("A required field is missing or not valid."))

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        return _error_response(request, classify(exc))

    for module in (routes_batches, routes_overview, routes_results, routes_outputs):
        app.include_router(module.router)
    return app
