import hashlib
import hmac
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import UtilSAGError
from app.models.enums import EstadoComponente, EstadoEquipo
from app.models.inventory import (
    AuditLog,
    Baja,
    Componente,
    Equipo,
    Laboratorio,
    MovimientoHistorial,
    UsuarioTecnico,
)
from app.schemas.tools import RegistrarMovimientoRequest
from app.services import killswitch_service, tools_service

router = APIRouter(prefix="/admin", tags=["admin-web"])

_TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

_SESSION_COOKIE = "utilsag_admin_session"


def _make_session_token(username: str) -> str:
    secret = get_settings().ADMIN_SESSION_SECRET.encode("utf-8")
    sig = hmac.new(secret, username.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{username}:{sig}"


def _get_authenticated_admin(request: Request) -> str | None:
    cookie_val = request.cookies.get(_SESSION_COOKIE)
    if not cookie_val or ":" not in cookie_val:
        return None
    username, _sig = cookie_val.split(":", 1)
    expected = _make_session_token(username)
    if hmac.compare_digest(cookie_val, expected):
        return username
    return None


def _redirect_login() -> RedirectResponse:
    return RedirectResponse(url="/admin/login", status_code=303)


def _initials(nombres: str, apellidos: str) -> str:
    n = (nombres or "").strip()[:1]
    a = (apellidos or "").strip()[:1]
    return (n + a).upper() or "TS"


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    return dt.strftime("%Y-%m-%d %H:%M")


async def _base_context(
    request: Request,
    db: AsyncSession,
    *,
    admin_user: str,
    active_nav: str,
    page_title: str,
    page_subtitle: str,
) -> dict[str, Any]:
    mov_count = int((await db.execute(select(func.count(MovimientoHistorial.id)))).scalar() or 0)
    labs = (await db.execute(select(Laboratorio).order_by(Laboratorio.id))).scalars().all()
    tecnicos = (
        await db.execute(
            select(UsuarioTecnico)
            .where(UsuarioTecnico.activo.is_(True))
            .order_by(UsuarioTecnico.id)
        )
    ).scalars().all()
    ks = killswitch_service.get_killswitch_status()

    return {
        "request": request,
        "admin_user": admin_user,
        "active_nav": active_nav,
        "page_title": page_title,
        "page_subtitle": page_subtitle,
        "nav_movimientos_count": mov_count,
        "killswitch_active": ks.active,
        "all_labs": labs,
        "all_tecnicos": tecnicos,
        "flash_ok": request.query_params.get("ok"),
        "flash_err": request.query_params.get("err"),
        "search_q": request.query_params.get("q", ""),
    }


@router.get("/login", response_class=HTMLResponse)
async def admin_login_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="admin/login.html",
        context={"error": request.query_params.get("error")},
    )


