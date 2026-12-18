"""A record's files: what an adapter lists, and how --file narrows the list."""
from __future__ import annotations

import fnmatch
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

__all__ = ["ArchiveInventory", "File", "InventoryMember", "http_url", "select"]


@dataclass(frozen=True)
class InventoryMember:
    name: str
    size: int
    type: str

    def as_dict(self) -> dict:
        return {"name": self.name, "size": self.size, "type": self.type}


@dataclass(frozen=True)
class ArchiveInventory:
    source: str
    members: tuple[InventoryMember, ...]

    def as_dict(self) -> dict:
        return {"source": self.source, "members": [m.as_dict() for m in self.members]}


@dataclass(frozen=True)
class File:
    name: str
    urls: tuple[str, ...] = ()                     # every location the resource gives, https first when it has one
    size: int | None = None
    checksums: Mapping[str, str] = field(default_factory=dict)   # algorithm -> hex digest
    media_type: str | None = None
    license: str | None = None
    verified: str | None = None
    inventory: ArchiveInventory | Literal["unknown"] | None = None

    def as_dict(self) -> dict:
        out: dict = {"name": self.name, "urls": list(self.urls)}
        if self.size is not None:
            out["size"] = self.size
        if self.checksums:
            out["checksums"] = dict(self.checksums)
        if self.media_type is not None:
            out["media_type"] = self.media_type
        if self.license is not None:
            out["license"] = self.license
        if self.verified is not None:
            out["verified"] = self.verified
        if self.inventory is not None:
            out["inventory"] = self.inventory if isinstance(self.inventory, str) else self.inventory.as_dict()
        return out


def select(files: list[File], globs: tuple[str, ...]) -> list[File]:
    """The files whose name matches any glob; every file when there is none. Case matters."""
    if not globs:
        return list(files)
    return [f for f in files if any(fnmatch.fnmatchcase(f.name, g) for g in globs)]


def http_url(file: File) -> str | None:
    """The HTTP(S) acquisition location: https before http; None when the file has neither."""
    for scheme in ("https://", "http://"):
        for url in file.urls:
            if url.startswith(scheme):
                return url
    return None
