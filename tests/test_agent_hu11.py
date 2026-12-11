from collections.abc import AsyncGenerator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from google.genai import errors as genai_errors
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.database import get_db
from app.core.exceptions import UtilSAGError
from app.main import app
from app.models.enums import EstadoComponente, TipoMovimiento
from app.schemas.agent import AgentQueryRequest, AgentQueryResponse
from app.schemas.tools import ConsultarStockResponse, RegistrarMovimientoResponse
from app.services import agent_service, tools_service
from app.services.llm_client import (
    GoogleGenAILLMClient,
    LLMCallResult,
    LLMToolCall,
    RATE_LIMIT_USER_MESSAGE,
)
from app.services.privacy_service import mask_pii


class _FakeLLMClient:
    def __init__(self, responses: list[LLMCallResult], model: str = "gemini:gemini-2.5-flash"):
        self._responses = list(responses)
        self._model = model
        self.calls: list[dict] = []

    @property
    def model_name(self) -> str:
        return self._model

    async def complete_with_tools(self, *, system_prompt, messages, tools=None):
        self.calls.append(
            {
                "system_prompt": system_prompt,
                "messages": list(messages),
                "has_tools": bool(tools),
            }
        )
        return self._responses.pop(0)

    async def complete_vision_structured(
        self, *, system_prompt, prompt, image_bytes, mime_type="image/jpeg", response_schema
    ):
        return LLMCallResult(content="{}", model=self._model)


async def _override_get_db() -> AsyncGenerator[None, None]:
    yield None


@pytest.fixture(autouse=True)
def override_db_dependency():
    app.dependency_overrides[get_db] = _override_get_db
    yield
    app.dependency_overrides.clear()


def test_mask_pii_oculta_datos_personales_y_preserva_sbn():
    texto = (
        "Revisar equipo SBN 740868655163. Contacto: juan.perez@unmsm.edu.pe, "
        "cel +51 987 654 321, DNI: 45678912."
    )
    res = mask_pii(texto)

    assert "740868655163" in res.masked_text
    assert "juan.perez@unmsm.edu.pe" not in res.masked_text
    assert "987 654 321" not in res.masked_text
    assert "45678912" not in res.masked_text
    assert "[EMAIL_REDACTED]" in res.masked_text
    assert "[PHONE_REDACTED]" in res.masked_text
    assert "[DNI_REDACTED]" in res.masked_text
    assert res.redactions == ["EMAIL:1", "PHONE:1", "DNI:1"]


async def test_agent_consultar_stock_con_reintento_parametros(monkeypatch):
    mock_stock = ConsultarStockResponse(total=2, resumen=[], items=[])
    monkeypatch.setattr(
        tools_service, "consultar_stock", AsyncMock(return_value=mock_stock)
    )

    llm = _FakeLLMClient(
        [
            LLMCallResult(
                content="",
                model="gemini:gemini-2.5-flash",
                tool_calls=[LLMToolCall(name="consultar_stock", arguments={"estado": "INVALIDO"})],
            ),
            LLMCallResult(
                content="",
                model="gemini:gemini-2.5-flash",
                tool_calls=[LLMToolCall(name="consultar_stock", arguments={"tipo_pieza": "RAM"})],
            ),
            LLMCallResult(
                content="Hay 2 memorias RAM disponibles según el inventario.",
                model="gemini:gemini-2.5-flash",
            ),
        ]
    )

    req = AgentQueryRequest(mensaje="¿Cuánta RAM hay? Mi correo es test@unmsm.edu.pe")
    resp = await agent_service.procesar_consulta_agente(
        None, req, llm_client=llm  # type: ignore[arg-type]
    )

    assert resp.reintentos_json == 1
    assert resp.redacciones_aplicadas == ["EMAIL:1"]
    assert "test@unmsm.edu.pe" not in llm.calls[0]["messages"][0]["content"]
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].tool_name == "consultar_stock"
    assert resp.tool_calls[0].executed is True
    assert "2 memorias RAM" in resp.respuesta


