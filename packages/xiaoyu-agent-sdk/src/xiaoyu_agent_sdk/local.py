"""Resolve a model through this machine's Xiaoyu configuration. Explicit opt-in only.

Sessions never read the user's configuration: the host passes endpoint, key and protocol.
A host that wants "whatever this machine's Xiaoyu would use for model X" calls local_model()
once and passes the result on. Nothing else in the SDK reads that configuration.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Literal, cast

from .types import ConfigurationError, ModelOptions

_ENVIRONMENT = threading.Lock()


def local_model(name: str, *, env_file: Path | None = None) -> ModelOptions:
    """ModelOptions for `name`, routed as this machine's Xiaoyu would route it.

    Reads the user-level Xiaoyu .env (or env_file), with real environment variables
    taking precedence, then keys by the same names from the OS keychain. A working
    directory .env is never read. Raises ConfigurationError when no configured provider
    serves the model or the route needs something ModelOptions cannot carry; it never
    substitutes another model, and fallback models are not resolved.

    The file's values are visible in os.environ only while this call runs and are removed
    before it returns; other threads may observe them during that window.
    """
    if not isinstance(name, str) or not name.strip():
        raise ConfigurationError("local_model needs a model name")
    name = name.strip()
    from xiaoyu.config import Config, MissingConfig, _parse_dotenv, home_dir, user_env_path

    path = Path(env_file).expanduser() if env_file is not None else user_env_path()
    if env_file is not None and not path.is_file():
        raise ConfigurationError(f"Xiaoyu configuration file not found: {path}")
    values = _parse_dotenv(path) if path.is_file() else {}
    # No home directory (service accounts, cleared environments, container UIDs without a
    # passwd entry) must not crash the lookup; the workspace is only a placeholder here.
    workspace = home_dir() or path.parent
    with _ENVIRONMENT:
        added = [key for key in values if key not in os.environ]
        try:
            for key in added:
                os.environ[key] = values[key]
            try:
                return _resolve(name, Config.from_env(workspace=workspace))
            except MissingConfig as error:
                raise ConfigurationError(f"Cannot resolve model {name}: {error}") from None
        finally:
            for key in added:
                os.environ.pop(key, None)


def _resolve(name: str, config) -> ModelOptions:
    from xiaoyu import providers
    from xiaoyu.providers import GOOGLE, SCRIPTED_PROVIDER, UnknownModel, covers

    registry = providers.build(config)
    prefix, separator, rest = name.partition("/")
    provider = registry.get(prefix) if separator and rest else None
    model = rest if provider is not None else name
    if provider is None:
        provider = next((item for item in registry.providers if item.accepts(model)), None)
    if provider is None:
        configured = ", ".join(item.name for item in registry.providers) or "none"
        raise UnknownModel(f"no configured provider serves it (configured providers: {configured})")
    protocol = provider.protocol_for(model)
    unsupported = [reason for applies, reason in (
        (provider.name == SCRIPTED_PROVIDER, "the scripted test provider"),
        (bool(provider.aws_region), "AWS credential-chain signing"),
        (protocol == GOOGLE, "the Google native protocol"),
        (bool(provider.headers), "custom request headers"),
        (covers(provider.text_tool_models, model), "text-protocol tool calls"),
        (covers(provider.signature_models, model), "thought-signature replay"),
    ) if applies]
    if unsupported:
        raise ConfigurationError(
            f"Model {name} routes to provider {provider.name}, which needs {' and '.join(unsupported)}; "
            "ModelOptions cannot carry that. Pass ModelOptions(client=...) or pick another route."
        )
    vision = provider.sees_images(model) or providers._vision_override(name)
    # The Google protocol was rejected above; what remains is what ModelOptions accepts.
    wire = cast(Literal["chat", "responses", "anthropic"], protocol)
    return ModelOptions(model, provider.base_url, provider.api_key, wire,
                        request_timeout=config.request_timeout, vision=vision)
