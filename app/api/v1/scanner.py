from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["scanner"])

_TEMPLATE_PATH = Path(__file__).resolve().parents[2] / "templates" / "scanner.html"


@router.get("/scanner", response_class=HTMLResponse, summary="Mini-App de escaneo QR/SBN")
async def scanner_page() -> HTMLResponse:
    """Sirve la Mini-App ligera compatible con telegram-web-app.js para cámara trasera."""
    html = _TEMPLATE_PATH.read_text(encoding="utf-8")
    return HTMLResponse(content=html)

