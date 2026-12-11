"""create_audit_logs_safe

Revision ID: 9f3c1b2d4e5a
Revises: 8e4e2aea8a4a
Create Date: 2026-12-08 20:50:00.000000

Crea la tabla audit_logs y sus índices de forma idempotente (IF NOT EXISTS)
sin borrar ni alterar ninguna tabla o dato existente en la BD restaurada.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "9f3c1b2d4e5a"
down_revision: Union[str, Sequence[str], None] = "8e4e2aea8a4a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crea audit_logs solo si no existe, preservando el resto del esquema."""
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS public.audit_logs (
            id BIGSERIAL PRIMARY KEY,
            usuario_id INTEGER REFERENCES public.usuarios_tecnicos(id),
            actor_externo VARCHAR(100),
            origen VARCHAR(30) NOT NULL,
            accion VARCHAR(50) NOT NULL,
            tabla_afectada VARCHAR(50),
            registro_id INTEGER,
            datos_anteriores JSONB,
            datos_nuevos JSONB,
            ip_address VARCHAR(45),
            motivo TEXT,
            creado_en TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_logs_accion
            ON public.audit_logs (accion, tabla_afectada);
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_audit_logs_fecha
            ON public.audit_logs (creado_en DESC);
        """
    )


def downgrade() -> None:
    """No elimina audit_logs automáticamente para proteger trazabilidad histórica."""
    pass

