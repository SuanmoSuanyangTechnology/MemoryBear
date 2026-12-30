"""Dispatch from a resumable scan and extract one user's personality."""

import logging
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from src.application.ai_personality.extraction import (
    build_atomic_evidence,
    build_evidence_fingerprint,
    extract_ai_personality,
)
from src.application.ports.ai_personality import (
    Candidate,
    PersonalityConfig,
    PersonalityEnterprise,
    PersonalityModel,
    ScanCursor,
    SourceChanged,
    StaleBatch,
)
from src.application.ports.shared.chat_model_factory import ChatModelFactory
from src.application.ports.shared.prompts import PromptCatalog
from src.application.ports.shared.publishing import UnitPublisher
from src.application.ports.shared.reservation import Reservation
from src.application.shared.background import BackgroundWorkResult, release_reservation
from src.domain.shared.clock import to_iso_z
from src.domain.shared.ids import ModelConfigId, TenantId

logger = logging.getLogger(__name__)
_SCAN_BUDGET = 480
_PAGE_SIZE = 500


class PersonalityUseCases:
    def __init__(
        self,
        *,
        enterprise: PersonalityEnterprise,
        config: PersonalityConfig,
        cursor: ScanCursor,
        inflight: Reservation,
        running: Reservation,
        publisher: UnitPublisher,
        models: ChatModelFactory,
        prompts: PromptCatalog,
    ) -> None:
        self._enterprise = enterprise
        self._config = config
        self._cursor = cursor
        self._inflight = inflight
        self._running = running
        self._publisher = publisher
        self._models = models
        self._prompts = prompts

    def _configuration(self, workspace: str) -> tuple[str, PersonalityModel | None]:
        try:
            model = self._config.load(workspace)
        except ValueError as exc:
            logger.warning("AI 人格配置不可用 workspace=%s: %s", workspace, exc)
            return "no_config", None
        return ("enabled", model) if model else ("disabled", None)

    def scan(self) -> BackgroundWorkResult:
        started = time.monotonic()
        counts = dict(
            candidates=0, dispatched=0, skip_inflight=0, skip_disabled=0, skip_no_config=0, failed=0
        )
        workspaces: dict[str, str] = {}
        after_id = self._cursor.read()

        def report(status: str) -> BackgroundWorkResult:
            return BackgroundWorkResult(
                status, {**counts, "elapsed_time": time.monotonic() - started}
            )

        while time.monotonic() - started < _SCAN_BUDGET:
            page = self._enterprise.candidates(after_id, _PAGE_SIZE)
            counts["candidates"] += len(page.items)
            last_processed = after_id
            for candidate in page.items:
                if time.monotonic() - started >= _SCAN_BUDGET:
                    if last_processed is not None:
                        self._cursor.save(last_processed)
                    return report("PARTIAL")
                workspace = candidate.workspace_id
                if workspace not in workspaces:
                    workspaces[workspace] = self._configuration(workspace)[0]
                status = workspaces[workspace]
                key = self._dispatch(candidate) if status == "enabled" else f"skip_{status}"
                counts[key] += 1
                last_processed = candidate.end_user_id
            # An empty filtered page can still have a continuation cursor.
            after_id = page.next_after_id
            self._cursor.save(after_id)
            if after_id is None:
                return report("SUCCESS")
        return report("PARTIAL")

    def _dispatch(self, candidate: Candidate) -> str:
        token = uuid4().hex
        user = candidate.end_user_id
        if not self._inflight.reserve(user, token):
            return "skip_inflight"
        try:
            self._publisher.publish_ai_personality(
                end_user_id=user,
                workspace_id=candidate.workspace_id,
                expected_source_version=candidate.source_version,
                lock_token=token,
            )
        except Exception:
            self._inflight.release(user, token)
            logger.exception("AI 人格派发失败 user=%s", user)
            return "failed"
        return "dispatched"

    def extract(
        self, user: str, workspace: str, version: str | None, token: str, task_id: str
    ) -> BackgroundWorkResult:
        started = time.monotonic()
        # The dispatch key can expire while queued. Start with an independent running key.
        if not self._running.reserve(user, token):
            if version is not None:
                self._inflight.release(user, token)
            return BackgroundWorkResult("skipped_inflight", {"entry_count": 0})
        try:
            result = self._evaluate(user, workspace, version)
        except SourceChanged:
            result = BackgroundWorkResult("skipped_source_changed", {"entry_count": 0})
        except StaleBatch:
            result = BackgroundWorkResult("skipped_stale_batch", {"entry_count": 0})
        finally:
            release_reservation(self._running, user, token)
            if version is not None:
                release_reservation(self._inflight, user, token)
        return BackgroundWorkResult(
            result.status,
            {
                **result.details,
                "elapsed_time": time.monotonic() - started,
                "task_id": task_id,
                "end_user_id": user,
            },
        )

    def _evaluate(self, user: str, workspace: str, version: str | None) -> BackgroundWorkResult:
        status, model = self._configuration(workspace)
        if model is None:
            return BackgroundWorkResult(f"skipped_{status}", {"entry_count": 0})
        snapshot = self._enterprise.evidence(user, workspace, version)
        if (
            snapshot.end_user_id != user
            or snapshot.workspace_id != workspace
            or (version is not None and version != snapshot.source_version)
        ):
            raise RuntimeError("Enterprise evidence snapshot identity or source version mismatch")
        evidence = build_atomic_evidence(
            snapshot.metadata, [p.model_dump() for p in snapshot.preferences]
        )
        fingerprint = build_evidence_fingerprint(evidence)
        generated = datetime.now(UTC)
        batch_id = str(uuid4())
        entries = []
        outcome = "skipped_empty"
        if evidence:
            # Configuration may change while reading evidence.
            status, model = self._configuration(workspace)
            if model is None:
                return BackgroundWorkResult(f"skipped_{status}", {"entry_count": 0})
            client = self._models.chat_model(
                ModelConfigId(model.model_id),
                TenantId(model.tenant_id),
                timeout_seconds=120,
            )
            entries = extract_ai_personality(client, self._prompts, evidence)
            outcome = "published" if entries else "skipped_no_grounded_entries"
        expires_at = to_iso_z(generated + timedelta(days=1)) if entries else None
        self._enterprise.publish(
            {
                "batch_id": batch_id,
                "end_user_id": user,
                "workspace_id": workspace,
                "source_version": snapshot.source_version,
                "source_fingerprint": fingerprint,
                "generated_at": to_iso_z(generated),
                "expires_at": expires_at,
                "outcome": outcome,
                "entries": entries,
            },
            allow_repeat=version is None,
        )
        if not entries:
            return BackgroundWorkResult(outcome, {"entry_count": 0, "batch_id": batch_id})
        return BackgroundWorkResult(
            "success",
            {
                "batch_id": batch_id,
                "source_fingerprint": fingerprint,
                "entry_count": len(entries),
                "dimension_counts": dict(Counter(item["dimension"] for item in entries)),
                "expires_at": expires_at,
            },
        )
