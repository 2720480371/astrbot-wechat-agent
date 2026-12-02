"""E2E test package for AstrBot WeChat Agent & ApiOps Upgrade.

Ensures ``astrbot/`` (REPO_ROOT) sits at ``sys.path[0]`` so ``astrbot/native_data``
is never shadowed by the parent workspace's empty ``../native_data`` folder.
Performs zero global ``sys.modules`` mutations on import.
"""

from __future__ import annotations

from pathlib import Path
import sys

REPO_ROOT: Path = Path(__file__).resolve().parents[1]

_repo_root_str = str(REPO_ROOT)
if sys.path[0:1] != [_repo_root_str]:
    if _repo_root_str in sys.path:
        sys.path.remove(_repo_root_str)
    sys.path.insert(0, _repo_root_str)

__all__ = ["REPO_ROOT"]
