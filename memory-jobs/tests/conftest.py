"""Make the memory-jobs package and shared schema importable in tests."""

import sys
from pathlib import Path

_JOBS_ROOT = Path(__file__).resolve().parents[1]
_REPO_ROOT = _JOBS_ROOT.parent
sys.path.insert(0, str(_REPO_ROOT / "packages" / "memory-storage-schema" / "src"))
sys.path.insert(0, str(_JOBS_ROOT))
