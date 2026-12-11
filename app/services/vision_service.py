import base64
import binascii
import json

import cv2
import numpy as np
from pydantic import BaseModel, Field, ValidationError

from app.core.config import get_settings
from app.core.exceptions import UtilSAGError
from app.schemas.agent import VisionOCRRequest, VisionOCRResponse
from app.services.agent_service import _strip_markdown_fences
from app.services.killswitch_service import ensure_agent_active
from app.services.llm_client import GoogleGenAILLMClient, LLMClient

try:
    from pyzbar.pyzbar import decode as _pyzbar_decode
except Exception:  # noqa: BLE001 - libzbar0 puede no estar instalada en el SO
    _pyzbar_decode = None

_VISION_SYSTEM_PROMPT = """Eres un módulo OCR de precisión para placas patrimoniales SBN (Perú), etiquetas con código de barras 1D de la Comisión de Inventario UNMSM-FISI (ej. "CP: 46225215-4696") y números de serie de hardware.
REGLAS:
- La etiqueta puede estar rotada verticalmente o inclinada; léela cuidadosamente en cualquier orientación.
- Las placas patrimoniales SBN tienen 12 dígitos (a veces impresas como 8 dígitos + guion + 4 dígitos, ej. 46225215-4696). Esos 4 dígitos finales SON parte del código SBN, NO son número de serie; devuélvelos juntos sin guiones (ej. "462252154696").
- No inventes dígitos ni letras que no se vean con claridad en la imagen.
- Si la etiqueta está borrosa, cortada o con reflejos, asigna una confianza inferior a 0.90.
"""

MIN_OCR_CONFIDENCE = 0.90


class _VisionPayload(BaseModel):
    codigo_sbn: str | None = None
    numero_serie: str | None = None
    confianza: float = Field(..., ge=0.0, le=1.0)
    observacion: str | None = None


def _extract_qr_code(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("{"):
        try:
            data = json.loads(cleaned)
            for key in ("codigo_patrimonial", "codigo_sbn", "codigo_origen", "codigo", "id"):
                if data.get(key):
                    return str(data[key]).strip()
        except json.JSONDecodeError:
            pass
    return cleaned


def decode_qr_local_bytes(image_bytes: bytes) -> tuple[str, str] | None:
    """Primera capa rápida y gratuita: decodifica QR y códigos de barras 1D con pyzbar y OpenCV."""
    if not image_bytes:
        return None

    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return None

    rotations = (
        img,
        cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE),
        cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE),
        cv2.rotate(img, cv2.ROTATE_180),
    )

    if _pyzbar_decode is not None:
        for rot in rotations:
            try:
                decoded = _pyzbar_decode(rot)
                for item in decoded:
                    raw = item.data.decode("utf-8", errors="ignore").strip()
                    if raw:
                        sym = getattr(item, "type", "CODE")
                        metodo = (
                            "QR_LOCAL_PYZBAR"
                            if sym == "QRCODE"
                            else f"BARCODE_LOCAL_PYZBAR_{sym}"
                        )
                        code = _extract_qr_code(raw)
                        digits = code.replace("-", "").replace(" ", "")
                        if len(digits) == 12 and digits.isdigit():
                            code = digits
                        return code, metodo
            except Exception:  # noqa: BLE001
                pass

    qr_detector = cv2.QRCodeDetector()
    barcode_detector = (
        cv2.barcode.BarcodeDetector() if hasattr(cv2, "barcode") else None
    )
    for rot in rotations:
        try:
            raw_cv, _points, _ = qr_detector.detectAndDecode(rot)
            if raw_cv and raw_cv.strip():
                return _extract_qr_code(raw_cv.strip()), "QR_LOCAL_OPENCV"
        except Exception:  # noqa: BLE001
            pass
        if barcode_detector is not None:
            try:
                ok, infos, _types, _pts = barcode_detector.detectAndDecodeWithType(rot)
                if ok and infos:
                    for info in infos:
                        if info and info.strip():
                            code = _extract_qr_code(info.strip())
                            digits = code.replace("-", "").replace(" ", "")
                            if len(digits) == 12 and digits.isdigit():
                                code = digits
                            return code, "BARCODE_LOCAL_OPENCV"
            except Exception:  # noqa: BLE001
                pass

    return None


async def analizar_placa_ocr(
    payload: VisionOCRRequest,
    *,
    llm_client: LLMClient | None = None,
) -> VisionOCRResponse:
    """Extrae código QR localmente (OpenCV/pyzbar) o placa SBN vía Gemini 2.5 Flash (>= 90%)."""
    ensure_agent_active()

    try:
        image_bytes = base64.b64decode(payload.imagen_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UtilSAGError(
            "La imagen proporcionada no es un Base64 válido.",
            status_code=422,
            error_code="INVALID_IMAGE_BASE64",
        ) from exc

    # Capa 1: lectura QR local rápida y sin consumo de cuota
    qr_local = decode_qr_local_bytes(image_bytes)
    if qr_local is not None:
        codigo_qr, metodo = qr_local
        return VisionOCRResponse(
            codigo_sbn=codigo_qr,
            numero_serie=None,
            confianza=1.0,
            requiere_reintento=False,
            observacion=f"Lectura QR local ({metodo})",
            modelo=f"local:{metodo.lower()}",
        )

    # Capa 2: OCR multimodal nativo con google-genai y salida estructurada Pydantic v2
    settings = get_settings()
    client = llm_client or GoogleGenAILLMClient(settings)

    llm_res = await client.complete_vision_structured(
        system_prompt=_VISION_SYSTEM_PROMPT,
        prompt="Extrae el código patrimonial SBN y número de serie de esta etiqueta.",
        image_bytes=image_bytes,
        mime_type=payload.mime_type,
        response_schema=_VisionPayload,
    )

    try:
        cleaned = _strip_markdown_fences(llm_res.content)
        parsed = _VisionPayload.model_validate(json.loads(cleaned))
    except (json.JSONDecodeError, ValidationError, ValueError) as exc:
        raise UtilSAGError(
            "El módulo de visión no devolvió un JSON válido.",
            status_code=502,
            error_code="VISION_INVALID_JSON",
        ) from exc

    codigo = parsed.codigo_sbn.strip() if parsed.codigo_sbn else None
    serie = parsed.numero_serie.strip() if parsed.numero_serie else None

    if codigo:
        codigo_digits = codigo.replace("-", "").replace(" ", "")
        if len(codigo_digits) == 8 and codigo_digits.isdigit() and serie and len(serie) == 4 and serie.isdigit():
            codigo = f"{codigo_digits}{serie}"
            serie = None
        else:
            codigo = codigo_digits if codigo_digits.isdigit() else codigo

    requiere_reintento = parsed.confianza < MIN_OCR_CONFIDENCE or codigo is None

    return VisionOCRResponse(
        codigo_sbn=codigo,
        numero_serie=serie,
        confianza=parsed.confianza,
        requiere_reintento=requiere_reintento,
        observacion=parsed.observacion,
        modelo=llm_res.model,
    )
