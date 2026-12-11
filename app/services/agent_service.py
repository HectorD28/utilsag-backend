import json
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import UtilSAGError
from app.models.enums import EstadoComponente
from app.schemas.agent import (
    AgentQueryRequest,
    AgentQueryResponse,
    ToolCallExecution,
)
from app.schemas.tools import (
    RegistrarBajaComponenteRequest,
    RegistrarMovimientoRequest,
)
from app.services import tools_service
from app.services.killswitch_service import ensure_agent_active
from app.services.llm_client import (
    GoogleGenAILLMClient,
    LLMClient,
    LLMToolCall,
    NATIVE_TOOLS,
    SYSTEM_PROMPT,
)
from app.services.privacy_service import mask_pii

ToolName = Literal[
    "consultar_stock",
    "consultar_historial_equipo",
    "registrar_movimiento",
    "registrar_baja_componente",
    "generar_borrador_solicitud_usgom",
]

_MUTATION_TOOLS = {"registrar_movimiento", "registrar_baja_componente"}


class _ConsultarStockArgs(BaseModel):
    tipo_pieza: str | None = None
    ubicacion: str | None = None
    estado: EstadoComponente | None = EstadoComponente.EN_STOCK


class _ConsultarHistorialArgs(BaseModel):
    codigo_patrimonial: str = Field(..., min_length=1)


class _GenerarBorradorUSGOMArgs(BaseModel):
    id_pieza: int | None = Field(default=None, gt=0)
    codigo_patrimonial: str | None = None
    motivo_falla: str = Field(..., min_length=3, max_length=1000)
    diagnostico_tecnico: str | None = None


def _strip_markdown_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _validate_native_tool_call(
    tool_call: LLMToolCall,
    request: AgentQueryRequest,
) -> tuple[ToolName, BaseModel]:
    validator_map: dict[str, type[BaseModel]] = {
        "consultar_stock": _ConsultarStockArgs,
        "consultar_historial_equipo": _ConsultarHistorialArgs,
        "registrar_movimiento": RegistrarMovimientoRequest,
        "registrar_baja_componente": RegistrarBajaComponenteRequest,
        "generar_borrador_solicitud_usgom": _GenerarBorradorUSGOMArgs,
    }
    if tool_call.name not in validator_map:
        raise ValueError(f"Herramienta no autorizada: {tool_call.name}")

    args = dict(tool_call.arguments)
    if tool_call.name in _MUTATION_TOOLS:
        if ("tecnico_id" not in args or args.get("tecnico_id") is None) and request.tecnico_id is not None:
            args["tecnico_id"] = request.tecnico_id
        args.setdefault("origen_canal", request.origen_canal)
        if request.actor_externo and "actor_externo" not in args:
            args["actor_externo"] = request.actor_externo

    validated_args = validator_map[tool_call.name].model_validate(args)
    return tool_call.name, validated_args  # type: ignore[return-value]


async def _execute_tool(
    db: AsyncSession,
    *,
    tool_name: ToolName,
    validated_args: BaseModel,
    ejecutar_mutaciones: bool,
    ip_address: str | None,
) -> ToolCallExecution:
    args_dict = validated_args.model_dump(mode="json")

    if tool_name in _MUTATION_TOOLS and not ejecutar_mutaciones:
        return ToolCallExecution(
            tool_name=tool_name,
            arguments=args_dict,
            executed=False,
            requiere_confirmacion=True,
            result={
                "mensaje": (
                    "Operación validada. Requiere confirmación explícita Human-in-the-Loop "
                    "antes de modificar la base de datos."
                )
            },
        )

    if tool_name == "consultar_stock":
        assert isinstance(validated_args, _ConsultarStockArgs)
        res = await tools_service.consultar_stock(
            db,
            tipo_pieza=validated_args.tipo_pieza,
            ubicacion=validated_args.ubicacion,
            estado=validated_args.estado,
        )
        result_payload = res.model_dump(mode="json")
    elif tool_name == "consultar_historial_equipo":
        assert isinstance(validated_args, _ConsultarHistorialArgs)
        res = await tools_service.consultar_historial_equipo(
            db, codigo_patrimonial=validated_args.codigo_patrimonial
        )
        result_payload = res.model_dump(mode="json")
    elif tool_name == "registrar_movimiento":
        assert isinstance(validated_args, RegistrarMovimientoRequest)
        res = await tools_service.registrar_movimiento(
            db, validated_args, ip_address=ip_address
        )
        result_payload = res.model_dump(mode="json")
    elif tool_name == "registrar_baja_componente":
        assert isinstance(validated_args, RegistrarBajaComponenteRequest)
        res = await tools_service.registrar_baja_componente(
            db, validated_args, ip_address=ip_address
        )
        result_payload = res.model_dump(mode="json")
    else:
        assert isinstance(validated_args, _GenerarBorradorUSGOMArgs)
        result_payload = {
            "estado_patrimonial": "BORRADOR_PRELIMINAR_USGOM",
            "normativa": "Directiva N.° 0006-2021-EF/54.01",
            "id_pieza": validated_args.id_pieza,
            "codigo_patrimonial": validated_args.codigo_patrimonial,
            "motivo_falla": validated_args.motivo_falla,
            "diagnostico_tecnico": validated_args.diagnostico_tecnico
            or validated_args.motivo_falla,
            "nota": (
                "Borrador informativo generado sin modificar la base de datos ni "
                "ejecutar baja patrimonial definitiva."
            ),
        }

    return ToolCallExecution(
        tool_name=tool_name,
        arguments=args_dict,
        executed=True,
        requiere_confirmacion=False,
        result=result_payload,
    )


