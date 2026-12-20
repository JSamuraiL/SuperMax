import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import URL


def secret(name: str) -> str:
    path = Path(os.getenv("SECRETS_DIR", "/run/secrets")) / name
    # Compose mounts secret names, setup stores source files with .txt.
    if not path.exists():
        path = path.with_suffix(".txt")
    return path.read_text(encoding="utf-8-sig").strip()


class Settings(BaseModel):
    provider: Literal["openrouter", "ohmylama"] = "openrouter"
    lama_model: str = Field(default="glm-5.2", min_length=1, max_length=200)
    retention_days: int = Field(default=30, ge=1, le=365)
    group_daily: int = Field(default=40, ge=1, le=1000)
    user_daily: int = Field(default=10, ge=1, le=1000)
    input_chars: int = Field(default=12000, ge=1000, le=24000)
    output_tokens: int = Field(default=8192, ge=100)
    media: bool = False
    media_lite: bool = False
    lama_vision: bool = False
    media_dir: Path = Path('/media')
    asr: bool = False
    models: list[str]

    @classmethod
    def load(cls):
        return cls(
            provider=os.getenv("LLM_PROVIDER", "openrouter"),
            lama_model=os.getenv("OHMYLAMA_MODEL", "glm-5.2"),
            retention_days=os.getenv("RETENTION_DAYS", "30"),
            group_daily=os.getenv("GROUP_DAILY_REQUESTS", "40"),
            user_daily=os.getenv("USER_DAILY_REQUESTS", "10"),
            input_chars=os.getenv("LLM_INPUT_CHARS", "12000"),
            output_tokens=os.getenv("LLM_OUTPUT_TOKENS", "8192"),
            media=os.getenv("MEDIA_ENABLED", "false"),
            media_lite=os.getenv('MEDIA_LITE', 'false'),
            lama_vision=os.getenv('OHMYLAMA_VISION', 'false'),
            media_dir=os.getenv('MEDIA_DIR', '/media'),
            asr=os.getenv("ASR_ENABLED", "false"),
            models=[x.strip() for x in os.getenv(
                "OPENROUTER_MODELS", "nvidia/nemotron-3.5-lightning:free"
            ).split(",") if x.strip()],
        )


def database_url(role: str | None = None):
    role = role or os.getenv("DB_ROLE", "bot_app")
    name = {"postgres": "db_admin_password", "bot_app": "db_bot_password",
            "media_worker": "db_worker_password"}[role]
    return URL.create("postgresql+psycopg", username=role, password=secret(name),
                      host=os.getenv("DB_HOST", "db"), database=os.getenv("POSTGRES_DB", "supermax"))
