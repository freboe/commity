import json
import os
from typing import Any, cast
from urllib.parse import urlparse

import jsonc
from pydantic import BaseModel, Field, field_validator, model_validator

from commity.llm import LLM_CLIENTS, BaseLLMClient
from commity.repository_tools import REPOSITORY_TOOL_NAMES

PROVIDERS_REQUIRING_API_KEY = set(LLM_CLIENTS) - {"ollama"}
THINKING_CAPABLE_GLM_PREFIXES = ("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")


def supports_disable_thinking(provider: str, base_url: str, model: str) -> bool:
    """Return whether Commity knows how to disable thinking for this endpoint."""
    hostname = urlparse(base_url).hostname
    return (
        provider in {"openai", "glm", "bigmodel"}
        and hostname == "open.bigmodel.cn"
        and model.lower().startswith(THINKING_CAPABLE_GLM_PREFIXES)
    )


def infer_context_window_tokens(model: str) -> int:
    """Return a conservative context window for common model families."""
    name = model.lower()
    capabilities = (
        (("gemini-2.5", "gemini-1.5", "gpt-4.1"), 1_000_000),
        (("claude",), 200_000),
        (("gpt-4o", "llama-3.1", "llama3.1", "llama-3.2", "llama3.2"), 128_000),
        (("gpt-3.5",), 16_000),
    )
    for patterns, context_window in capabilities:
        if any(pattern in name for pattern in patterns):
            return context_window
    return 32_768


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError("expected a boolean value")


def _parse_tools(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        if not all(isinstance(name, str) for name in value):
            raise ValueError("allowed_tools must contain only strings")
        return value
    return [name.strip() for name in str(value).split(",") if name.strip()]


def load_config_from_file() -> dict[str, Any]:
    config_paths = [
        os.path.expanduser("~/.commity/config.jsonc"),
        os.path.expanduser("~/.commity/config.json"),
    ]
    config_path = next((path for path in config_paths if os.path.exists(path)), None)
    if config_path:
        with open(config_path) as f:
            try:
                config = jsonc.load(f)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"Invalid JSON/JSONC configuration in {config_path} "
                    f"at line {error.lineno}, column {error.colno}"
                ) from error
            if not isinstance(config, dict):
                raise ValueError(f"Configuration root in {config_path} must be an object")
            return cast("dict[str, Any]", config)
    return {}