async def procesar_consulta_agente(
    db: AsyncSession,
    payload: AgentQueryRequest,
    *,
    llm_client: LLMClient | None = None,
    ip_address: str | None = None,
) -> AgentQueryResponse:
    """Orquesta consultas en lenguaje natural con Data Masking y Function Calling nativo (google-genai)."""
    ensure_agent_active()
    settings = get_settings()
    client = llm_client or GoogleGenAILLMClient(settings)

    mask_result = mask_pii(payload.mensaje)
    messages: list[dict[str, str]] = [
        {"role": "user", "content": mask_result.masked_text}
    ]

    max_retries = max(0, settings.LLM_MAX_RETRIES)
    selected_tool: ToolName | None = None
    validated_args: BaseModel | None = None
    direct_reply: str | None = None
    reintentos_json = 0

    for attempt in range(max_retries + 1):
        llm_res = await client.complete_with_tools(
            system_prompt=SYSTEM_PROMPT,
            messages=messages,
            tools=NATIVE_TOOLS,
        )
        if not llm_res.tool_calls:
            direct_reply = llm_res.content
            break

        try:
            selected_tool, validated_args = _validate_native_tool_call(
                llm_res.tool_calls[0], payload
            )
            break
        except (ValidationError, ValueError) as exc:
            if attempt >= max_retries:
                raise UtilSAGError(
                    f"El modelo no produjo parámetros válidos de herramienta tras {max_retries + 1} intentos.",
                    status_code=502,
                    error_code="LLM_INVALID_TOOL_ARGS",
                ) from exc
            reintentos_json += 1
            messages.append(
                {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "tool_name": llm_res.tool_calls[0].name,
                            "arguments": llm_res.tool_calls[0].arguments,
                        },
                        ensure_ascii=False,
                    ),
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Los parámetros de la herramienta son inválidos ({exc}). "
                        "Corrige los argumentos y vuelve a invocar la herramienta autorizada."
                    ),
                }
            )

    if selected_tool is None or validated_args is None:
        return AgentQueryResponse(
            respuesta=direct_reply
            or "No se identificó una operación de inventario aplicable.",
            mensaje_sanitizado=mask_result.masked_text,
            redacciones_aplicadas=mask_result.redactions,
            tool_calls=[],
            reintentos_json=reintentos_json,
            modelo=client.model_name,
        )

    execution = await _execute_tool(
        db,
        tool_name=selected_tool,
        validated_args=validated_args,
        ejecutar_mutaciones=payload.ejecutar_mutaciones,
        ip_address=ip_address,
    )

    if execution.requiere_confirmacion:
        respuesta = (
            f"Propuesta preparada para `{execution.tool_name}` con parámetros validados. "
            "Confirma explícitamente la operación para aplicarla."
        )
    else:
        synthesis_messages = [
            {
                "role": "user",
                "content": (
                    f"Solicitud del técnico: {mask_result.masked_text}\n"
                    f"Resultado real de la herramienta `{execution.tool_name}` (JSON):\n"
                    f"{json.dumps(execution.result, ensure_ascii=False)}\n\n"
                    "Redacta una respuesta breve y precisa en español basada ÚNICAMENTE en ese resultado real."
                ),
            }
        ]
        final_llm = await client.complete_with_tools(
            system_prompt=SYSTEM_PROMPT,
            messages=synthesis_messages,
            tools=None,
        )
        respuesta = final_llm.content.strip()

    return AgentQueryResponse(
        respuesta=respuesta,
        mensaje_sanitizado=mask_result.masked_text,
        redacciones_aplicadas=mask_result.redactions,
        tool_calls=[execution],
        reintentos_json=reintentos_json,
        modelo=client.model_name,
    )
