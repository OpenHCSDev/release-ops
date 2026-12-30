"""Shared AST and structural audit primitives for OpenHCSDev repositories."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class SourceFinding:
    """One file-and-line anchored static validation finding."""

    path: Path
    line: int
    message: str

    def render(self, repo_root: Path) -> str:
        resolved = self.path.resolve()
        root_resolved = repo_root.resolve()
        rel = (
            resolved.relative_to(root_resolved).as_posix()
            if resolved.is_relative_to(root_resolved)
            else self.path.as_posix()
        )
        return f"{rel}:{self.line}: {self.message}"


@dataclass(frozen=True, slots=True)
class VerifiedArtifactRole:
    """Repository-relative artifact path pinned by SHA-256 digest and declared role."""

    path: str
    sha256: str
    role: str
