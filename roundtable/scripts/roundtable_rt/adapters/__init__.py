"""Built-in Roundtable CLI adapters and central registry."""

from __future__ import annotations

from .agy import AGY_EFFORT_LEVELS, AgyAdapter
from .base import (
    AdapterCapabilities,
    AgentAdapter,
    CommandContext,
    ParseContext,
    RawActivityEvent,
    extract_json_object,
)
from .claude import CLAUDE_EFFORT_LEVELS, ClaudeAdapter
from .codex import CODEX_EFFORT_LEVELS, CodexAdapter
from .registry import (
    DEFAULT_PARTICIPANTS,
    all_auth_error_markers,
    all_host_env_names,
    all_host_env_prefixes,
    all_synthetic_parse_errors,
    effort_levels_by_cli,
    freeze_registry,
    get_adapter,
    global_skill_dirs,
    has_adapter,
    host_adapter_ids,
    is_registry_frozen,
    list_adapters,
    local_skill_dirs,
    participant_labels,
    register_adapter,
    registered_participant_ids,
    validate_adapter,
)

AGY_ADAPTER = register_adapter(AgyAdapter())
CODEX_ADAPTER = register_adapter(CodexAdapter())
CLAUDE_ADAPTER = register_adapter(ClaudeAdapter())
freeze_registry()

__all__ = [
    "AGY_ADAPTER",
    "AGY_EFFORT_LEVELS",
    "AdapterCapabilities",
    "AgentAdapter",
    "AgyAdapter",
    "CLAUDE_ADAPTER",
    "CLAUDE_EFFORT_LEVELS",
    "CODEX_ADAPTER",
    "CODEX_EFFORT_LEVELS",
    "ClaudeAdapter",
    "CodexAdapter",
    "CommandContext",
    "DEFAULT_PARTICIPANTS",
    "ParseContext",
    "RawActivityEvent",
    "all_auth_error_markers",
    "all_host_env_names",
    "all_host_env_prefixes",
    "all_synthetic_parse_errors",
    "effort_levels_by_cli",
    "extract_json_object",
    "get_adapter",
    "global_skill_dirs",
    "has_adapter",
    "host_adapter_ids",
    "is_registry_frozen",
    "list_adapters",
    "local_skill_dirs",
    "participant_labels",
    "registered_participant_ids",
    "validate_adapter",
]
