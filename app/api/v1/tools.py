import base64
import binascii
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import UtilSAGError
from app.models.enums import EstadoComponente
from app.schemas.tools import (
    BorradorUSGOMRequest,
    BorradorUSGOMResponse,
    ConsultarComponenteResponse,
    ConsultarHistorialEquipoResponse,
    ConsultarStockResponse,
    EquipoDetalle,
    LaboratorioItem,
    RegistrarBajaComponenteRequest,
    RegistrarBajaComponenteResponse,
    RegistrarBajaRequest,
    RegistrarBajaResponse,
    RegistrarMovimientoRequest,
    RegistrarMovimientoResponse,
    SubirEvidenciaRequest,
    SubirEvidenciaResponse,
)
from app.services import tools_service

router = APIRouter(prefix="/tools", tags=["tools"])
_EVIDENCIAS_DIR = Path(__file__).resolve().parents[3] / "uploads" / "bajas"


@router.get(
    "/stock",
    response_model=ConsultarStockResponse,
    summary="Consultar stock de componentes",
)
async def consultar_stock_endpoint(
    tipo_pieza: str | None = Query(
        default=None, description="Categoría o tipo de pieza (ej. RAM, Storage, PSU)"
    ),
    ubicacion: str | None = Query(
        default=None, description="Nombre o filtro de laboratorio/almacén"
    ),
    estado: EstadoComponente | None = Query(
        default=None,
        description="Estado del componente (opcional; si se omite devuelve todos los estados)",
    ),
    db: AsyncSession = Depends(get_db),
) -> ConsultarStockResponse:
    return await tools_service.consultar_stock(
        db, tipo_pieza=tipo_pieza, ubicacion=ubicacion, estado=estado
    )


@router.get(
    "/equipos/{codigo_patrimonial}/historial",
    response_model=ConsultarHistorialEquipoResponse,
    summary="Consultar hoja de vida e historial de un equipo",
)
async def consultar_historial_equipo_endpoint(
    codigo_patrimonial: str,
    db: AsyncSession = Depends(get_db),
) -> ConsultarHistorialEquipoResponse:
    return await tools_service.consultar_historial_equipo(
        db, codigo_patrimonial=codigo_patrimonial
    )


@router.get(
    "/componentes/buscar",
    response_model=ConsultarComponenteResponse,
    summary="Buscar componente por codigo_origen, codigo_patrimonial o numero_serie",
)
async def buscar_componente_endpoint(
    codigo: str = Query(
        ...,
        min_length=1,
        description="Identificador del componente (codigo_origen, SBN, serie o ID)",
    ),
    db: AsyncSession = Depends(get_db),
) -> ConsultarComponenteResponse:
    return await tools_service.buscar_componente(db, codigo=codigo)


@router.get(
    "/laboratorios",
    response_model=list[LaboratorioItem],
    summary="Listar laboratorios y almacenes registrados",
)
async def listar_laboratorios_endpoint(
    db: AsyncSession = Depends(get_db),
) -> list[LaboratorioItem]:
    return await tools_service.listar_laboratorios(db)


@router.get(
    "/equipos",
    response_model=list[EquipoDetalle],
    summary="Listar equipos (PCs) opcionalmente filtrados por laboratorio",
)
async def listar_equipos_endpoint(
    laboratorio_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=8, ge=1, le=50),
    db: AsyncSession = Depends(get_db),
) -> list[EquipoDetalle]:
    return await tools_service.listar_equipos(
        db, laboratorio_id=laboratorio_id, limit=limit
    )


@router.post(
    "/movimientos",
    response_model=RegistrarMovimientoResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar traslado/movimiento de componente (SERIALIZABLE + FOR UPDATE)",
)
async def registrar_movimiento_endpoint(
    payload: RegistrarMovimientoRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RegistrarMovimientoResponse:
    client_ip = request.client.host if request.client else None
    return await tools_service.registrar_movimiento(db, payload, ip_address=client_ip)


@router.post(
    "/bajas",
    response_model=RegistrarBajaComponenteResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar propuesta técnica preliminar de baja de componente",
)
async def registrar_baja_componente_endpoint(
    payload: RegistrarBajaComponenteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RegistrarBajaComponenteResponse:
    client_ip = request.client.host if request.client else None
    return await tools_service.registrar_baja_componente(
        db, payload, ip_address=client_ip
    )


@router.post(
    "/evidencias",
    response_model=SubirEvidenciaResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Guardar fotografía de evidencia técnica en uploads/bajas/ y devolver referencia",
)
async def subir_evidencia_baja_endpoint(
    payload: SubirEvidenciaRequest,
) -> SubirEvidenciaResponse:
    try:
        raw = base64.b64decode(payload.imagen_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UtilSAGError(
            "La imagen de evidencia no es un Base64 válido.",
            status_code=422,
            error_code="INVALID_EVIDENCE_IMAGE",
        ) from exc

    sha_short = hashlib.sha256(raw).hexdigest()[:10]
    ext = Path(payload.filename).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        ext = ".jpg"

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_name = f"baja_{stamp}_{sha_short}{ext}"
    _EVIDENCIAS_DIR.mkdir(parents=True, exist_ok=True)
    (_EVIDENCIAS_DIR / safe_name).write_bytes(raw)

    return SubirEvidenciaResponse(
        evidencia_foto_ref=f"uploads/bajas/{safe_name}",
        sha256_short=sha_short,
        bytes_size=len(raw),
    )


@router.post(
    "/registrar-baja",
    response_model=RegistrarBajaResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar baja técnica interna (DEFECTUOSO/INOPERATIVO) con evidencia obligatoria",
)
async def registrar_baja_tecnica_endpoint(
    payload: RegistrarBajaRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> RegistrarBajaResponse:
    client_ip = request.client.host if request.client else None
    return await tools_service.registrar_baja_tecnica(
        db, payload, ip_address=client_ip
    )


@router.post(
    "/borrador-usgom",
    response_model=BorradorUSGOMResponse,
    summary="Generar borrador formal de informe técnico preliminar para USGOM",
)
async def generar_borrador_usgom_endpoint(
    payload: BorradorUSGOMRequest,
    db: AsyncSession = Depends(get_db),
) -> BorradorUSGOMResponse:
    return await tools_service.generar_borrador_solicitud_usgom(
        db, baja_id=payload.baja_id
    )

