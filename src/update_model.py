"""应用更新使用包管理器的真实标识，显示名称来自目录。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from release_updates import Release


@dataclass(frozen=True, order=True)
class UpdateTarget:
    source: str
    package: str
    scope: str = ""


@dataclass(frozen=True)
class Update:
    target: UpdateTarget
    current: str
    available: str
    size: int | None = None
    reference: str = ""
    version_id: str = ""
    blocked: str = ""
    security: bool = False
    origin: str = ""
    external: Release | None = None
