from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import get_db
from app.main import app
from app.models.enums import EstadoComponente, TipoMovimiento
from app.schemas.tools import (
    ConsultarComponenteResponse,
    RegistrarMovimientoResponse,
    StockComponenteItem,
)
from app.services import tools_service


class _EmptyResult:
    def scalar(self):
        return 0

    def all(self):
        return []

    def scalars(self):
        return SimpleNamespace(all=lambda: [])


def _make_fake_db():
    db = MagicMock()
    db.execute = AsyncMock(return_value=_EmptyResult())
    db.get = AsyncMock(return_value=None)
    return db


@pytest.fixture(autouse=True)
def override_db():
    fake_db = _make_fake_db()

    async def _gen() -> AsyncGenerator[MagicMock, None]:
        yield fake_db

    app.dependency_overrides[get_db] = _gen
    yield
    app.dependency_overrides.clear()


async def test_admin_requiere_login_y_autentica_correctamente():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
    ) as client:
        unauth = await client.get("/admin")
        assert unauth.status_code == 303
        assert unauth.headers["location"] == "/admin/login"

        bad = await client.post(
            "/admin/login",
            data={"username": "admin_fisi", "password": "wrong"},
        )
        assert bad.status_code == 401

        ok = await client.post(
            "/admin/login",
            data={"username": "admin_fisi", "password": "utilsag_demo_2026"},
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/admin"
        assert "utilsag_admin_session" in ok.cookies


async def test_admin_renderiza_las_4_vistas_protegidas():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
    ) as client:
        login = await client.post(
            "/admin/login",
            data={"username": "admin_fisi", "password": "utilsag_demo_2026"},
        )
        assert login.status_code == 303

        r1 = await client.get("/admin")
        assert r1.status_code == 200
        assert "Vista general" in r1.text
        assert "admin_figma.css" in r1.text

        r2 = await client.get("/admin/inventario")
        assert r2.status_code == 200
        assert "Inventario" in r2.text

        r3 = await client.get("/admin/trazabilidad")
        assert r3.status_code == 200
        assert "Historial de movimientos" in r3.text
        assert "Auditoría activa" in r3.text

        r4 = await client.get("/admin/reportes")
        assert r4.status_code == 200
        assert "Generador de actas USGOM" in r4.text


async def test_admin_fallback_web_registra_con_origen_fallback_web(monkeypatch):
    mock_comp = ConsultarComponenteResponse(
        componente=StockComponenteItem(
            id=3,
            codigo_origen="CMP-00003",
            tipo="Memoria RAM",
            descripcion="8GB DDR4",
            estado=EstadoComponente.INSTALADO,
            laboratorio_id=2,
            laboratorio_nombre="Laboratorio 1",
        ),
        equipo=None,
        historial_movimientos=[],
    )
    mock_mov = RegistrarMovimientoResponse(
        movimiento_id=7,
        asiento_id="MOV-2026-0007",
        componente_id=3,
        tipo_movimiento=TipoMovimiento.TRASLADO,
        estado_componente=EstadoComponente.EN_STOCK,
        lab_origen_id=2,
        lab_destino_id=1,
        audit_log_id=33,
    )
    spy_buscar = AsyncMock(return_value=mock_comp)
    spy_mov = AsyncMock(return_value=mock_mov)
    monkeypatch.setattr(tools_service, "buscar_componente", spy_buscar)
    monkeypatch.setattr(tools_service, "registrar_movimiento", spy_mov)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
    ) as client:
        await client.post(
            "/admin/login",
            data={"username": "admin_fisi", "password": "utilsag_demo_2026"},
        )
        resp = await client.post(
            "/admin/fallback",
            data={
                "codigo_pieza": "CMP-00003",
                "destino_id": "1",
                "tecnico_id": "4",
                "motivo": "Contingencia por caída temporal de Telegram",
            },
        )

    assert resp.status_code == 303
    assert "/admin/trazabilidad?ok=" in resp.headers["location"]
    assert "MOV-2026-0007" in resp.headers["location"]
    spy_mov.assert_awaited_once()
    sent_payload = spy_mov.call_args[0][1]
    assert sent_payload.origen_canal == "FALLBACK_WEB"
    assert sent_payload.id_pieza == 3
    assert sent_payload.origen_id == 2
    assert sent_payload.destino_id == 1

