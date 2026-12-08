"""Package resource loaders that work identically from zipapp (.pyz), wheels, and source checkouts."""

from __future__ import annotations

import importlib.resources as importlib_resources
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .adapters import registered_participant_ids
from .constants import get_skill_dir
from .platform_compat import private_temp_dir

_ROLE_PROMPT_FILES: dict[str, str] = {
    "participant": "participant.md",
    "implementer": "implementer.md",
    "reviewer": "reviewer.md",
}


def _read_bundled_text(*parts: str) -> str | None:
    """Read a UTF-8 text resource from bundled ``roundtable_rt/_data/`` if present."""
    try:
        ref = importlib_resources.files("roundtable_rt").joinpath("_data", *parts)
        if ref.is_file():
            return ref.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, NotADirectoryError, OSError):
        return None
    return None


def _read_source_text(*parts: str) -> str | None:
    try:
        path = get_skill_dir().joinpath(*parts)
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError:
        return None
    return None


def load_data_text(*parts: str) -> str:
    text = _read_bundled_text(*parts)
    if text is not None:
        return text
    text = _read_source_text(*parts)
    if text is not None:
        return text
    raise FileNotFoundError(f"Roundtable resource not found: {'/'.join(parts)}")


def load_role_prompt_text(role: str) -> str:
    fname = _ROLE_PROMPT_FILES.get(role, "participant.md")
    try:
        return load_data_text("prompts", fname).strip()
    except FileNotFoundError:
        return (
            f"You are participating in a roundtable meeting as role={role}. "
            "Respond strictly in the required JSON schema."
        )


def load_schema_text() -> str:
    raw = load_data_text("schemas", "speech_act.schema.json")
    participants = list(registered_participant_ids())
    expected_target = [*participants, "moderator", "user", None]
    parsed = json.loads(raw)
    props = parsed.get("properties")
    if not isinstance(props, dict):
        return raw
    target_prop = props.get("target")
    if isinstance(target_prop, dict) and target_prop.get("enum") == expected_target:
        return raw
    if isinstance(target_prop, dict):
        target_prop["enum"] = expected_target
    return json.dumps(parsed, indent=2) + "\n"


def _strip_descriptions(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _strip_descriptions(v) for k, v in node.items() if k != "description"}
    if isinstance(node, list):
        return [_strip_descriptions(v) for v in node]
    return node


def load_delivery_schema_text(role: str | None = None) -> str:
    """Compact, description-free speech-act schema for provider CLIs; non-reviewers get ``review: null``."""
    parsed = _strip_descriptions(json.loads(load_schema_text()))
    if role is not None and role != "reviewer":
        parsed["properties"]["review"] = {"type": "null"}
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def load_manifest() -> dict[str, Any] | None:
    text = _read_bundled_text("manifest.json")
    if text is None:
        return None
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


@contextmanager
def materialize_schema_file(role: str | None = None) -> Iterator[Path]:
    """Write the delivery speech-act JSON schema to a private 0600 temp file and clean it up on exit."""
    schema_bytes = load_delivery_schema_text(role).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix="rt-schema-", suffix=".json", dir=private_temp_dir())
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(schema_bytes)
        yield tmp_path
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
