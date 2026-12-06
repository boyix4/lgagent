from pathlib import Path
import tomllib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, field_validator


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    url: SecretStr

    @field_validator("url")
    @classmethod
    def check_database_url(cls, value: SecretStr) -> SecretStr:
        url = value.get_secret_value().strip()
        if not url.startswith("postgresql+asyncpg://"):
            raise ValueError("Use a postgresql+asyncpg database URL")
        return SecretStr(url)

    @classmethod
    def from_file(cls, path: str | Path = "config.local.toml") -> "DatabaseConfig":
        with Path(path).open("rb") as file:
            return cls.model_validate(tomllib.load(file).get("database", {}))


class ModelConfig(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, str_strip_whitespace=True,
    )

    model: str = Field(min_length=1)
    api_key: SecretStr | None = None
    api_base: str | None = Field(default=None, min_length=1)
    timeout_seconds: float = Field(default=60, gt=0)
    json_mode: bool = False
    completion_options: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("api_key")
    @classmethod
    def strip_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        return SecretStr(value.get_secret_value().strip()) if value is not None else None

    @field_validator("completion_options")
    @classmethod
    def check_completion_options(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        reserved = {
            "model", "custom_llm_provider", "api_key", "api_base", "base_url", "timeout",
            "messages", "tools", "response_format", "stream",
        }
        conflicts = reserved.intersection(value)
        if conflicts:
            raise ValueError(f"Reserved completion options: {', '.join(sorted(conflicts))}")
        return value


class LoopConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    recursion_limit: int = Field(default=50, ge=2)


class ScriptConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    max_output_bytes: int = Field(default=65536, gt=0, strict=True)


class FileConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_file_bytes: int = Field(default=1048576, gt=0, strict=True)


class RunnerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    llm: ModelConfig
    loop: LoopConfig = Field(default_factory=LoopConfig)
    scripts: ScriptConfig = Field(default_factory=ScriptConfig)
    files: FileConfig = Field(default_factory=FileConfig)
    database: DatabaseConfig | None = None

    @classmethod
    def from_file(cls, path: str | Path = "config.local.toml") -> "RunnerConfig":
        with Path(path).open("rb") as file:
            return cls.model_validate(tomllib.load(file))
