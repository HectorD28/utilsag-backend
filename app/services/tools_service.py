from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    BusinessRuleViolationError,
    ConcurrencyConflictError,
    ResourceNotFoundError,
)
from app.models.enums import EstadoComponente, EstadoEquipo, TipoMovimiento
from app.models.inventory import (
    AuditLog,
    Baja,
    Componente,
    Equipo,
    Laboratorio,
    MovimientoHistorial,
    UsuarioTecnico,
)
from app.schemas.tools import (
    BorradorUSGOMResponse,
    ComponenteEquipoItem,
    ConsultarComponenteResponse,
    ConsultarHistorialEquipoResponse,
    ConsultarStockResponse,
    EquipoDetalle,
    LaboratorioItem,
    MovimientoEquipoItem,
    RegistrarBajaComponenteRequest,
    RegistrarBajaComponenteResponse,
    RegistrarBajaRequest,
    RegistrarBajaResponse,
    RegistrarMovimientoRequest,
    RegistrarMovimientoResponse,
    StockComponenteItem,
    StockResumenItem,
)
from app.services.audit_service import registrar_audit_log
from app.services.killswitch_service import ensure_agent_active

_SERIALIZATION_SQLSTATES = {"40001", "40P01"}


def _is_serialization_error(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate in _SERIALIZATION_SQLSTATES


async def _validar_tecnico_activo(db: AsyncSession, tecnico_id: int) -> UsuarioTecnico:
    tecnico = await db.get(UsuarioTecnico, tecnico_id)
    if tecnico is None:
        raise ResourceNotFoundError(
            f"Técnico con ID {tecnico_id} no encontrado.",
            error_code="TECNICO_NOT_FOUND",
        )
    if not tecnico.activo:
        raise BusinessRuleViolationError(
            f"El técnico con ID {tecnico_id} se encuentra inactivo.",
            error_code="TECNICO_INACTIVO",
        )
    return tecnico


def _determinar_tipo_movimiento(
    equipo_origen_id: int | None,
    equipo_destino_id: int | None,
) -> TipoMovimiento:
    if equipo_origen_id is None and equipo_destino_id is not None:
        return TipoMovimiento.ASIGNACION
    if equipo_origen_id is not None and equipo_destino_id is None:
        return TipoMovimiento.EXTRACCION
    if equipo_origen_id is not None and equipo_destino_id is not None:
        return TipoMovimiento.REEMPLAZO
    return TipoMovimiento.TRASLADO


async def consultar_stock(
    db: AsyncSession,
    *,
    tipo_pieza: str | None = None,
    ubicacion: str | None = None,
    estado: EstadoComponente | None = EstadoComponente.EN_STOCK,
) -> ConsultarStockResponse:
    """Consulta de solo lectura sobre existencias de componentes por tipo y ubicación."""
    stmt = (
        select(Componente, Laboratorio.nombre.label("laboratorio_nombre"))
        .join(Laboratorio, Componente.laboratorio_actual_id == Laboratorio.id)
        .order_by(Laboratorio.nombre, Componente.tipo, Componente.id)
    )

    if tipo_pieza:
        term = f"%{tipo_pieza.strip()}%"
        stmt = stmt.where(
            or_(
                Componente.tipo.ilike(term),
                Componente.descripcion.ilike(term),
                Componente.codigo_origen.ilike(term),
                Componente.codigo_patrimonial.ilike(term),
                Componente.numero_serie.ilike(term),
            )
        )
    if ubicacion:
        stmt = stmt.where(Laboratorio.nombre.ilike(f"%{ubicacion.strip()}%"))
    if estado is not None:
        stmt = stmt.where(Componente.estado == estado)

    rows = (await db.execute(stmt)).all()

    items: list[StockComponenteItem] = []
    resumen_counts: dict[tuple[str, int, str], int] = defaultdict(int)

    for comp, lab_nombre in rows:
        comp_estado = comp.estado or EstadoComponente.EN_STOCK
        items.append(
            StockComponenteItem(
                id=comp.id,
                codigo_origen=comp.codigo_origen,
                tipo=comp.tipo,
                descripcion=comp.descripcion,
                estado=comp_estado,
                codigo_patrimonial=comp.codigo_patrimonial,
                numero_serie=comp.numero_serie,
                es_periferico=bool(comp.es_periferico),
                laboratorio_id=comp.laboratorio_actual_id,
                laboratorio_nombre=lab_nombre,
                equipo_id=comp.equipo_id,
            )
        )
        resumen_counts[(comp.tipo, comp.laboratorio_actual_id, lab_nombre)] += 1

    resumen = [
        StockResumenItem(
            tipo=tipo,
            laboratorio_id=lab_id,
            laboratorio_nombre=lab_nombre,
            cantidad=cantidad,
        )
        for (tipo, lab_id, lab_nombre), cantidad in sorted(resumen_counts.items())
    ]

    return ConsultarStockResponse(total=len(items), resumen=resumen, items=items)


async def consultar_historial_equipo(
    db: AsyncSession,
    *,
    codigo_patrimonial: str,
) -> ConsultarHistorialEquipoResponse:
    """Recupera la hoja de vida, componentes instalados e historial de movimientos de un equipo."""
    codigo = codigo_patrimonial.strip()
    stmt_equipo = (
        select(Equipo, Laboratorio.nombre.label("laboratorio_nombre"))
        .join(Laboratorio, Equipo.laboratorio_id == Laboratorio.id)
        .where(
            or_(
                Equipo.codigo_patrimonial == codigo,
                Equipo.nombre_identificador.ilike(codigo),
            )
        )
    )
    row = (await db.execute(stmt_equipo)).first()
    if row is None:
        raise ResourceNotFoundError(
            f"Equipo con código patrimonial '{codigo}' no encontrado.",
            error_code="EQUIPO_NOT_FOUND",
        )

    equipo, lab_nombre = row

    stmt_comps = (
        select(Componente)
        .where(Componente.equipo_id == equipo.id)
        .order_by(Componente.tipo, Componente.id)
    )
    componentes = (await db.execute(stmt_comps)).scalars().all()

    stmt_movs = (
        select(MovimientoHistorial)
        .where(
            or_(
                MovimientoHistorial.equipo_origen_id == equipo.id,
                MovimientoHistorial.equipo_destino_id == equipo.id,
            )
        )
        .order_by(
            MovimientoHistorial.fecha_movimiento.desc(),
            MovimientoHistorial.id.desc(),
        )
    )
    movimientos = (await db.execute(stmt_movs)).scalars().all()

    return ConsultarHistorialEquipoResponse(
        equipo=EquipoDetalle(
            id=equipo.id,
            codigo_patrimonial=equipo.codigo_patrimonial,
            nombre_identificador=equipo.nombre_identificador,
            tipo=equipo.tipo,
            estado=equipo.estado,
            laboratorio_id=equipo.laboratorio_id,
            laboratorio_nombre=lab_nombre,
            creado_en=equipo.creado_en,
        ),
        componentes_instalados=[
            ComponenteEquipoItem.model_validate(c) for c in componentes
        ],
        historial_movimientos=[
            MovimientoEquipoItem.model_validate(m) for m in movimientos
        ],
    )


async def buscar_componente(
    db: AsyncSession,
    *,
    codigo: str,
) -> ConsultarComponenteResponse:
    """Busca un componente por codigo_origen, codigo_patrimonial, numero_serie o ID numérico."""
    term = codigo.strip()
    filters = [
        Componente.codigo_origen.ilike(term),
        Componente.codigo_patrimonial == term,
        Componente.numero_serie.ilike(term),
    ]
    if term.isdigit() and len(term) <= 9:
        filters.append(Componente.id == int(term))

    stmt = (
        select(Componente, Laboratorio.nombre.label("laboratorio_nombre"))
        .join(Laboratorio, Componente.laboratorio_actual_id == Laboratorio.id)
        .where(or_(*filters))
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        raise ResourceNotFoundError(
            f"Componente con identificador '{term}' no encontrado.",
            error_code="COMPONENTE_NOT_FOUND",
        )

    comp, lab_nombre = row

    equipo_detalle: EquipoDetalle | None = None
    if comp.equipo_id is not None:
        eq_row = (
            await db.execute(
                select(Equipo, Laboratorio.nombre.label("laboratorio_nombre"))
                .join(Laboratorio, Equipo.laboratorio_id == Laboratorio.id)
                .where(Equipo.id == comp.equipo_id)
            )
        ).first()
        if eq_row is not None:
            eq, eq_lab = eq_row
            equipo_detalle = EquipoDetalle(
                id=eq.id,
                codigo_patrimonial=eq.codigo_patrimonial,
                nombre_identificador=eq.nombre_identificador,
                tipo=eq.tipo,
                estado=eq.estado,
                laboratorio_id=eq.laboratorio_id,
                laboratorio_nombre=eq_lab,
                creado_en=eq.creado_en,
            )

    stmt_movs = (
        select(MovimientoHistorial)
        .where(MovimientoHistorial.componente_id == comp.id)
        .order_by(
            MovimientoHistorial.fecha_movimiento.desc(),
            MovimientoHistorial.id.desc(),
        )
    )
    movimientos = (await db.execute(stmt_movs)).scalars().all()

    return ConsultarComponenteResponse(
        componente=StockComponenteItem(
            id=comp.id,
            codigo_origen=comp.codigo_origen,
            tipo=comp.tipo,
            descripcion=comp.descripcion,
            estado=comp.estado or EstadoComponente.EN_STOCK,
            codigo_patrimonial=comp.codigo_patrimonial,
            numero_serie=comp.numero_serie,
            es_periferico=bool(comp.es_periferico),
            laboratorio_id=comp.laboratorio_actual_id,
            laboratorio_nombre=lab_nombre,
            equipo_id=comp.equipo_id,
        ),
        equipo=equipo_detalle,
        historial_movimientos=[
            MovimientoEquipoItem.model_validate(m) for m in movimientos
        ],
    )


async def listar_laboratorios(db: AsyncSession) -> list[LaboratorioItem]:
    """Devuelve el catálogo de laboratorios y almacenes."""
    stmt = select(Laboratorio).order_by(Laboratorio.id)
    labs = (await db.execute(stmt)).scalars().all()
    return [
        LaboratorioItem(
            id=lab.id,
            nombre=lab.nombre,
            es_almacen=bool(lab.es_almacen),
        )
        for lab in labs
    ]


async def listar_equipos(
    db: AsyncSession,
    *,
    laboratorio_id: int | None = None,
    limit: int = 12,
) -> list[EquipoDetalle]:
    """Devuelve los equipos registrados (opcionalmente filtrados por laboratorio)."""
    stmt = (
        select(Equipo, Laboratorio.nombre.label("laboratorio_nombre"))
        .join(Laboratorio, Equipo.laboratorio_id == Laboratorio.id)
        .where(Equipo.estado != EstadoEquipo.DADO_DE_BAJA)
        .order_by(Equipo.nombre_identificador, Equipo.id)
        .limit(max(1, min(limit, 50)))
    )
    if laboratorio_id is not None:
        stmt = stmt.where(Equipo.laboratorio_id == laboratorio_id)

    rows = (await db.execute(stmt)).all()
    return [
        EquipoDetalle(
            id=eq.id,
            codigo_patrimonial=eq.codigo_patrimonial,
            nombre_identificador=eq.nombre_identificador,
            tipo=eq.tipo,
            estado=eq.estado,
            laboratorio_id=eq.laboratorio_id,
            laboratorio_nombre=lab_nombre,
            creado_en=eq.creado_en,
        )
        for eq, lab_nombre in rows
    ]


def _format_asiento_id(movimiento_id: int, fecha: datetime | None = None) -> str:
    year = fecha.year if fecha is not None else datetime.now(timezone.utc).year
    return f"MOV-{year}-{movimiento_id:04d}"


async def registrar_movimiento(
    db: AsyncSession,
    payload: RegistrarMovimientoRequest,
    *,
    ip_address: str | None = None,
) -> RegistrarMovimientoResponse:
    """Ejecuta un traslado/asignación/extracción de componente con bloqueo SELECT FOR UPDATE."""
    ensure_agent_active()
    try:
        await _validar_tecnico_activo(db, payload.tecnico_id)

        if payload.idempotency_key:
            existing_audit = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.accion == "TRASLADO_COMPONENTE",
                        AuditLog.datos_nuevos["idempotency_key"].astext
                        == payload.idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_audit is not None:
                raise ConcurrencyConflictError(
                    "Esta confirmación de traslado ya fue procesada anteriormente.",
                    error_code="DUPLICATE_CONFIRMATION",
                )

        comp = (
            await db.execute(
                select(Componente)
                .where(Componente.id == payload.id_pieza)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if comp is None:
            raise ResourceNotFoundError(
                f"Componente con ID {payload.id_pieza} no encontrado.",
                error_code="COMPONENTE_NOT_FOUND",
            )

        if comp.estado == EstadoComponente.DADO_DE_BAJA:
            raise BusinessRuleViolationError(
                "No se puede mover un componente con estado DADO_DE_BAJA.",
                error_code="COMPONENTE_DADO_DE_BAJA",
            )

        if comp.laboratorio_actual_id != payload.origen_id:
            raise ConcurrencyConflictError(
                f"El componente {comp.id} ya no se encuentra en el laboratorio origen {payload.origen_id} "
                f"(ubicación actual: {comp.laboratorio_actual_id}).",
                error_code="ORIGEN_MISMATCH",
            )

        lab_destino = await db.get(Laboratorio, payload.destino_id)
        if lab_destino is None:
            raise ResourceNotFoundError(
                f"Laboratorio destino con ID {payload.destino_id} no encontrado.",
                error_code="LABORATORIO_NOT_FOUND",
            )

        if payload.origen_id == payload.destino_id:
            raise BusinessRuleViolationError(
                "No se puede trasladar una pieza al mismo espacio de origen. Selecciona una ubicación destino diferente.",
                error_code="MOVIMIENTO_REDUNDANTE",
            )

        if payload.equipo_destino_id is not None:
            equipo_dest = (
                await db.execute(
                    select(Equipo)
                    .where(Equipo.id == payload.equipo_destino_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if equipo_dest is None:
                raise ResourceNotFoundError(
                    f"Equipo destino con ID {payload.equipo_destino_id} no encontrado.",
                    error_code="EQUIPO_NOT_FOUND",
                )
            if equipo_dest.estado == EstadoEquipo.DADO_DE_BAJA:
                raise BusinessRuleViolationError(
                    "No se puede instalar un componente en un equipo DADO_DE_BAJA.",
                    error_code="EQUIPO_DADO_DE_BAJA",
                )
            if equipo_dest.laboratorio_id != payload.destino_id:
                raise BusinessRuleViolationError(
                    f"El equipo destino {equipo_dest.id} pertenece al laboratorio {equipo_dest.laboratorio_id}, "
                    f"no al laboratorio destino {payload.destino_id}.",
                    error_code="EQUIPO_LABORATORIO_MISMATCH",
                )

        equipo_origen_id = comp.equipo_id
        estado_anterior = comp.estado
        datos_anteriores = {
            "laboratorio_actual_id": comp.laboratorio_actual_id,
            "equipo_id": comp.equipo_id,
            "estado": estado_anterior.value if estado_anterior else None,
        }

        tipo_mov = _determinar_tipo_movimiento(
            equipo_origen_id, payload.equipo_destino_id
        )

        if estado_anterior == EstadoComponente.DEFECTUOSO:
            nuevo_estado = EstadoComponente.DEFECTUOSO
        elif payload.equipo_destino_id is not None or not bool(lab_destino.es_almacen):
            nuevo_estado = EstadoComponente.INSTALADO
        else:
            nuevo_estado = EstadoComponente.EN_STOCK

        comp.laboratorio_actual_id = payload.destino_id
        comp.equipo_id = payload.equipo_destino_id
        comp.estado = nuevo_estado

        movimiento = MovimientoHistorial(
            componente_id=comp.id,
            equipo_origen_id=equipo_origen_id,
            equipo_destino_id=payload.equipo_destino_id,
            lab_origen_id=payload.origen_id,
            lab_destino_id=payload.destino_id,
            tecnico_id=payload.tecnico_id,
            tipo_movimiento=tipo_mov,
            motivo=payload.motivo,
        )
        db.add(movimiento)
        await db.flush()

        asiento_id = _format_asiento_id(movimiento.id, movimiento.fecha_movimiento)
        datos_nuevos = {
            "laboratorio_actual_id": comp.laboratorio_actual_id,
            "equipo_id": comp.equipo_id,
            "estado": nuevo_estado.value,
            "movimiento_id": movimiento.id,
            "asiento_id": asiento_id,
            "tipo_movimiento": tipo_mov.value,
        }
        if payload.idempotency_key:
            datos_nuevos["idempotency_key"] = payload.idempotency_key

        audit = await registrar_audit_log(
            db,
            origen=payload.origen_canal,
            accion="TRASLADO_COMPONENTE",
            tabla_afectada="componentes",
            registro_id=comp.id,
            usuario_id=payload.tecnico_id,
            actor_externo=payload.actor_externo,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            ip_address=ip_address,
            motivo=payload.motivo,
        )

        return RegistrarMovimientoResponse(
            movimiento_id=movimiento.id,
            asiento_id=asiento_id,
            componente_id=comp.id,
            tipo_movimiento=tipo_mov,
            estado_componente=nuevo_estado,
            lab_origen_id=payload.origen_id,
            lab_destino_id=payload.destino_id,
            equipo_origen_id=equipo_origen_id,
            equipo_destino_id=payload.equipo_destino_id,
            fecha_movimiento=movimiento.fecha_movimiento,
            audit_log_id=audit.id,
        )
    except DBAPIError as exc:
        if _is_serialization_error(exc):
            raise ConcurrencyConflictError() from exc
        raise


async def registrar_baja_componente(
    db: AsyncSession,
    payload: RegistrarBajaComponenteRequest,
    *,
    ip_address: str | None = None,
) -> RegistrarBajaComponenteResponse:
    """Registra una propuesta técnica preliminar de baja bloqueando la baja patrimonial definitiva automática."""
    ensure_agent_active()
    if payload.baja_patrimonial_definitiva:
        raise BusinessRuleViolationError(
            "Operación bloqueada por normativa (Directiva N.° 0006-2021-EF/54.01): "
            "no se permite ejecutar bajas patrimoniales definitivas automáticas; "
            "solo se registran propuestas técnicas preliminares para USGOM.",
            error_code="BAJA_DEFINITIVA_BLOQUEADA",
        )

    try:
        await _validar_tecnico_activo(db, payload.tecnico_id)

        comp = (
            await db.execute(
                select(Componente)
                .where(Componente.id == payload.id_pieza)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if comp is None:
            raise ResourceNotFoundError(
                f"Componente con ID {payload.id_pieza} no encontrado.",
                error_code="COMPONENTE_NOT_FOUND",
            )

        if comp.estado == EstadoComponente.DADO_DE_BAJA:
            raise BusinessRuleViolationError(
                "El componente ya se encuentra con estado DADO_DE_BAJA.",
                error_code="COMPONENTE_YA_DADO_DE_BAJA",
            )

        datos_anteriores = {
            "equipo_id": comp.equipo_id,
            "estado": comp.estado.value if comp.estado else None,
            "codigo_patrimonial": comp.codigo_patrimonial,
        }

        comp.equipo_id = None
        comp.estado = EstadoComponente.DEFECTUOSO

        baja = Baja(
            componente_id=comp.id,
            equipo_id=None,
            tecnico_id=payload.tecnico_id,
            motivo_falla=payload.motivo_falla,
        )
        db.add(baja)
        await db.flush()

        audit = await registrar_audit_log(
            db,
            origen=payload.origen_canal,
            accion="PROPUESTA_BAJA_COMPONENTE",
            tabla_afectada="bajas",
            registro_id=baja.id,
            usuario_id=payload.tecnico_id,
            actor_externo=payload.actor_externo,
            datos_anteriores=datos_anteriores,
            datos_nuevos={
                "baja_id": baja.id,
                "componente_id": comp.id,
                "equipo_id": None,
                "estado": EstadoComponente.DEFECTUOSO.value,
                "estado_patrimonial": "PENDIENTE_USGOM",
            },
            ip_address=ip_address,
            motivo=payload.motivo_falla,
        )

        return RegistrarBajaComponenteResponse(
            baja_id=baja.id,
            componente_id=comp.id,
            estado_componente=EstadoComponente.DEFECTUOSO,
            estado_patrimonial="PENDIENTE_USGOM",
            fecha_baja=baja.fecha_baja,
            audit_log_id=audit.id,
            mensaje=(
                "Propuesta técnica de baja registrada (estado DEFECTUOSO). "
                "Requiere trámite y resolución formal ante USGOM (Directiva N.° 0006-2021-EF/54.01)."
            ),
        )
    except DBAPIError as exc:
        if _is_serialization_error(exc):
            raise ConcurrencyConflictError() from exc
        raise


def _format_baja_asiento_id(baja_id: int, fecha: datetime | None = None) -> str:
    year = fecha.year if fecha is not None else datetime.now(timezone.utc).year
    return f"BAJA-TEC-{year}-{baja_id:04d}"


async def registrar_baja_tecnica(
    db: AsyncSession,
    payload: RegistrarBajaRequest,
    *,
    ip_address: str | None = None,
) -> RegistrarBajaResponse:
    """Registra una baja técnica interna (DEFECTUOSO/INOPERATIVO) con evidencia, sin baja patrimonial SBN."""
    ensure_agent_active()
    try:
        await _validar_tecnico_activo(db, payload.tecnico_id)

        if payload.idempotency_key:
            existing_audit = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.accion == "BAJA_TECNICA_INTERNA",
                        AuditLog.datos_nuevos["idempotency_key"].astext
                        == payload.idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing_audit is not None:
                raise ConcurrencyConflictError(
                    "Esta confirmación de baja técnica ya fue procesada anteriormente.",
                    error_code="DUPLICATE_CONFIRMATION",
                )

        if payload.componente_id is not None:
            comp = (
                await db.execute(
                    select(Componente)
                    .where(Componente.id == payload.componente_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if comp is None:
                raise ResourceNotFoundError(
                    f"Componente con ID {payload.componente_id} no encontrado.",
                    error_code="COMPONENTE_NOT_FOUND",
                )
            if comp.estado in (EstadoComponente.DEFECTUOSO, EstadoComponente.DADO_DE_BAJA):
                raise ConcurrencyConflictError(
                    "El activo ya se encuentra marcado como defectuoso o dado de baja.",
                    error_code="ACTIVO_YA_DEFECTUOSO_O_BAJA",
                )

            datos_anteriores = {
                "tipo_objetivo": "componente",
                "componente_id": comp.id,
                "equipo_id": comp.equipo_id,
                "laboratorio_actual_id": comp.laboratorio_actual_id,
                "estado": comp.estado.value if comp.estado else None,
            }
            if comp.equipo_id is not None:
                comp.equipo_id = None
                comp.laboratorio_actual_id = 1  # Almacén
            comp.estado = EstadoComponente.DEFECTUOSO

            activo_codigo = (
                comp.codigo_origen
                or comp.codigo_patrimonial
                or comp.numero_serie
                or f"CMP-{comp.id}"
            )
            nuevo_estado = EstadoComponente.DEFECTUOSO.value
            baja = Baja(
                componente_id=comp.id,
                equipo_id=None,
                tecnico_id=payload.tecnico_id,
                motivo_falla=payload.motivo_falla,
            )
            registro_ref_id = comp.id
        else:
            assert payload.equipo_id is not None
            eq = (
                await db.execute(
                    select(Equipo)
                    .where(Equipo.id == payload.equipo_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if eq is None:
                raise ResourceNotFoundError(
                    f"Equipo con ID {payload.equipo_id} no encontrado.",
                    error_code="EQUIPO_NOT_FOUND",
                )
            if eq.estado in (EstadoEquipo.INOPERATIVO, EstadoEquipo.DADO_DE_BAJA):
                raise ConcurrencyConflictError(
                    "El activo ya se encuentra marcado como defectuoso o dado de baja.",
                    error_code="ACTIVO_YA_DEFECTUOSO_O_BAJA",
                )

            datos_anteriores = {
                "tipo_objetivo": "equipo",
                "equipo_id": eq.id,
                "laboratorio_id": eq.laboratorio_id,
                "estado": eq.estado.value if eq.estado else None,
            }
            eq.estado = EstadoEquipo.INOPERATIVO

            activo_codigo = eq.codigo_patrimonial or eq.nombre_identificador or f"EQ-{eq.id}"
            nuevo_estado = EstadoEquipo.INOPERATIVO.value
            baja = Baja(
                componente_id=None,
                equipo_id=eq.id,
                tecnico_id=payload.tecnico_id,
                motivo_falla=payload.motivo_falla,
            )
            registro_ref_id = eq.id

        db.add(baja)
        await db.flush()

        fecha_baja = baja.fecha_baja or datetime.now(timezone.utc)
        asiento_id = _format_baja_asiento_id(baja.id, fecha_baja)

        datos_nuevos = {
            "baja_id": baja.id,
            "asiento_id": asiento_id,
            "activo_codigo": activo_codigo,
            "componente_id": baja.componente_id,
            "equipo_id": baja.equipo_id,
            "nuevo_estado": nuevo_estado,
            "estado_patrimonial": "PENDIENTE_USGOM",
            "evidencia_foto_ref": payload.evidencia_foto_ref,
        }
        if payload.idempotency_key:
            datos_nuevos["idempotency_key"] = payload.idempotency_key

        audit = await registrar_audit_log(
            db,
            origen=payload.origen_canal or "TELEGRAM_BOT",
            accion="BAJA_TECNICA_INTERNA",
            tabla_afectada="bajas",
            registro_id=baja.id or registro_ref_id,
            usuario_id=payload.tecnico_id,
            actor_externo=payload.actor_externo,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            ip_address=ip_address,
            motivo=payload.motivo_falla,
        )

        return RegistrarBajaResponse(
            baja_id=baja.id,
            asiento_id=asiento_id,
            activo_codigo=activo_codigo,
            nuevo_estado=nuevo_estado,
            fecha_baja=fecha_baja,
            audit_log_id=audit.id,
        )
    except DBAPIError as exc:
        if _is_serialization_error(exc):
            raise ConcurrencyConflictError() from exc
        raise


async def generar_borrador_solicitud_usgom(
    db: AsyncSession,
    *,
    baja_id: int,
) -> BorradorUSGOMResponse:
    """Genera el borrador formal de informe técnico preliminar para USGOM a partir de una baja registrada."""
    baja = await db.get(Baja, baja_id)
    if baja is None:
        raise ResourceNotFoundError(
            f"Registro de baja técnica con ID {baja_id} no encontrado.",
            error_code="BAJA_NOT_FOUND",
        )

    tecnico = await db.get(UsuarioTecnico, baja.tecnico_id)
    tecnico_nombre = (
        f"{tecnico.nombres} {tecnico.apellidos}".strip()
        if tecnico is not None
        else f"Técnico ID {baja.tecnico_id}"
    )

    activo_codigo = "N/A"
    activo_desc = "Activo de soporte"
    ubicacion = "Soporte Técnico FISI–UNMSM"
    estado_interno = "DEFECTUOSO"

    if baja.componente_id is not None:
        comp = await db.get(Componente, baja.componente_id)
        if comp is not None:
            activo_codigo = (
                comp.codigo_origen
                or comp.codigo_patrimonial
                or comp.numero_serie
                or f"CMP-{comp.id}"
            )
            activo_desc = f"{comp.tipo} — {comp.descripcion}"
            lab = await db.get(Laboratorio, comp.laboratorio_actual_id)
            if lab is not None:
                ubicacion = lab.nombre
            estado_interno = (comp.estado or EstadoComponente.DEFECTUOSO).value
    elif baja.equipo_id is not None:
        eq = await db.get(Equipo, baja.equipo_id)
        if eq is not None:
            activo_codigo = eq.codigo_patrimonial or eq.nombre_identificador or f"EQ-{eq.id}"
            activo_desc = f"{eq.nombre_identificador} ({eq.tipo or 'Equipo'})"
            lab = await db.get(Laboratorio, eq.laboratorio_id)
            if lab is not None:
                ubicacion = lab.nombre
            estado_interno = (eq.estado or EstadoEquipo.INOPERATIVO).value

    fecha_str = (
        baja.fecha_baja.strftime("%Y-%m-%d %H:%M UTC")
        if baja.fecha_baja is not None
        else datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    )
    asiento_id = _format_baja_asiento_id(baja.id, baja.fecha_baja)
    normativa = "Directiva N.° 0006-2021-EF/54.01 y modificatorias (RAEE / Baja Técnica)"

    borrador = (
        "📄 BORRADOR DE INFORME TÉCNICO PRELIMINAR — USGOM / CONTROL PATRIMONIAL\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• N.° Asiento Interno : {asiento_id}\n"
        f"• Fecha de Evaluación : {fecha_str}\n"
        f"• Unidad Orgánica     : Soporte Técnico — FISI UNMSM\n"
        f"• Técnico Evaluador   : {tecnico_nombre}\n"
        f"• Activo Evaluado     : {activo_desc}\n"
        f"• Código / Ref. SBN   : {activo_codigo}\n"
        f"• Ubicación Actual    : {ubicacion}\n"
        f"• Estado Interno BD   : {estado_interno}\n\n"
        f"📋 Diagnóstico y Sustento Técnico (Causal de Falla / RAEE):\n"
        f"{baja.motivo_falla}\n\n"
        f"⚖️ Marco Normativo:\n"
        f"Emitido como sustento técnico preliminar conforme a la {normativa}.\n\n"
        "⚠️ NOTA IMPORTANTE:\n"
        "Este documento es un borrador técnico interno y NO constituye una baja "
        "patrimonial definitiva en SIGA/SBN. Requiere evaluación y aprobación formal "
        "de USGOM / Control Patrimonial."
    )

    return BorradorUSGOMResponse(
        baja_id=baja.id,
        asiento_id=asiento_id,
        activo_codigo=activo_codigo,
        normativa=normativa,
        borrador_texto=borrador,
    )

