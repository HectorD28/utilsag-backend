from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuración centralizada de la aplicación cargada desde variables de entorno."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str = "UtilSAG-AI Backend"
    APP_ENV: str = "development"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    BACKEND_API_KEY: str = ""

    DATABASE_URL: str = (
        "postgresql+asyncpg://postgres:postgres@localhost:5432/utilsag"
    )
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_ECHO: bool = False

    # LLM Orchestration & Vision (Google GenAI SDK - Vía B)
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL_NAME: str = "gemini-3.5-flash-lite"
    LLM_PROVIDER: str = "gemini"
    LLM_MODEL: str = "gemini-3.5-flash-lite"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = ""
    LLM_TIMEOUT_SECONDS: float = 20.0
    LLM_MAX_RETRIES: int = 2

    @property
    def effective_gemini_api_key(self) -> str:
        return (self.GEMINI_API_KEY or self.LLM_API_KEY).strip()

    @property
    def effective_gemini_model(self) -> str:
        return (self.GEMINI_MODEL_NAME or self.LLM_MODEL or "gemini-2.5-flash").strip()

    # Kill Switch & Admin Web Panel (HU-12 / Admin)
    ADMIN_KILLSWITCH_KEY: str = ""
    ADMIN_USERNAME: str = "admin_fisi"
    ADMIN_PASSWORD: str = "utilsag_demo_2026"
    ADMIN_SESSION_SECRET: str = "utilsag-admin-session-2026"


@lru_cache
def get_settings() -> Settings:
    return Settings()

