"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response, StreamingResponse

from app.api.routes import health, environments, scenarios, runs, repos, steps, browsers, auth, users, schedules, seed, test_session, projects, pages, parser, recorder, stream
from app.api.routes import settings as settings_routes
from app.config import get_settings
from app.database import engine
from app.models import Base


class PublicCORSMiddleware(BaseHTTPMiddleware):
    """Custom middleware to add CORS headers for public endpoints."""

    async def dispatch(self, request, call_next):
        # Handle CORS for all recorder endpoints
        if request.url.path.startswith("/api/v1/recorder"):
            # Handle CORS preflight for all recorder endpoints
            if request.method == "OPTIONS":
                return Response(
                    status_code=200,
                    headers={
                        "Access-Control-Allow-Origin": "*",
                        "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
                        "Access-Control-Max-Age": "86400",
                        "Content-Length": "0",
                    },
                )
            response = await call_next(request)
            # response.headers is already mutable and backed by the response.
            # Wrapping it in MutableHeaders(...) edits a copy and the headers
            # never reach the browser.
            headers = response.headers
            headers["Access-Control-Allow-Origin"] = "*"
            headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
            headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
            # Cache snippet for 1 hour
            if request.url.path == "/api/v1/recorder/snippet.js":
                headers["Cache-Control"] = "public, max-age=3600"
            return response

        response = await call_next(request)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    # Startup: create tables if they don't exist (dev only, use migrations in prod)
    # Base.metadata.create_all(bind=engine)
    yield
    # Shutdown: cleanup if needed


settings = get_settings()


API_SURFACES = ("full", "ingest")

# Routers that make up the admin API. They are never mounted on the ingest app.
ADMIN_ROUTERS = [
    (projects.router, "Projects"),
    (environments.router, "Environments"),
    (pages.router, "Pages"),
    (scenarios.router, "Scenarios"),
    (runs.router, "Test Runs"),
    (repos.router, "Repositories"),
    (steps.router, "Custom Steps"),
    (browsers.router, "Browsers"),
    (auth.router, "Authentication"),
    (users.router, "Users"),
    (schedules.router, "Schedules"),
    (seed.router, "Seed Data"),
    (test_session.router, "Test Sessions"),
    (settings_routes.router, "Settings"),
    (parser.router, "Parser"),
    (recorder.router, "Recorder"),
    (stream.router, "Streaming"),
]


def create_app(surface: str = "full") -> FastAPI:
    """Build the API for one surface.

    "ingest" is what the public route serves: the recorder snippet and the
    start/events/stop collection endpoints, nothing else (no docs, no session
    listing or contents). "full" is the admin API behind the VPN-only route; it
    also includes the collection endpoints so internal clients can use them.
    """
    if surface not in API_SURFACES:
        raise ValueError(f"API_SURFACE must be one of {API_SURFACES}, got {surface!r}")
    ingest_only = surface == "ingest"

    app = FastAPI(
        title="Sliples Ingest API" if ingest_only else "Sliples API",
        description="Web UI Automation Testing Platform",
        version="0.1.0",
        lifespan=lifespan,
        # The ingest app publishes no schema or docs.
        **({"docs_url": None, "redoc_url": None, "openapi_url": None} if ingest_only else {}),
    )

    # Custom CORS middleware for public endpoints like recorder snippet
    # Must be added LAST (runs first - LIFO order)
    # This handles OPTIONS preflight and sets CORS headers
    app.add_middleware(PublicCORSMiddleware)

    if not ingest_only:
        # CORS middleware - for all endpoints
        # When using wildcard origins, set allow_credentials to False (CORS spec requirement)
        cors_origins = settings.cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=cors_origins != ["*"],
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
        )

    # Health is mounted on both: probes hit the pod directly. The public route
    # only forwards /api/v1/recorder, so it is not reachable from outside.
    app.include_router(health.router, prefix="/api/v1", tags=["Health"])
    app.include_router(recorder.public_router, prefix="/api/v1", tags=["Event Collection"])

    if not ingest_only:
        for router, tag in ADMIN_ROUTERS:
            app.include_router(router, prefix="/api/v1", tags=[tag])
        _add_admin_extras(app)

    return app


def _add_admin_extras(app: FastAPI) -> None:
    """Root, plugin marketplace manifest and API docs: admin app only."""
    from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html
    from fastapi.responses import JSONResponse

    @app.get("/")
    async def root():
        """Root endpoint."""
        return {
            "name": "Sliples API",
            "version": "0.1.0",
            "docs": "https://sliples.agantis.team/api/v1/docs",
        }

    @app.get("/api/v1/claude-marketplace.json", include_in_schema=False)
    async def claude_marketplace():
        """Serve the Claude Code plugin marketplace manifest."""
        manifest = {
            "$schema": "https://anthropic.com/claude-code/marketplace.schema.json",
            "name": "sliples",
            "description": "Sliples plugins for Claude Code — UI recording analysis and test automation tools",
            "owner": {
                "name": "Agantis",
                "email": "hello@agantis.team"
            },
            "plugins": [
                {
                    "name": "sliples-recorder",
                    "description": "Authenticate with Sliples via browser OAuth and analyse front-end recording sessions. Browse sessions, inspect event streams, and get AI analysis of user behaviour — no API keys needed.",
                    "author": {"name": "Agantis"},
                    "category": "testing",
                    "source": {
                        "source": "git-subdir",
                        "url": "https://github.com/Clevacard/sliples.git",
                        "path": ".claude/plugins/sliples-recorder",
                        "ref": "main"
                    },
                    "homepage": "https://sliples.agantis.team"
                }
            ]
        }
        return JSONResponse(
            content=manifest,
            headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=300"},
        )

    @app.get("/api/v1/docs", include_in_schema=False)
    async def custom_swagger():
        return get_swagger_ui_html(
            openapi_url="/api/v1/openapi.json",
            title="Sliples API Docs",
        )

    @app.get("/api/v1/redoc", include_in_schema=False)
    async def custom_redoc():
        return get_redoc_html(
            openapi_url="/api/v1/openapi.json",
            title="Sliples API Docs",
        )

    @app.get("/api/v1/openapi.json", include_in_schema=False)
    async def custom_openapi():
        return app.openapi()


app = create_app(settings.api_surface)