@router.post("/login", response_model=None)
async def admin_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> HTMLResponse | RedirectResponse:
    settings = get_settings()
    ok_user = hmac.compare_digest(username.strip(), settings.ADMIN_USERNAME)
    ok_pass = hmac.compare_digest(password, settings.ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        return templates.TemplateResponse(
            request=request,
            name="admin/login.html",
            context={"error": "Credenciales inválidas. Verifica usuario y contraseña."},
            status_code=401,
        )

    resp = RedirectResponse(url="/admin", status_code=303)
    resp.set_cookie(
        key=_SESSION_COOKIE,
        value=_make_session_token(settings.ADMIN_USERNAME),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 8,
    )
    return resp


@router.get("/logout")
async def admin_logout() -> RedirectResponse:
    resp = RedirectResponse(url="/admin/login", status_code=303)
    resp.delete_cookie(_SESSION_COOKIE)
    return resp


@router.post("/killswitch/toggle")
async def admin_toggle_killswitch(
    request: Request,
    next_url: str = Form(default="/admin"),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    current = killswitch_service.get_killswitch_status()
    new_active = not current.active
    client_ip = request.client.host if request.client else None
    await killswitch_service.set_killswitch_state(
        db,
        active=new_active,
        motivo=(
            "Pausa operativa activada desde Panel Admin"
            if new_active
            else "Reanudación operativa desde Panel Admin"
        ),
        actor_externo=f"web:{admin_user}",
        origen="ADMIN_WEB",
        ip_address=client_ip,
    )
    target = next_url if next_url.startswith("/admin") else "/admin"
    msg = "Kill Switch activado (agente en pausa)." if new_active else "Agente operativo reanudado."
    return RedirectResponse(url=f"{target}?ok={quote_plus(msg)}", status_code=303)


@router.get("", response_class=HTMLResponse, response_model=None)
@router.get("/", response_class=HTMLResponse, response_model=None)
async def admin_overview(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    ctx = await _base_context(
        request,
        db,
        admin_user=admin_user,
        active_nav="overview",
        page_title="Vista general",
        page_subtitle="Monitoreo en tiempo real del inventario técnico FISI–UNMSM",
    )

    total_equipos = int((await db.execute(select(func.count(Equipo.id)))).scalar() or 0)
    total_componentes = int((await db.execute(select(func.count(Componente.id)))).scalar() or 0)
    total_activos = total_equipos + total_componentes

    eq_operativos = int(
        (
            await db.execute(
                select(func.count(Equipo.id)).where(Equipo.estado == EstadoEquipo.OPERATIVO)
            )
        ).scalar()
        or 0
    )
    comp_operativos = int(
        (
            await db.execute(
                select(func.count(Componente.id)).where(
                    Componente.estado.in_([EstadoComponente.INSTALADO, EstadoComponente.EN_STOCK])
                )
            )
        ).scalar()
        or 0
    )
    operativos = eq_operativos + comp_operativos

    en_revision = int(
        (
            await db.execute(
                select(func.count(Equipo.id)).where(
                    Equipo.estado == EstadoEquipo.EN_MANTENIMIENTO
                )
            )
        ).scalar()
        or 0
    )
    bajas_total = int((await db.execute(select(func.count(Baja.id)))).scalar() or 0)
    defectuosos = int(
        (
            await db.execute(
                select(func.count(Componente.id)).where(
                    Componente.estado == EstadoComponente.DEFECTUOSO
                )
            )
        ).scalar()
        or 0
    )
    inoperativos_baja = int(
        (
            await db.execute(
                select(func.count(Equipo.id)).where(
                    Equipo.estado.in_([EstadoEquipo.INOPERATIVO, EstadoEquipo.DADO_DE_BAJA])
                )
            )
        ).scalar()
        or 0
    ) + int(
        (
            await db.execute(
                select(func.count(Componente.id)).where(
                    Componente.estado.in_([EstadoComponente.DEFECTUOSO, EstadoComponente.DADO_DE_BAJA])
                )
            )
        ).scalar()
        or 0
    )

    denom = max(total_activos, 1)
    pct_operativos = round((operativos / denom) * 100, 1)
    pct_revision = round((en_revision / denom) * 100, 1)
    pct_baja = round((inoperativos_baja / denom) * 100, 1)

    # Stock crítico en Almacén (id=1)
    alm_rows = (
        await db.execute(
            select(Componente.tipo, func.count(Componente.id).label("cnt"))
            .where(
                Componente.laboratorio_actual_id == 1,
                Componente.estado == EstadoComponente.EN_STOCK,
            )
            .group_by(Componente.tipo)
            .order_by(func.count(Componente.id).asc(), Componente.tipo.asc())
            .limit(6)
        )
    ).all()
    max_alm = max((int(r[1]) for r in alm_rows), default=1)
    critical_stock = [
        {
            "tipo": r[0],
            "disponible": int(r[1]),
            "pct": max(8, min(100, int((int(r[1]) / max(max_alm, 1)) * 100))),
        }
        for r in alm_rows
    ]

    # Movimientos recientes
    lab_map = {lab.id: lab.nombre for lab in ctx["all_labs"]}
    mov_rows = (
        await db.execute(
            select(MovimientoHistorial, Componente, UsuarioTecnico)
            .join(Componente, MovimientoHistorial.componente_id == Componente.id)
            .join(UsuarioTecnico, MovimientoHistorial.tecnico_id == UsuarioTecnico.id)
            .order_by(MovimientoHistorial.id.desc())
            .limit(8)
        )
    ).all()

    recent_movs = []
    for mov, comp, tec in mov_rows:
        year = mov.fecha_movimiento.year if mov.fecha_movimiento else datetime.now(timezone.utc).year
        recent_movs.append(
            {
                "asiento_id": f"MOV-{year}-{mov.id:04d}",
                "activo_codigo": comp.codigo_origen or comp.codigo_patrimonial or f"CMP-{comp.id}",
                "activo_desc": f"{comp.tipo} — {comp.descripcion}",
                "lab_origen": lab_map.get(mov.lab_origen_id, f"Lab {mov.lab_origen_id}"),
                "lab_destino": lab_map.get(mov.lab_destino_id, f"Lab {mov.lab_destino_id}"),
                "tecnico_iniciales": _initials(tec.nombres, tec.apellidos),
                "tecnico_nombre": f"{tec.nombres} {tec.apellidos}",
                "fecha_str": _fmt_dt(mov.fecha_movimiento),
                "tipo_movimiento": mov.tipo_movimiento.value,
            }
        )

    ctx.update(
        {
            "kpis": {
                "total_activos": total_activos,
                "total_equipos": total_equipos,
                "total_componentes": total_componentes,
                "operativos": operativos,
                "pct_operativos": pct_operativos,
                "en_revision": en_revision,
                "pct_revision": pct_revision,
                "bajas_total": bajas_total,
                "defectuosos": defectuosos,
                "pct_baja": pct_baja,
            },
            "chart": {
                "y1": int(155 - (pct_operativos * 1.25)),
                "y2": int(155 - (pct_revision * 1.25)),
                "y3": int(155 - (pct_baja * 1.25)),
            },
            "critical_stock": critical_stock,
            "recent_movs": recent_movs,
        }
    )
    return templates.TemplateResponse(request=request, name="admin/overview.html", context=ctx)


@router.get("/inventario", response_class=HTMLResponse, response_model=None)
async def admin_inventario(
    request: Request,
    q: str = Query(default=""),
    lab_id: str = Query(default=""),
    estado: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    ctx = await _base_context(
        request,
        db,
        admin_user=admin_user,
        active_nav="inventario",
        page_title="Inventario",
        page_subtitle="Catálogo unificado de equipos y componentes por laboratorio",
    )

    total_equipos = int((await db.execute(select(func.count(Equipo.id)))).scalar() or 0)
    total_componentes = int((await db.execute(select(func.count(Componente.id)))).scalar() or 0)
    en_stock = int(
        (
            await db.execute(
                select(func.count(Componente.id)).where(
                    Componente.estado == EstadoComponente.EN_STOCK,
                    Componente.equipo_id.is_(None),
                )
            )
        ).scalar()
        or 0
    )
    alm_crit = (
        await db.execute(
            select(Componente.tipo, func.count(Componente.id))
            .where(
                Componente.laboratorio_actual_id == 1,
                Componente.estado == EstadoComponente.EN_STOCK,
            )
            .group_by(Componente.tipo)
            .having(func.count(Componente.id) <= 3)
        )
    ).all()

    parsed_lab_id = int(lab_id) if lab_id.isdigit() else None
    stmt = (
        select(Componente, Laboratorio.nombre, Equipo.nombre_identificador)
        .join(Laboratorio, Componente.laboratorio_actual_id == Laboratorio.id)
        .outerjoin(Equipo, Componente.equipo_id == Equipo.id)
        .order_by(Componente.id.asc())
        .limit(80)
    )
    if q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Componente.codigo_origen.ilike(term),
                Componente.codigo_patrimonial.ilike(term),
                Componente.numero_serie.ilike(term),
                Componente.tipo.ilike(term),
                Componente.descripcion.ilike(term),
                Equipo.nombre_identificador.ilike(term),
            )
        )
    if parsed_lab_id is not None:
        stmt = stmt.where(Componente.laboratorio_actual_id == parsed_lab_id)
    if estado.strip() in {e.value for e in EstadoComponente}:
        stmt = stmt.where(Componente.estado == EstadoComponente(estado.strip()))

    rows = (await db.execute(stmt)).all()
    items = [
        {
            "codigo": comp.codigo_origen or f"CMP-{comp.id}",
            "sbn": comp.codigo_patrimonial,
            "tipo": comp.tipo,
            "descripcion": comp.descripcion,
            "laboratorio": lab_nom,
            "equipo": eq_nom,
            "estado": (comp.estado or EstadoComponente.EN_STOCK).value,
        }
        for comp, lab_nom, eq_nom in rows
    ]

    ctx.update(
        {
            "inv_kpis": {
                "equipos": total_equipos,
                "componentes": total_componentes,
                "stock_critico": len(alm_crit),
                "en_stock": en_stock,
            },
            "filters": {"q": q.strip(), "lab_id": parsed_lab_id, "estado": estado.strip()},
            "items": items,
        }
    )
    return templates.TemplateResponse(request=request, name="admin/inventario.html", context=ctx)


@router.get("/trazabilidad", response_class=HTMLResponse, response_model=None)
async def admin_trazabilidad(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    ctx = await _base_context(
        request,
        db,
        admin_user=admin_user,
        active_nav="trazabilidad",
        page_title="Trazabilidad",
        page_subtitle="Control y seguimiento histórico de traslados de activos",
    )

    lab_map = {lab.id: lab.nombre for lab in ctx["all_labs"]}
    mov_rows = (
        await db.execute(
            select(MovimientoHistorial, Componente)
            .join(Componente, MovimientoHistorial.componente_id == Componente.id)
            .order_by(MovimientoHistorial.id.desc())
            .limit(40)
        )
    ).all()

    audit_rows = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.accion == "TRASLADO_COMPONENTE")
            .order_by(AuditLog.id.desc())
            .limit(100)
        )
    ).scalars().all()
    origen_by_mov_id: dict[int, str] = {}
    for a in audit_rows:
        dn = a.datos_nuevos or {}
        if "movimiento_id" in dn:
            origen_by_mov_id[int(dn["movimiento_id"])] = a.origen

    history = []
    for mov, comp in mov_rows:
        year = mov.fecha_movimiento.year if mov.fecha_movimiento else datetime.now(timezone.utc).year
        history.append(
            {
                "asiento_id": f"MOV-{year}-{mov.id:04d}",
                "activo_codigo": comp.codigo_origen or comp.codigo_patrimonial or f"CMP-{comp.id}",
                "motivo": mov.motivo,
                "lab_origen": lab_map.get(mov.lab_origen_id, f"Lab {mov.lab_origen_id}"),
                "lab_destino": lab_map.get(mov.lab_destino_id, f"Lab {mov.lab_destino_id}"),
                "origen_canal": origen_by_mov_id.get(mov.id, "TELEGRAM_BOT"),
                "fecha_str": _fmt_dt(mov.fecha_movimiento),
            }
        )

    bajas_cnt = int((await db.execute(select(func.count(Baja.id)))).scalar() or 0)
    audits_cnt = int((await db.execute(select(func.count(AuditLog.id)))).scalar() or 0)

    ctx.update(
        {
            "history": history,
            "forense": {
                "movimientos": ctx["nav_movimientos_count"],
                "bajas": bajas_cnt,
                "tecnicos": len(ctx["all_tecnicos"]),
                "audit_logs": audits_cnt,
            },
        }
    )
    return templates.TemplateResponse(request=request, name="admin/trazabilidad.html", context=ctx)


