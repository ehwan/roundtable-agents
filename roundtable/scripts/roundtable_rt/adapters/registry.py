"""Central fail-closed registry for built-in Roundtable CLI adapters."""

from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .base import AgentAdapter, CommandContext

_ADAPTER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_RESERVED_ADAPTER_IDS = frozenset({"moderator", "user", "system", "host"})

_ADAPTERS: dict[str, AgentAdapter] = {}
_REGISTRY_FROZEN: bool = False
DEFAULT_PARTICIPANTS: tuple[str, ...] = ("agy", "codex", "claude")


def freeze_registry() -> None:
    """Freeze adapter registration after built-in import-time registration completes."""
    global _REGISTRY_FROZEN
    _REGISTRY_FROZEN = True


def is_registry_frozen() -> bool:
    return _REGISTRY_FROZEN


def validate_adapter(adapter: AgentAdapter) -> None:
    """Validate required Roundtable safety and protocol guarantees before registration."""
    if not isinstance(adapter, AgentAdapter):
        raise TypeError(f"Expected AgentAdapter instance, got {type(adapter).__name__}")
    aid = adapter.id
    if not isinstance(aid, str) or not _ADAPTER_ID_RE.fullmatch(aid):
        raise ValueError(f"Invalid adapter id: {aid!r}")
    if aid in _RESERVED_ADAPTER_IDS:
        raise ValueError(f"Reserved adapter id: {aid!r}")
    if not adapter.label or not adapter.default_binary:
        raise ValueError(f"Adapter {aid!r} must define non-empty label and default_binary")
    if adapter.schema_delivery not in ("file", "inline"):
        raise ValueError(f"Adapter {aid!r} has invalid schema_delivery: {adapter.schema_delivery!r}")
    caps = adapter.capabilities
    if not caps.enforces_readonly_sandbox:
        raise ValueError(
            f"Adapter {aid!r} rejected (fail-closed): must enforce a read-only sandbox"
        )
    if not caps.supports_structured_output:
        raise ValueError(
            f"Adapter {aid!r} rejected (fail-closed): must support machine-verifiable structured output"
        )
    dry_ctx = CommandContext(
        binary=adapter.default_binary,
        repo_root="dryrun-repo",
        mode="read-only",
        schema_path=Path("schema.json")
        if adapter.schema_delivery == "file"
        else None,
        schema_text='{"type":"object"}' if adapter.schema_delivery == "inline" else None,
        last_message_path=Path("last.json")
        if adapter.needs_last_message_file
        else None,
    )
    argv = adapter.build_command(dry_ctx)
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError(
            f"Adapter {aid!r} dry-run build_command(read-only) must return a non-empty list[str]"
        )
    if argv[0] != adapter.default_binary:
        raise ValueError(
            f"Adapter {aid!r} dry-run build_command(read-only) must start with ctx.binary"
        )


def register_adapter(adapter: AgentAdapter) -> AgentAdapter:
    """Validate and register a built-in adapter at import time (fail-closed once frozen or duplicated)."""
    if _REGISTRY_FROZEN:
        raise RuntimeError(
            "ADAPTER_REGISTRY_FROZEN: built-in adapters can only be registered at import time"
        )
    validate_adapter(adapter)
    if adapter.id in _ADAPTERS:
        raise ValueError(f"Duplicate adapter id: {adapter.id!r}")
    _ADAPTERS[adapter.id] = adapter
    return adapter


def get_adapter(participant: str) -> AgentAdapter:
    """Return the registered adapter for ``participant`` or raise ``ValueError``."""
    adapter = _ADAPTERS.get(participant)
    if adapter is None:
        raise ValueError(f"Unsupported participant: {participant}")
    return adapter


def has_adapter(participant: str) -> bool:
    return participant in _ADAPTERS


def list_adapters() -> tuple[AgentAdapter, ...]:
    return tuple(_ADAPTERS.values())


def registered_participant_ids() -> tuple[str, ...]:
    return tuple(_ADAPTERS.keys())


def host_adapter_ids() -> tuple[str, ...]:
    return tuple(a.id for a in _ADAPTERS.values() if a.capabilities.can_be_host)


def participant_labels() -> dict[str, str]:
    return {a.id: a.label for a in _ADAPTERS.values()}


def effort_levels_by_cli() -> dict[str, tuple[str, ...]]:
    return {a.id: a.effort_levels for a in _ADAPTERS.values()}


def all_host_env_names() -> frozenset[str]:
    names: set[str] = set()
    for adapter in _ADAPTERS.values():
        names.update(adapter.host_env_names)
    return frozenset(names)


def all_host_env_prefixes() -> tuple[str, ...]:
    prefixes: list[str] = []
    seen: set[str] = set()
    for adapter in _ADAPTERS.values():
        for prefix in adapter.host_env_prefixes:
            if prefix not in seen:
                seen.add(prefix)
                prefixes.append(prefix)
    return tuple(prefixes)


def all_auth_error_markers() -> tuple[str, ...]:
    markers: list[str] = []
    seen: set[str] = set()
    for adapter in _ADAPTERS.values():
        for marker in adapter.auth_error_markers:
            if marker not in seen:
                seen.add(marker)
                markers.append(marker)
    return tuple(markers)


def all_synthetic_parse_errors() -> frozenset[str]:
    errors: set[str] = set()
    for adapter in _ADAPTERS.values():
        errors.update(adapter.synthetic_parse_errors)
    return frozenset(errors)


def global_skill_dirs(home: Path) -> list[Path]:
    dirs: list[Path] = []
    for adapter in _ADAPTERS.values():
        if adapter.global_skill_subpath:
            dirs.append(home.joinpath(*adapter.global_skill_subpath))
    return dirs


def local_skill_dirs(project: Path) -> list[Path]:
    dirs: list[Path] = []
    for adapter in _ADAPTERS.values():
        if adapter.local_skill_subpath:
            dirs.append(project.joinpath(*adapter.local_skill_subpath))
    return dirs


@contextmanager
def _temporary_adapter(adapter: AgentAdapter) -> Iterator[AgentAdapter]:
    """Private test-only helper that temporarily registers an adapter for isolated schema/registry tests."""
    global _REGISTRY_FROZEN
    was_frozen = _REGISTRY_FROZEN
    validate_adapter(adapter)
    if adapter.id in _ADAPTERS:
        raise ValueError(f"Duplicate adapter id: {adapter.id!r}")
    _REGISTRY_FROZEN = False
    _ADAPTERS[adapter.id] = adapter
    try:
        yield adapter
    finally:
        _ADAPTERS.pop(adapter.id, None)
        _REGISTRY_FROZEN = was_frozen
