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
    "moderator": "moderator.md",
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
    expected_role_assignee = [*participants, None]
    parsed = json.loads(raw)
    props = parsed.get("properties")
    if not isinstance(props, dict):
        return raw
    target_prop = props.get("target")
    decision_prop = props.get("decision")
    decision_props = decision_prop.get("properties") if isinstance(decision_prop, dict) else None
    impl_prop = decision_props.get("implementer") if isinstance(decision_props, dict) else None
    rev_prop = decision_props.get("reviewer") if isinstance(decision_props, dict) else None
    if (
        isinstance(target_prop, dict)
        and isinstance(impl_prop, dict)
        and isinstance(rev_prop, dict)
        and target_prop.get("enum") == expected_target
        and impl_prop.get("enum") == expected_role_assignee
        and rev_prop.get("enum") == expected_role_assignee
    ):
        return raw
    if isinstance(target_prop, dict):
        target_prop["enum"] = expected_target
    if isinstance(impl_prop, dict):
        impl_prop["enum"] = expected_role_assignee
    if isinstance(rev_prop, dict):
        rev_prop["enum"] = expected_role_assignee
    return json.dumps(parsed, indent=2) + "\n"


def load_manifest() -> dict[str, Any] | None:
    text = _read_bundled_text("manifest.json")
    if text is None:
        return None
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else None


@contextmanager
def materialize_schema_file() -> Iterator[Path]:
    """Write the bundled speech-act JSON schema to a private 0600 temp file and clean it up on exit."""
    schema_bytes = load_schema_text().encode("utf-8")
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
