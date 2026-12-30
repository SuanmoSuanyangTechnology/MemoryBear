"""探针和 Worker 共用的默认路径，仅依赖标准库。"""

from pathlib import Path

WORKER_HEALTH_STATE_FILE = Path("/tmp/mem-knowledge-worker-health.json")
