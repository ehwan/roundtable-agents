"""Read-only session listing, viewing, and redacted Markdown export paths."""

from __future__ import annotations

import os
import stat
import unicodedata
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .config import scoped_repo_root, validate_configured_state_root
from .constants import redact_secrets, redact_secrets_deep
from .engine_state import _load_state, validate_state_schema, work_root
from .git_ops import git_path_is_tracked, is_git_repo, resolve_repo_root
from .platform_compat import O_BINARY, SUPPORTS_DIR_FD, is_link_like, private_dir_problem, read_is_ignore_all, replace_file
from .platform_compat import lstat_is_link_like  # Junction-aware on Windows
from .security import assert_safe_runtime_location
from .storage import check_state_access, get_state_root, read_json, read_transcript, session_dir


def list_sessions(repo: str | None = None) -> list[dict[str, Any]]:
    """List saved sessions using metadata ONLY (never reads transcript/knowledge/summary)."""
    scoped_target = resolve_repo_root(os.path.expanduser(repo)) if repo is not None else None
    assert_safe_runtime_location(scoped_target)
    with scoped_repo_root(scoped_target):
        validate_configured_state_root(scoped_target)
        sroot = get_state_root(scoped_target) / "sessions"
        check_state_access()  # Same non-mutating root/sessions checks as status and view.
        if not sroot.exists():
            return []
        out: list[dict[str, Any]] = []
        for child in sorted(sroot.iterdir()):
            # Classify with lstat before touching metadata: never follow a linked session directory.
            try:
                info = os.lstat(child)
            except FileNotFoundError:
                continue
            if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
                continue
            problem = private_dir_problem(child, require_protected=False)
            if problem is not None:
                if repo is None:
                    out.append({"id": child.name, "unsafe": True, "error": f"not private: {problem}"})
                continue
            sp = child / "state.json"
            if not sp.exists():
                continue
            try:
                st = read_json(sp)
                try:
                    validate_state_schema(st, session_id=child.name)
                except ValueError as schema_exc:
                    if isinstance(st, dict):
                        if repo is not None and repo not in (st.get("repo_root"), work_root(st)):
                            continue
                        out.append(
                            {
                                "id": st.get("id", child.name),
                                "title": st.get("title", ""),
                                "created_at": st.get("created_at"),
                                "updated_at": st.get("updated_at"),
                                "repo_root": st.get("repo_root"),
                                "mode": st.get("mode"),
                                "recipe": st.get("recipe"),
                                "phase": st.get("phase"),
                                "status": st.get("status"),
                                "halt_reason": st.get("halt_reason"),
                                "schema_version": st.get("schema_version"),
                                "incompatible": True,
                                "error": str(schema_exc),
                            }
                        )
                    elif repo is None:
                        out.append({"id": child.name, "corrupted": True})
                    continue
                if repo is not None and repo not in (st.get("repo_root"), work_root(st)):
                    continue
                out.append(
                    {
                        "id": st.get("id", child.name),
                        "title": st.get("title", ""),
                        "created_at": st.get("created_at"),
                        "updated_at": st.get("updated_at"),
                        "repo_root": st.get("repo_root"),
                        "mode": st.get("mode"),
                        "recipe": st.get("recipe"),
                        "phase": st.get("phase"),
                        "status": st.get("status"),
                        "halt_reason": st.get("halt_reason"),
                    }
                )
            except Exception:
                if repo is None:
                    out.append({"id": child.name, "corrupted": True})
        return out


def sessions_for_repo(repo: str | None = None) -> list[dict[str, Any]]:
    root = resolve_repo_root(os.path.expanduser(repo) if repo is not None else os.getcwd())
    return sorted(
        list_sessions(root),
        key=lambda row: (row["status"] == "active", row["updated_at"] or "", row["id"]),
        reverse=True,
    )


def resolve_session_id(session_id: str | None = None, repo: str | None = None) -> str:
    if session_id is not None and repo is None:
        return session_id
    for session in sessions_for_repo(repo):
        if session_id is None or session["id"] == session_id:
            return session["id"]
    raise FileNotFoundError(f"No matching roundtable session for {repo or os.getcwd()}")


