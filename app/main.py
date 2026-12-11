from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1.admin_web import router as admin_web_router
from app.api.v1.router import api_router
from app.api.v1.scanner import router as scanner_router
from app.core.config import get_settings
from app.core.database import engine
from app.core.exceptions import UtilSAGError

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    debug=settings.DEBUG,
    lifespan=lifespan,
)


@app.exception_handler(UtilSAGError)
async def utilsag_exception_handler(_: Request, exc: UtilSAGError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error_code": exc.error_code, "detail": exc.message},
    )


_APP_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _APP_DIR / "static"
_UPLOADS_DIR = _APP_DIR.parent / "uploads"
_STATIC_DIR.mkdir(parents=True, exist_ok=True)
_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
app.mount("/uploads", StaticFiles(directory=str(_UPLOADS_DIR)), name="uploads")

app.include_router(api_router, prefix=settings.API_V1_PREFIX)
app.include_router(scanner_router)
app.include_router(admin_web_router)

