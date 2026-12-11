"""Filesystem-based memory storage backend."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ares.core.memory.base import BaseMemory
from ares.core.utils.logging import get_logger

logger = get_logger(__name__)


class FilesystemMemory(BaseMemory):
    """Memory storage backed by the filesystem."""

    def __init__(self, root: Path) -> None:
        """Initialize with a root directory for memory storage."""
        self.root = Path(root).resolve()

    def _safe_path(self, rel_path: str) -> Path | None:
        """
        Validate and resolve a relative path against root.

        Returns the resolved Path if valid, else None.
        Rejects: absolute paths, paths escaping root, non-.md files.
        """
        # Reject absolute paths
        if os.path.isabs(rel_path):
            return None

        # Resolve the path
        resolved = (self.root / rel_path).resolve()

        # Check if path escapes root
        try:
            resolved.relative_to(self.root)
        except ValueError:
            return None

        # Check for .md extension (case-insensitive)
        if not resolved.suffix.lower() == ".md":
            return None

        return resolved

    @staticmethod
    async def _run_grep(mode: str, pattern: str, directory: Path) -> tuple[int, bytes, bytes]:
        """Run grep over directory with argv only (never a shell)."""
        proc = await asyncio.create_subprocess_exec(
            "grep", "-r", "-i", "-n", "-C", "1", mode, "-e", pattern, "--", str(directory),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        return proc.returncode, stdout, stderr

    async def grep(self, pattern: str, scope: str = "all") -> str:
        """
        Search memory for pattern; scope: all|short|long.

        Returns matching lines capped at 4000 chars, or "No matches."
        """
        # Map scope to directory
        if scope == "short":
            directory = self.root / "short-term"
        elif scope == "long":
            directory = self.root / "long-term"
        else:
            # Default to all for any other value
            directory = self.root

        # Check if directory exists
        if not directory.exists():
            return "No matches."

        # -E: the model writes alternations like `heat|thermostat`; basic grep
        # treats `|` literally, and 336 of 336 such searches in the live trace
        # came back "No matches". A pattern grep rejects (`foo(`) is retried
        # as a literal string rather than reported as no matches.
        returncode, stdout, stderr = await self._run_grep("-E", pattern, directory)
        if returncode > 1:
            logger.warning(f"memory grep: bad pattern {pattern!r}, retrying literally: "
                           f"{stderr.decode(errors='replace').strip()}")
            returncode, stdout, stderr = await self._run_grep("-F", pattern, directory)
        if returncode != 0:
            if returncode > 1:
                logger.warning(f"memory grep error (code {returncode}): {stderr.decode(errors='replace')}")
            return "No matches."

        # Decode stdout
        result = stdout.decode(errors="replace")

        # Cap at 4000 characters
        if len(result) > 4000:
            result = result[:4000] + "\n...truncated"

        return result

    async def read(self, rel_path: str) -> str:
        """Read a file from memory; return content or error string."""
        path = self._safe_path(rel_path)
        if path is None:
            return f"error: invalid path '{rel_path}' (must be a relative .md path within memory)"

        if not path.exists():
            return f"error: '{rel_path}' not found"

        def _read_file() -> str:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()

        return await asyncio.to_thread(_read_file)

    async def write(
        self, rel_path: str, content: str, mode: str = "append"
    ) -> str:
        """Write content to file; mode: append|overwrite; return status or error."""
        path = self._safe_path(rel_path)
        if path is None:
            return f"error: invalid path '{rel_path}' (must be a relative .md path within memory)"

        def _write_file() -> None:
            # Create parent directories
            path.parent.mkdir(parents=True, exist_ok=True)

            if mode == "overwrite":
                # Write, replacing the file
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
            else:
                # Append mode (default): separate from existing content with a
                # newline, but don't start a new file with a blank line.
                has_content = path.exists() and path.stat().st_size > 0
                with open(path, "a", encoding="utf-8") as f:
                    f.write(("\n" if has_content else "") + content)

        await asyncio.to_thread(_write_file)
        return f"Written to {rel_path}."

    async def list(self) -> str:
        """List all files in memory with sizes; return listing or error string."""

        def _list_files() -> str:
            lines = []
            for file_path in sorted(self.root.rglob("*.md")):
                if file_path.is_file():
                    rel = file_path.relative_to(self.root)
                    size = file_path.stat().st_size
                    lines.append(f"{rel} ({size} bytes)")

            if not lines:
                return "Memory is empty."

            return "\n".join(lines)

        return await asyncio.to_thread(_list_files)

    async def delete(self, rel_path: str) -> str:
        """Delete a file from memory; return status or error string."""
        path = self._safe_path(rel_path)
        if path is None:
            return f"error: invalid path '{rel_path}' (must be a relative .md path within memory)"

        if not path.exists():
            return f"error: '{rel_path}' not found"

        def _delete_file() -> None:
            path.unlink()

        await asyncio.to_thread(_delete_file)
        return f"Deleted {rel_path}."

    async def reconcile_index(self) -> dict:
        """Add missing long-term files to INDEX.md and report stale entries.

        The index is LLM-maintained (F5), and the live store shows it drifting:
        INDEX.md described 2 of 6 long-term files, so four memories — including
        people.md and communication-preferences.md — were invisible to anything
        that consults the index before reading. Nothing ever reconciled it.

        This is deliberately mechanical bookkeeping, not authorship: a missing
        file gets a stub line the model can improve, and an entry pointing at a
        file that no longer exists is REPORTED but never deleted, because
        removing a line the model wrote is destructive and it may be mid-edit.
        """
        long_term_dir = self.root / "long-term"
        index_path = self.root / "INDEX.md"

        def _reconcile() -> dict:
            if not long_term_dir.exists():
                return {"added": [], "stale": []}

            existing = sorted(
                f"long-term/{p.name}"
                for p in long_term_dir.glob("*.md")
                if p.is_file()
            )
            text = index_path.read_text(encoding="utf-8") if index_path.exists() else ""

            added = [rel for rel in existing if rel not in text]
            # An index line naming a long-term file that is no longer on disk.
            stale = []
            for line in text.splitlines():
                for token in line.replace("**", " ").replace("`", " ").split():
                    cleaned = token.strip("*_()[],;:")
                    if cleaned.startswith("long-term/") and cleaned.endswith(".md"):
                        if cleaned not in existing and cleaned not in stale:
                            stale.append(cleaned)

            if added:
                stubs = "\n".join(
                    f"- **{rel}** — (not yet described; added by housekeeping)"
                    for rel in added
                )
                body = text.rstrip("\n")
                index_path.write_text(
                    (body + "\n" if body else "") + stubs + "\n", encoding="utf-8"
                )

            return {"added": added, "stale": stale}

        return await asyncio.to_thread(_reconcile)

    async def prune_short_term(self, retention_days: int) -> int:
        """Delete short-term files older than retention window; return count deleted."""
        short_term_dir = self.root / "short-term"

        if not short_term_dir.exists():
            return 0

        def _prune() -> int:
            now = datetime.now(timezone.utc).date()
            cutoff_date = now - timedelta(days=retention_days)
            deleted_count = 0

            for file_path in short_term_dir.glob("*.md"):
                if not file_path.is_file():
                    continue

                # Try to parse filename stem as YYYY-MM-DD
                stem = file_path.stem
                try:
                    file_date = datetime.strptime(stem, "%Y-%m-%d").date()
                except ValueError:
                    # Skip files whose stem is not a valid date
                    continue

                # Delete if strictly older than retention window
                if file_date < cutoff_date:
                    file_path.unlink()
                    deleted_count += 1

            return deleted_count

        return await asyncio.to_thread(_prune)