async def test_agent_falla_tras_agotar_reintentos_tool_args():
    bad = LLMCallResult(
        content="",
        model="gemini:gemini-2.5-flash",
        tool_calls=[LLMToolCall(name="herramienta_desconocida", arguments={})],
    )
    llm = _FakeLLMClient([bad, bad, bad])
    req = AgentQueryRequest(mensaje="Consulta cualquiera")

    with pytest.raises(UtilSAGError) as exc_info:
        await agent_service.procesar_consulta_agente(
            None, req, llm_client=llm  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.error_code == "LLM_INVALID_TOOL_ARGS"


async def test_agent_guardrail_hitl_no_ejecuta_mutacion_sin_confirmacion(monkeypatch):
    spy_mov = AsyncMock()
    monkeypatch.setattr(tools_service, "registrar_movimiento", spy_mov)

    llm = _FakeLLMClient(
        [
            LLMCallResult(
                content="",
                model="gemini:gemini-2.5-flash",
                tool_calls=[
                    LLMToolCall(
                        name="registrar_movimiento",
                        arguments={
                            "id_pieza": 699,
                            "origen_id": 2,
                            "destino_id": 1,
                            "motivo": "Mantenimiento",
                        },
                    )
                ],
            )
        ]
    )
    req = AgentQueryRequest(
        mensaje="Mueve la pieza 699 del lab 2 al 1",
        tecnico_id=1,
        ejecutar_mutaciones=False,
    )
    resp = await agent_service.procesar_consulta_agente(
        None, req, llm_client=llm  # type: ignore[arg-type]
    )

    spy_mov.assert_not_awaited()
    assert resp.tool_calls[0].executed is False
    assert resp.tool_calls[0].requiere_confirmacion is True


async def test_agent_ejecuta_mutacion_cuando_confirmada(monkeypatch):
    mock_mov = RegistrarMovimientoResponse(
        movimiento_id=15,
        asiento_id="MOV-2026-0015",
        componente_id=699,
        tipo_movimiento=TipoMovimiento.TRASLADO,
        estado_componente=EstadoComponente.EN_STOCK,
        lab_origen_id=2,
        lab_destino_id=1,
        audit_log_id=88,
    )
    monkeypatch.setattr(
        tools_service, "registrar_movimiento", AsyncMock(return_value=mock_mov)
    )

    llm = _FakeLLMClient(
        [
            LLMCallResult(
                content="",
                model="gemini:gemini-2.5-flash",
                tool_calls=[
                    LLMToolCall(
                        name="registrar_movimiento",
                        arguments={
                            "id_pieza": 699,
                            "origen_id": 2,
                            "destino_id": 1,
                            "motivo": "Mantenimiento",
                        },
                    )
                ],
            ),
            LLMCallResult(
                content="Traslado #15 registrado correctamente.",
                model="gemini:gemini-2.5-flash",
            ),
        ]
    )
    req = AgentQueryRequest(
        mensaje="Confirmo mover pieza 699 del lab 2 al 1",
        tecnico_id=1,
        ejecutar_mutaciones=True,
    )
    resp = await agent_service.procesar_consulta_agente(
        None, req, llm_client=llm  # type: ignore[arg-type]
    )

    assert resp.tool_calls[0].executed is True
    assert resp.tool_calls[0].result["movimiento_id"] == 15


async def test_agent_borrador_usgom_solo_lectura():
    llm = _FakeLLMClient(
        [
            LLMCallResult(
                content="",
                model="gemini:gemini-2.5-flash",
                tool_calls=[
                    LLMToolCall(
                        name="generar_borrador_solicitud_usgom",
                        arguments={
                            "id_pieza": 12,
                            "codigo_patrimonial": "740868655163",
                            "motivo_falla": "Cortocircuito en fuente de poder",
                        },
                    )
                ],
            ),
            LLMCallResult(
                content="Borrador preliminar USGOM preparado sin modificar la BD.",
                model="gemini:gemini-2.5-flash",
            ),
        ]
    )
    req = AgentQueryRequest(mensaje="Genera borrador USGOM para pieza 12")
    resp = await agent_service.procesar_consulta_agente(
        None, req, llm_client=llm  # type: ignore[arg-type]
    )

    assert resp.tool_calls[0].tool_name == "generar_borrador_solicitud_usgom"
    assert resp.tool_calls[0].executed is True
    assert resp.tool_calls[0].result["estado_patrimonial"] == "BORRADOR_PRELIMINAR_USGOM"


async def test_llm_client_not_configured_503():
    client = GoogleGenAILLMClient(Settings(GEMINI_API_KEY="", LLM_API_KEY=""))
    with pytest.raises(UtilSAGError) as exc_info:
        await client.complete_with_tools(
            system_prompt="sys", messages=[{"role": "user", "content": "hola"}]
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_code == "LLM_NOT_CONFIGURED"


async def test_llm_client_maneja_api_error_429_resource_exhausted():
    fake_sdk = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=AsyncMock(
                    side_effect=genai_errors.APIError(
                        429,
                        {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
                    )
                )
            )
        )
    )
    client = GoogleGenAILLMClient(
        Settings(GEMINI_API_KEY="test-key", GEMINI_MODEL_NAME="gemini-2.5-flash"),
        client=fake_sdk,  # type: ignore[arg-type]
    )
    with pytest.raises(UtilSAGError) as exc_info:
        await client.complete_with_tools(
            system_prompt="sys", messages=[{"role": "user", "content": "Stock RAM"}]
        )
    assert exc_info.value.status_code == 429
    assert exc_info.value.error_code == "LLM_RATE_LIMIT"
    assert exc_info.value.message == RATE_LIMIT_USER_MESSAGE


def test_agent_query_request_strips_whitespace():
    req = AgentQueryRequest(mensaje="   Stock de RAM   ")
    assert req.mensaje == "Stock de RAM"
    with pytest.raises(Exception):
        AgentQueryRequest(mensaje="   a   ")


async def test_api_agent_query_endpoint(monkeypatch):
    mock_resp = AgentQueryResponse(
        respuesta="Stock verificado.",
        mensaje_sanitizado="Stock de RAM",
        redacciones_aplicadas=[],
        tool_calls=[],
        reintentos_json=0,
        modelo="gemini:gemini-2.5-flash",
    )
    monkeypatch.setattr(
        agent_service,
        "procesar_consulta_agente",
        AsyncMock(return_value=mock_resp),
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/agent/query",
            json={"mensaje": "Stock de RAM"},
        )

    assert response.status_code == 200
    assert response.json()["respuesta"] == "Stock verificado."
