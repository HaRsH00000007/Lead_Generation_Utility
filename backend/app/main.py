"""FastAPI application entrypoint."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api.routes import router as leadgen_router
from .config import settings
from .db.session import init_db
from .logging_config import configure_logging
from .services.job_service import recover_orphaned_jobs, registry

logger = logging.getLogger(__name__)

FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(settings.log_level, json_output=settings.environment != "development")
    init_db()
    orphaned = recover_orphaned_jobs()
    if orphaned:
        logger.warning("Marked %d interrupted job(s) as failed on startup.", orphaned)
    logger.info("%s started (env=%s)", settings.app_name, settings.environment)
    try:
        yield
    finally:
        await registry.shutdown()
        logger.info("Shutdown complete.")


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description=(
        "Discovers and extracts public B2B contact information from a supplied "
        "public source URL. Discovery, extraction, cleaning, scoring and export only "
        "- this utility never sends email."
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "X-Lead-Count"],
)

app.include_router(leadgen_router)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Surface the first validation message plainly - the UI shows it verbatim."""
    errors = exc.errors()
    detail = "Invalid request."
    if errors:
        first = errors[0]
        message = str(first.get("msg", "")).replace("Value error, ", "")
        field = ".".join(str(p) for p in first.get("loc", []) if p not in ("body", "query"))
        detail = f"{field}: {message}" if field else message
    return JSONResponse(status_code=422, content={"detail": detail})


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "app": settings.app_name,
        "environment": settings.environment,
        "running_jobs": registry.running_count,
    }


# Serve the built frontend when it exists, so the whole tool runs from one
# process in production. In development Vite serves the UI on :5173.
if FRONTEND_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(FRONTEND_DIST / "index.html")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> FileResponse:
        candidate = FRONTEND_DIST / full_path
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")