def display_text(text: str) -> str:
    """Keep line breaks and readable Unicode while stripping terminal controls."""
    clean = "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Cs")
    )
    return redact_secrets(clean)


def view_session(session_id: str, section: str, tail: int | None = None) -> dict[str, Any]:
    state = _load_state(session_id)
    result: dict[str, Any] = {
        "session_id": session_id,
        "title": display_text(state["title"]),
        "recipe": state.get("recipe"),
    }
    sections = ("transcript", "summary", "decision", "review") if section == "all" else (section,)
    formatted = []
    for name in sections:
        if name == "transcript":
            entries = read_transcript(session_id, ignore_corrupt_tail=True)
            if tail is not None:
                entries = entries[-tail:] if tail else []
            rows = [
                {key: entry.get(key) for key in ("seq", "ts", "speaker", "type", "summary", "content", "evidence")}
                for entry in entries
            ]
            result[name] = redact_secrets_deep(rows)
            lines = [f"# Transcript ({session_id}) · {result['title']}"]
            for row in result[name]:
                lines.extend([
                    "",
                    f"## #{row['seq']} [{row['speaker']}/{row['type']}] {row['summary']}",
                    "",
                    row["content"] or "",
                ])
                if row["evidence"]:
                    lines.extend(["", *(f"- {item}" for item in row["evidence"])])
            formatted.append(display_text("\n".join(lines)))
        else:
            path = session_dir(session_id) / f"{name}.md"
            try:
                result[name] = display_text(path.read_text(encoding="utf-8")).rstrip()
            except FileNotFoundError:
                result[name] = None
            formatted.append(result[name] or f"# {name.title()}\n\nNot recorded yet.")
    result["formatted"] = "\n\n".join(formatted)
    return result


def _write_export_file(directory: int, name: str, text: str) -> None:
    temporary = f".export-{uuid.uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _assert_stable_export_dir(directory: Path, expected: os.stat_result) -> None:
    """Fail if the export directory was swapped for a link/junction or another directory meanwhile."""
    info = os.lstat(directory)
    if (
        is_link_like(info)
        or not stat.S_ISDIR(info.st_mode)
        or (expected.st_ino and info.st_ino and (info.st_ino, info.st_dev) != (expected.st_ino, expected.st_dev))
    ):
        raise ValueError(f"Export refused: {directory.name!r} changed while exporting")


def _write_export_file_by_path(directory: Path, name: str, text: str, expected: os.stat_result | None = None) -> None:
    # ``expected`` is the identity verified by the directory walk, so a swap after the walk is caught too.
    expected = expected or os.lstat(directory)
    _assert_stable_export_dir(directory, expected)
    temporary = directory / f".export-{uuid.uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | O_BINARY, 0o600)
    identity = os.fstat(fd)

    def still_ours() -> bool:
        """The pathname still names the very file we created (never act on a replacement)."""
        try:
            placed = os.lstat(temporary)
        except FileNotFoundError:
            return False
        if is_link_like(placed) or not stat.S_ISREG(placed.st_mode):
            return False
        return not identity.st_ino or (placed.st_dev, placed.st_ino) == (identity.st_dev, identity.st_ino)

    published = False
    try:
        # Before writing any content, prove the new file really sits in the verified directory.
        try:
            _assert_stable_export_dir(directory, expected)
            if not still_ours():
                raise ValueError(f"Export refused: {name} temporary file changed while exporting")
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        _assert_stable_export_dir(directory, expected)
        if not still_ours():
            raise ValueError(f"Export refused: {name} temporary file changed while exporting")
        replace_file(temporary, directory / name)
        published = True
    finally:
        # Remove only our own leftover; a replaced pathname is left untouched for inspection.
        if not published and still_ours():
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _export_documents_by_path(root: Path, parts: tuple[str, ...], documents: dict[str, str]) -> None:
    """Windows variant of the export walk: reject links/junctions at every level by lstat."""
    directory = root
    for depth, part in enumerate((".roundtable", *parts)):
        directory = directory / part
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Export refused: {part!r} must be a real directory (no symlinks)")
        entries = os.listdir(directory)
        if ".git" in entries:
            raise ValueError("Export refused: destination is inside a nested Git repository")
        if depth == 0:
            if ".gitignore" not in entries:
                if entries:
                    raise ValueError("Export refused: existing .roundtable has no export ignore file")
                _write_export_file_by_path(directory, ".gitignore", "*\n", info)
            else:
                ignore = directory / ".gitignore"
                ignore_info = os.lstat(ignore)
                valid = not is_link_like(ignore_info) and stat.S_ISREG(ignore_info.st_mode)
                if valid:
                    with open(ignore, "rb") as handle:
                        valid = read_is_ignore_all(handle)
                if not valid:
                    raise ValueError("Export refused: existing .roundtable/.gitignore must contain only '*'")
    destination = info
    for name in documents:
        try:
            existing = os.lstat(directory / name)
        except FileNotFoundError:
            continue
        if is_link_like(existing) or not stat.S_ISREG(existing.st_mode):
            raise ValueError(f"Export refused: {name} must be a regular file")
    for name, text in documents.items():
        _write_export_file_by_path(directory, name, text + "\n", destination)