@router.post("/fallback")
async def admin_fallback_traslado(
    request: Request,
    codigo_pieza: str = Form(...),
    destino_id: int = Form(...),
    tecnico_id: int = Form(...),
    motivo: str = Form(...),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    client_ip = request.client.host if request.client else None
    try:
        found = await tools_service.buscar_componente(db, codigo=codigo_pieza.strip())
        comp = found.componente
        payload = RegistrarMovimientoRequest(
            id_pieza=comp.id,
            origen_id=comp.laboratorio_id,
            destino_id=destino_id,
            motivo=motivo.strip(),
            tecnico_id=tecnico_id,
            origen_canal="FALLBACK_WEB",
            actor_externo=f"web:{admin_user}",
        )
        res = await tools_service.registrar_movimiento(db, payload, ip_address=client_ip)
        msg = f"Traslado manual registrado correctamente ({res.asiento_id})."
        return RedirectResponse(
            url=f"/admin/trazabilidad?ok={quote_plus(msg)}", status_code=303
        )
    except UtilSAGError as exc:
        return RedirectResponse(
            url=f"/admin/trazabilidad?err={quote_plus(exc.message)}", status_code=303
        )


@router.get("/reportes", response_class=HTMLResponse, response_model=None)
async def admin_reportes(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> HTMLResponse | RedirectResponse:
    admin_user = _get_authenticated_admin(request)
    if not admin_user:
        return _redirect_login()

    ctx = await _base_context(
        request,
        db,
        admin_user=admin_user,
        active_nav="reportes",
        page_title="Reportes USGOM",
        page_subtitle="Borradores preliminares de baja técnica conforme a la Directiva N.° 0006-2021-EF/54.01",
    )

    baja_rows = (
        await db.execute(select(Baja).order_by(Baja.id.desc()).limit(20))
    ).scalars().all()

    audit_bajas = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.accion == "BAJA_TECNICA_INTERNA")
            .order_by(AuditLog.id.desc())
            .limit(50)
        )
    ).scalars().all()
    evidencia_by_baja: dict[int, str] = {}
    for a in audit_bajas:
        dn = a.datos_nuevos or {}
        if dn.get("baja_id") and dn.get("evidencia_foto_ref"):
            ref = str(dn["evidencia_foto_ref"]).lstrip("/")
            evidencia_by_baja[int(dn["baja_id"])] = f"/{ref}"

    bajas_view = []
    for b in baja_rows:
        year = b.fecha_baja.year if b.fecha_baja else datetime.now(timezone.utc).year
        activo_codigo = f"BAJA-{b.id}"
        estado_label = "En revisión"
        if b.componente_id is not None:
            comp = await db.get(Componente, b.componente_id)
            if comp is not None:
                activo_codigo = comp.codigo_origen or comp.codigo_patrimonial or f"CMP-{comp.id}"
                if comp.estado == EstadoComponente.DADO_DE_BAJA:
                    estado_label = "Finalizado"
        elif b.equipo_id is not None:
            eq = await db.get(Equipo, b.equipo_id)
            if eq is not None:
                activo_codigo = eq.codigo_patrimonial or eq.nombre_identificador or f"EQ-{eq.id}"
                if eq.estado == EstadoEquipo.DADO_DE_BAJA:
                    estado_label = "Finalizado"

        bajas_view.append(
            {
                "baja_id": b.id,
                "asiento_id": f"BAJA-TEC-{year}-{b.id:04d}",
                "activo_codigo": activo_codigo,
                "motivo_falla": b.motivo_falla,
                "estado_label": estado_label,
                "evidencia_url": evidencia_by_baja.get(b.id),
            }
        )

    defectuosos_count = int(
        (
            await db.execute(
                select(func.count(Componente.id)).where(
                    Componente.estado == EstadoComponente.DEFECTUOSO
                )
            )
        ).scalar()
        or 0
    )

    ctx.update(
        {
            "bajas": bajas_view,
            "defectuosos_count": defectuosos_count,
        }
    )
    return templates.TemplateResponse(request=request, name="admin/reportes.html", context=ctx)

