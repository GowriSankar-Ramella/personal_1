"""Building the FastAPI application.

    app = create_app()                  # uses the normal settings
    uvicorn.run(app, host=..., port=...)

Who can reach it:
  - It listens on 127.0.0.1 only (settings refuse anything else), so other
    machines on the same wifi cannot connect at all.
  - Every /api request needs the token from .env (DA_API_TOKEN).
  - The Host header must be a local name. This blocks "DNS rebinding", where
    a web page you visit tricks your browser into calling local services.
  - No CORS headers are sent, so other websites' scripts can't read answers.
  - The docs page's files are served from this machine (no CDN), keeping the
    "only LLM calls leave the machine" promise.
"""
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.staticfiles import StaticFiles

from assistant.api.background import build_background_router, build_feed_router
from assistant.api.errors import install_error_handlers
from assistant.api.knowledge_routes import build_knowledge_router
from assistant.api.llm_routes import build_llm_router
from assistant.api.middleware import RateLimiter, install_middleware
from assistant.api.routes import build_router
from assistant.api.run_routes import build_runs_router
from assistant.config import SettingsError, ensure_data_dirs, init_settings
from assistant.db import init_db
from assistant.observability import obs
from assistant.services import AppContext

LOCAL_HOSTS = ["127.0.0.1", "localhost", "::1", "[::1]"]
MIN_TOKEN_LENGTH = 16


def check_can_serve(settings) -> None:
    token = settings.api_token.get_secret_value() if settings.api_token else ""
    if len(token) < MIN_TOKEN_LENGTH or token.startswith("change-me"):
        raise SettingsError(
            f"Set DA_API_TOKEN in .env to a random value of at least {MIN_TOKEN_LENGTH} characters "
            "before starting the API. `assistant new-token` prints one you can paste.")


def create_app(settings_manager=None, engine=None, background: bool = True, providers: dict | None = None) -> FastAPI:
    """background=False: don't start the scheduler and worker threads (tests drive them by hand).
    providers: model providers (tests pass fakes); default = the real ones."""
    manager = settings_manager or init_settings()
    settings = manager.current
    check_can_serve(settings)
    ensure_data_dirs(settings)
    obs.configure(settings.runs_dir)
    ctx = AppContext(manager, engine or init_db(settings), providers)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            ctx.start_background()         # scheduler + worker: missed work is handled first
        yield
        ctx.stop_background()              # running jobs finish; waiting ones stay queued for next time

    app = FastAPI(title="Desktop Assistant API", version="2.0",
                  description="Local API. Authorize with your DA_API_TOKEN. "
                              "v1 is deprecated (see Sunset header); use v2.",
                  docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.ctx = ctx

    install_error_handlers(app)
    install_middleware(app, lambda: ctx.settings, RateLimiter())
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)

    app.include_router(build_router(1))
    app.include_router(build_router(2))
    app.include_router(build_background_router())
    app.include_router(build_feed_router())
    app.include_router(build_llm_router())
    app.include_router(build_knowledge_router())
    app.include_router(build_runs_router())

    @app.get("/health", tags=["meta"])
    def health() -> dict:
        return {"status": "ok", "api_versions": {"v1": "deprecated", "v2": "current"}}

    app.mount("/static/swagger", StaticFiles(directory=swagger_ui_files()), name="swagger")

    @app.get("/docs", include_in_schema=False)
    def docs():
        return get_swagger_ui_html(openapi_url="/openapi.json", title="Desktop Assistant API",
                                   swagger_js_url="/static/swagger/swagger-ui-bundle.js",
                                   swagger_css_url="/static/swagger/swagger-ui.css",
                                   swagger_favicon_url="data:,")
    return app


def swagger_ui_files() -> Path:
    """The Swagger UI 5 files shipped in the swagger-ui-py package (found without importing it,
    as its own code is for other web frameworks). Swagger UI 5 is needed: FastAPI describes the
    API in OpenAPI 3.1, which Swagger UI 4 cannot show ("Unable to render this definition")."""
    spec = importlib.util.find_spec("swagger_ui")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("the swagger-ui-py package is missing: pip install -r requirements.txt")
    return Path(spec.submodule_search_locations[0]) / "static"