def export_session_to_repo(session_id: str, out: str | None = None) -> dict[str, Any]:
    """Write only redacted Markdown beneath the original repository's ignored directory."""
    state = _load_state(session_id)
    root = Path(state["repo_root"])
    hidden = root / ".roundtable"
    cfg_export_dir = (state.get("config_snapshot") or {}).get("export_dir")
    if out is not None:
        destination = root / Path(out).expanduser()
    elif cfg_export_dir:
        destination = root / Path(str(cfg_export_dir)) / session_id
    else:
        destination = hidden / "sessions" / session_id
    try:
        parts = destination.relative_to(hidden).parts
    except ValueError:
        raise ValueError("--out must be a directory under the repository's .roundtable/") from None
    if not parts or any(part in ("..", ".git") for part in parts):
        raise ValueError("--out must be a subdirectory of .roundtable/ without traversal")

    if resolve_repo_root(str(root)) != str(root):
        raise ValueError("Stored repository root no longer matches the current repository")
    if is_git_repo(str(root)) and git_path_is_tracked(str(root), ".roundtable"):
        raise ValueError("Export refused: .roundtable is tracked or staged in Git")

    transcript = view_session(session_id, "transcript")["formatted"]
    documents = {"transcript.md": transcript}
    for name in ("summary", "decision", "review"):
        documents[f"{name}.md"] = view_session(session_id, name)["formatted"]

    if not SUPPORTS_DIR_FD:
        _export_documents_by_path(root, parts, documents)
        return {"session_id": session_id, "out": str(destination), "files": list(documents)}

    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for depth, part in enumerate((".roundtable", *parts)):
            try:
                os.mkdir(part, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            try:
                directory = os.open(part, flags, dir_fd=directory)
            except OSError as exc:
                raise ValueError(f"Export refused: {part!r} must be a real directory (no symlinks)") from exc
            stack.callback(os.close, directory)
            entries = os.listdir(directory)
            if ".git" in entries:
                raise ValueError("Export refused: destination is inside a nested Git repository")
            if depth == 0:
                if ".gitignore" not in entries:
                    if entries:
                        raise ValueError("Export refused: existing .roundtable has no export ignore file")
                    _write_export_file(directory, ".gitignore", "*\n")
                else:
                    ignore_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(".gitignore", ignore_flags, dir_fd=directory), "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or not read_is_ignore_all(handle):
                            raise ValueError("Export refused: existing .roundtable/.gitignore must contain only '*'")
        for name in documents:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Export refused: {name} must be a regular file")
        for name, text in documents.items():
            _write_export_file(directory, name, text + "\n")
    return {"session_id": session_id, "out": str(destination), "files": list(documents)}
