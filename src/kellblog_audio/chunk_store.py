"""Contract between episode synthesis and whoever persists its finished chunks."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class ChunkStore(Protocol):
    """Saves accepted chunk WAVs so an interrupted episode can continue elsewhere.

    Keys are filesystem- and URL-safe strings that already encode the chunk text and
    every setting that affects its audio, so a hit is always safe to reuse.
    """

    def get(self, key: str, dest: Path) -> bool:
        """Write the saved chunk to dest and return True, or return False if absent."""
        ...

    def put(self, key: str, path: Path) -> None: ...


class SynthesisPaused(RuntimeError):
    """Raised between chunks when the caller asked to stop; finished chunks are saved."""
