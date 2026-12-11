-- Script seguro e idempotente para crear la tabla audit_logs en utilsag
-- sin borrar ni alterar ninguna tabla o dato existente.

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

CREATE INDEX IF NOT EXISTS idx_audit_logs_accion
    ON public.audit_logs (accion, tabla_afectada);

CREATE INDEX IF NOT EXISTS idx_audit_logs_fecha
    ON public.audit_logs (creado_en DESC);

