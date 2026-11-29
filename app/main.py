import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.config import ApiSettings
from app.monitor import PublicStatus, StreamMonitor

ASSET_ROOT = Path(__file__).parent / "static"


def create_app(
    settings: ApiSettings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    if settings is None:
        try:
            settings = ApiSettings()
        except ValueError:
            raise RuntimeError("Invalid API configuration; check environment settings") from None

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        async with httpx.AsyncClient(
            base_url=str(settings.icecast_url),
            auth=("admin", settings.icecast_admin_password.get_secret_value()),
            timeout=2,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            monitor = StreamMonitor(settings, client)
            application.state.monitor = monitor
            await monitor.refresh()
            task = asyncio.create_task(monitor.run())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    application = FastAPI(
        title="Live Audio",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "media-src 'self'; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/", include_in_schema=False)
    async def index():
        return FileResponse(ASSET_ROOT / "index.html")

    @application.get("/health/live")
    async def live():
        return {"status": "ok"}

    @application.get("/health/ready")
    async def ready(request: Request):
        available = request.app.state.monitor.ready
        return JSONResponse(
            {"status": "ready" if available else "unavailable"},
            status_code=200 if available else 503,
        )

    @application.get("/api/v1/stream/status", response_model=PublicStatus)
    async def stream_status(request: Request):
        return request.app.state.monitor.status

    application.mount("/static", StaticFiles(directory=ASSET_ROOT), name="static")
    return application
