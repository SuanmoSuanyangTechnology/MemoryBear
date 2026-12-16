"""Inbound jobs: one handler per task contract.

A handler is the application's side of a worker task — payload validation, the
use case call, the result object and the failure policy. It knows nothing about
the executor: no Celery import, no ``self.request``, no time limits, and no
decision about the keys a caller sees. The executor adapters under
``src/interfaces/`` own the job registry, the attempt token, the transport
policy and the response serialization, so another executor reuses these handlers
as-is.

Adding a job means a handler module here plus one entry in
``src/interfaces/tasks/registry.py``.
"""

from src.application.jobs.admission_dispatch import DispatchAdmissionJob
from src.application.jobs.admission_recover import RecoverAdmissionsJob
from src.application.jobs.fast_write import FastWriteJob
from src.application.jobs.flush_conversation import FlushConversationJob
from src.application.jobs.health_ping import PingJob
from src.application.jobs.interest_generate import GenerateInterestDistributionJob
from src.application.jobs.interest_prewarm import PrewarmInterestDistributionsJob
from src.application.jobs.metadata_migration import DoMetadataMigrationJob, ScanMetadataMigrationJob
from src.application.jobs.outbox_cleanup import OutboxCleanupJob
from src.application.jobs.outbox_projection import OutboxProjectionJob
from src.application.jobs.profile_cache_generate import GenerateProfileCacheJob
from src.application.jobs.profile_cache_generate_workspace import (
    FanOutWorkspaceJob,
)
from src.application.jobs.profile_cache_scan import ScanProfileCachesJob
from src.application.jobs.rag_write import RagWriteJob
from src.application.jobs.write_graph import WriteGraphJob

__all__ = [
    "DispatchAdmissionJob",
    "FanOutWorkspaceJob",
    "FastWriteJob",
    "FlushConversationJob",
    "GenerateInterestDistributionJob",
    "GenerateProfileCacheJob",
    "OutboxCleanupJob",
    "OutboxProjectionJob",
    "PingJob",
    "PrewarmInterestDistributionsJob",
    "RagWriteJob",
    "RecoverAdmissionsJob",
    "ScanProfileCachesJob",
    "DoMetadataMigrationJob",
    "ScanMetadataMigrationJob",
    "WriteGraphJob",
]