class LLMConfig(BaseModel):
    """Configuration for LLM client."""

    provider: str = Field(..., description="LLM provider name")
    base_url: str = Field(..., description="Base URL for the LLM API")
    model: str = Field(..., description="Model name to use")
    api_key: str | None = Field(default=None, description="API key for authentication")
    temperature: float = Field(
        default=0.2, ge=0.0, le=1.0, description="Temperature for generation"
    )
    max_tokens: int = Field(default=512, gt=0, description="Maximum tokens for response")
    context_window_tokens: int = Field(
        default=32768, gt=0, description="Maximum tokens accepted by the model context window"
    )
    timeout: int = Field(default=90, gt=0, description="Request timeout in seconds")
    max_attempts: int = Field(default=3, gt=0, description="Maximum LLM request attempts")
    proxy: str | None = Field(default=None, description="Proxy URL")
    debug: bool = Field(default=False, description="Enable debug mode")
    disable_thinking: bool = Field(
        default=False,
        description="Disable thinking for supported BigModel GLM models",
    )
    allow_tools: bool = Field(default=False, description="Allow model repository tool use")
    allowed_tools: list[str] | None = Field(
        default=None,
        description="Repository tools available to the model; null enables all tools",
    )
    ollama_num_ctx: int | None = Field(
        default=None,
        gt=0,
        description="Optional Ollama runtime context length passed as num_ctx",
    )

    @field_validator("provider")
    @classmethod
    def validate_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        if provider not in LLM_CLIENTS:
            raise ValueError(
                f"Unsupported provider '{provider}'. Supported providers: "
                + ", ".join(sorted(LLM_CLIENTS))
            )
        return provider

    @field_validator("base_url")
    @classmethod
    def normalize_base_url(cls, value: str) -> str:
        base_url = value.strip().rstrip("/")
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("base_url must be an absolute HTTP or HTTPS URL")
        return base_url

    @field_validator("model")
    @classmethod
    def normalize_model(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("model must not be empty")
        return model

    @field_validator("api_key")
    @classmethod
    def normalize_api_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        api_key = value.strip()
        return api_key or None

    @field_validator("allowed_tools")
    @classmethod
    def validate_allowed_tools(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        unknown = set(value) - set(REPOSITORY_TOOL_NAMES)
        if unknown:
            raise ValueError(f"Unknown repository tools: {', '.join(sorted(unknown))}")
        return list(dict.fromkeys(value))

    @model_validator(mode="after")
    def validate_api_key_for_provider(self) -> "LLMConfig":
        """Validate related model settings."""
        if self.provider in PROVIDERS_REQUIRING_API_KEY and not self.api_key:
            raise ValueError(f"API key must be specified for provider '{self.provider}'")
        if self.ollama_num_ctx is not None and self.provider != "ollama":
            raise ValueError("ollama_num_ctx can only be set for the Ollama provider")
        if self.ollama_num_ctx is not None and self.ollama_num_ctx < self.context_window_tokens:
            raise ValueError(
                "ollama_num_ctx must be greater than or equal to context_window_tokens"
            )
        if self.max_tokens >= self.context_window_tokens:
            raise ValueError("max_tokens must be smaller than context_window_tokens")
        if self.disable_thinking and not supports_disable_thinking(
            self.provider, self.base_url, self.model
        ):
            raise ValueError(
                "disable_thinking is only supported for GLM-4.5+ models through "
                "the BigModel OpenAI-compatible API"
            )
        return self

    model_config = {"frozen": False, "validate_assignment": True}


def _resolve_config(
    arg_name: str, args: Any, file_config: dict[str, Any], default: Any, type_cast: Any = None
) -> Any:
    """Helper to resolve config values from args, env, or file."""
    env_key = f"COMMITY_{arg_name.upper()}"
    file_key = arg_name.upper()
    args_val = getattr(args, arg_name, None)

    # Priority: Command-line Arguments > Environment Variables > Configuration File > Default
    value = args_val
    if value is None:
        value = os.getenv(env_key)
    if value is None:
        value = file_config.get(file_key)
    if value is None:
        value = default

    # If we have a default of None and value is also None, that's okay
    if value is None and default is None:
        return None

    if value is not None and type_cast:
        try:
            return type_cast(value)
        except (ValueError, TypeError) as error:
            raise ValueError(
                f"Invalid configuration value for '{arg_name}'; expected {type_cast.__name__}"
            ) from error
    return value


def get_llm_config(args: Any) -> LLMConfig:
    file_config = load_config_from_file()

    provider = str(_resolve_config("provider", args, file_config, "gemini")).strip().lower()
    if provider not in LLM_CLIENTS:
        raise ValueError(
            f"Unsupported provider '{provider}'. Supported providers: "
            + ", ".join(sorted(LLM_CLIENTS))
        )

    client_class: type[BaseLLMClient] = cast("type[BaseLLMClient]", LLM_CLIENTS[provider])
    default_base_url = client_class.default_base_url
    default_model = client_class.default_model

    base_url = _resolve_config("base_url", args, file_config, default_base_url)
    model = _resolve_config("model", args, file_config, default_model)
    api_key = _resolve_config("api_key", args, file_config, None)
    temperature = _resolve_config("temperature", args, file_config, 0.2, float)
    default_max_tokens = 8192 if provider in {"kimi", "moonshot", "glm", "bigmodel"} else 512
    max_tokens = _resolve_config("max_tokens", args, file_config, default_max_tokens, int)
    context_window_tokens = _resolve_config(
        "context_window_tokens",
        args,
        file_config,
        infer_context_window_tokens(model),
        int,
    )
    timeout = _resolve_config("timeout", args, file_config, 90, int)
    max_attempts = _resolve_config("max_attempts", args, file_config, 3, int)
    proxy = _resolve_config("proxy", args, file_config, None)
    debug = _resolve_config("debug", args, file_config, default=False, type_cast=_parse_bool)
    disable_thinking = _resolve_config(
        "disable_thinking",
        args,
        file_config,
        default=False,
        type_cast=_parse_bool,
    )
    allow_tools = _resolve_config(
        "allow_tools", args, file_config, default=False, type_cast=_parse_bool
    )
    allowed_tools = _resolve_config(
        "allowed_tools", args, file_config, default=None, type_cast=_parse_tools
    )
    ollama_num_ctx = _resolve_config("ollama_num_ctx", args, file_config, None, int)

    # Pydantic validates the complete provider configuration before any request is sent.
    config = LLMConfig(
        provider=provider,
        base_url=base_url,
        model=model,
        api_key=api_key,
        temperature=temperature,
        max_tokens=max_tokens,
        context_window_tokens=context_window_tokens,
        timeout=timeout,
        max_attempts=max_attempts,
        proxy=proxy,
        debug=debug,
        disable_thinking=disable_thinking,
        allow_tools=allow_tools,
        allowed_tools=allowed_tools,
        ollama_num_ctx=ollama_num_ctx,
    )

    return config
