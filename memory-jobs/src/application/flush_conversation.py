"""Fallback write sweep, ported from the API's ``flush_conversation``.

The API ran this as its ``app.tasks.flush_conversation`` beat task every minute.
That task found the conversations whose sliding window never filled (agent and
workflow only — API/MCP rows have no conversation), built the same three-message
window the sliding-window path uses, and pushed the graph write. This module is
the same policy, with one change: the publish goes through the dispatch
admission instead of the API's scheduler, and names the memory-jobs graph-write
task (``memory_jobs.write.graph``) so the same pipeline runs in this service.

The behaviour is kept verbatim, because the cursor is the only thing that keeps
two sweep runs from dispatching a message twice:

* candidates come from the ``pending_conversations`` set, falling back to a
  database scan when the set is missing or unreadable;
* a conversation whose ``conv_active:`` marker still exists is skipped;
* a group whose seq has no ``user + should_memorize`` row only advances the
  cursor, so an assistant-only tail cannot pin the conversation forever;
* a target group claims the cursor *before* publishing, and the whole group is
  dispatched (a collided seq gets a row suffix so each row becomes its own
  dialogue node);
* the pending marker is removed only after the cursor is verified complete
  (delete-then-verify, with a re-arm on a concurrent ingest).

A lost run is harmless: nothing is unmarked until the end, and the next sweep
re-enumerates the same conversations.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import Any

from task_bridge.mem_router import QueueName, TaskName

from src.application.ports.flush import (
    ConversationSweepState,
    FlushStore,
    GraphWriteRejected,
    GraphWriteSubmitter,
    WriteQps,
)

logger = logging.getLogger(__name__)

#: The worker the admitted unit keeps running on. Both values come from the
#: shared contract (``task_bridge.mem_router``), the same pairing the
#: memory-jobs worker registers and memory-profile publishes, so this producer
#: cannot drift from the graph worker on a rename.
GRAPH_WRITE_TASK = TaskName.WRITE_GRAPH.value
GRAPH_WRITE_QUEUE = QueueName.MEMORY_GRAPH.value

#: The flush path always records the API's historical source for these writes.
SOURCE_AGENT = "agent"

#: Same sliding window the API's dispatcher uses.
WINDOW_SIZE = 3

#: The flush path never forwarded a language and the API defaulted to ``zh``.
DEFAULT_LANGUAGE = "zh"


@dataclass(frozen=True, slots=True)
class FlushSweepReport:
    """What one sweep did; operational counters only."""

    candidates: int = 0
    conversations: int = 0
    dispatched: int = 0
    skipped_active: int = 0
    skipped_non_user: int = 0
    #: Activity-marker checks that raised; kept apart from ``skipped_active`` so
    #: a Redis outage is visible instead of looking like busy conversations.
    check_failed: int = 0
    #: Conversations that cannot make progress (no end user, no workspace
    #: config) and stay armed for a later sweep. Kept apart from ``conversations``
    #: so a permanently unroutable row is visible instead of counted as done.
    abandoned: int = 0
    #: Conversations stopped by an admission rejection (queue full or QPS).
    #: The pending marker stays, so the next sweep retries the unreached groups.
    rejected: int = 0
    failed: int = 0
    elapsed_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class _FlushOutcome:
    """One conversation's result, including why it stopped early."""

    dispatched: int = 0
    skipped_non_user: int = 0
    abandoned: bool = False
    rejected: bool = False


class FlushConversationsUseCase:
    """Enumerate idle conversations and admit every pending graph write."""

    def __init__(
        self,
        *,
        store: FlushStore,
        activity: ConversationSweepState,
        submitter: GraphWriteSubmitter,
        qps: WriteQps,
        priority: int,
    ) -> None:
        self._store = store
        self._activity = activity
        self._submitter = submitter
        self._qps = qps
        #: Broker priority of the admitted work unit (the application does not
        #: know the transport's numbering; the composition root supplies it).
        self._priority = int(priority)

    def execute(self) -> FlushSweepReport:
        started = time.monotonic()
        candidates = self._candidates()

        conversations = 0
        dispatched = 0
        skipped_active = 0
        skipped_non_user = 0
        check_failed = 0
        abandoned = 0
        rejected = 0
        failed = 0
        for conversation_id in candidates:
            try:
                active = self._activity.is_active(conversation_id)
            except Exception:  # noqa: BLE001 - a marker miss must not stop the sweep
                logger.warning(
                    "flush sweep: activity check failed conversation=%s",
                    conversation_id,
                    exc_info=True,
                )
                # API parity: an unreadable marker means "assume active" and
                # skip; counted apart so an outage is not mistaken for load.
                check_failed += 1
                continue
            if active:
                skipped_active += 1
                continue
            try:
                outcome = self._flush_conversation(conversation_id)
            except Exception:  # noqa: BLE001 - the next sweep re-enumerates
                failed += 1
                logger.error(
                    "flush sweep: conversation failed conversation=%s",
                    conversation_id,
                    exc_info=True,
                )
            else:
                dispatched += outcome.dispatched
                skipped_non_user += outcome.skipped_non_user
                if outcome.abandoned:
                    abandoned += 1
                elif outcome.rejected:
                    rejected += 1
                else:
                    conversations += 1

        report = FlushSweepReport(
            candidates=len(candidates),
            conversations=conversations,
            dispatched=dispatched,
            skipped_active=skipped_active,
            skipped_non_user=skipped_non_user,
            check_failed=check_failed,
            abandoned=abandoned,
            rejected=rejected,
            failed=failed,
            elapsed_seconds=time.monotonic() - started,
        )
        logger.info(
            "flush sweep completed candidates=%s conversations=%s dispatched=%s "
            "skipped_active=%s skipped_non_user=%s "
            "check_failed=%s abandoned=%s rejected=%s failed=%s elapsed=%.3fs",
            report.candidates,
            report.conversations,
            report.dispatched,
            report.skipped_active,
            report.skipped_non_user,
            report.check_failed,
            report.abandoned,
            report.rejected,
            report.failed,
            report.elapsed_seconds,
            extra={"event": "flush_sweep_completed"},
        )
        return report

    # ── candidates ───────────────────────────────────────────────────────

    def _candidates(self) -> list[str]:
        armed = self._activity.pending_candidates()
        if armed:
            logger.info("flush sweep: %s armed conversations", len(armed))
            return armed
        if armed is None:
            logger.warning("flush sweep: pending set unreadable; scanning the database")
        # Fallback only: the set is the normal path. This is a full group-by
        # over ``memory_messages``, exactly like the API's fallback, and a
        # successful run does not re-arm the conversations it found — the scan
        # repeats every sweep until an ingest arms one (or the set is usable
        # again). A paginated/incremental scan would be a separate change.
        candidates = self._store.candidate_conversation_ids()
        logger.info("flush sweep: %s candidates from the database scan", len(candidates))
        return candidates

    # ── one conversation ─────────────────────────────────────────────────

    def _flush_conversation(self, conversation_id: str) -> _FlushOutcome:
        """Flush one conversation and report why it may have stopped early."""

        state = self._store.conversation(conversation_id)
        if state is None:
            self._activity.unmark_pending(conversation_id)
            logger.warning(
                "flush sweep: conversation is gone; pending marker cleared conversation=%s",
                conversation_id,
            )
            return _FlushOutcome()
        if not state.end_user_id:
            # Not transiently blocked: a fallback-discovered candidate is not
            # re-armed (it would keep the pending set non-empty forever and
            # starve the fallback scan). A set-armed conversation already keeps
            # its marker, so a user that appears later is still retried.
            logger.info(
                "flush sweep: conversation has no end user conversation=%s",
                conversation_id,
            )
            return _FlushOutcome(abandoned=True)

        pending = self._store.pending_messages(conversation_id, state.write_cursor or 0)
        if not pending:
            self._safe_unmark(conversation_id)
            logger.info(
                "flush sweep: nothing pending conversation=%s", conversation_id
            )
            return _FlushOutcome()

        config_id = self._store.workspace_config_id(state.workspace_id)
        if not config_id:
            # Same policy as above: leave an already-armed marker alone, do not
            # add a fallback-only candidate to the set.
            logger.info(
                "flush sweep: no workspace memory config conversation=%s workspace=%s",
                conversation_id,
                state.workspace_id,
            )
            return _FlushOutcome(abandoned=True)

        tenant_id = self._store.end_user_tenant_id(state.end_user_id)

        dispatched = 0
        skipped_non_user = 0
        qps: float | None = None
        rejected = False
        for target_seq, group in _by_seq(pending):
            if not any(
                row["role"] == "user" and row["should_memorize"] for row in group
            ):
                # Nothing to dispatch (an assistant-only group): the cursor
                # still advances so the sweep moves past it.
                self._store.advance_write_cursor(conversation_id, target_seq)
                skipped_non_user += len(group)
                continue
            if qps is None:
                # Resolved once per conversation, and only when it has work:
                # the quota source may be a remote call. The API's
                # ``_resolve_qps`` catches a resolver failure the same way and
                # admits unthrottled; a quota read must never fail the write.
                try:
                    resolved = self._qps.write_qps(tenant_id)
                except Exception:  # noqa: BLE001 - API resolver fallback
                    logger.warning(
                        "flush sweep: quota resolution failed; admitting "
                        "unthrottled for this conversation conversation=%s tenant=%s",
                        conversation_id,
                        tenant_id,
                        exc_info=True,
                    )
                    # Cached for this conversation (and only this run) so a
                    # failing quota source is not called once per seq group;
                    # the next sweep resolves it again.
                    qps = 0.0
                else:
                    # The port promises a float; treat a contract violation as
                    # "unlimited" rather than handing None to the admission
                    # serializer.
                    qps = resolved if resolved is not None else 0.0
            try:
                dispatched += self._dispatch_seq_group(
                    conversation_id=conversation_id,
                    target_seq=target_seq,
                    end_user_id=state.end_user_id,
                    config_id=config_id,
                    workspace_id=state.workspace_id,
                    qps=qps,
                )
            except GraphWriteRejected as exc:
                # Expected under load. Stop this conversation and leave the
                # marker armed; the next sweep retries the groups this run did
                # not reach. When nothing was admitted for this group, its claim
                # was released above, so the group is retried too; a partially
                # admitted group keeps the claim and logs its undelivered rows.
                rejected = True
                self._activity.mark_pending(conversation_id)
                logger.warning(
                    "flush sweep: admission rejected; conversation left armed "
                    "conversation=%s seq=%s reason=%s",
                    conversation_id,
                    target_seq,
                    exc,
                )
                break

        if not rejected:
            self._safe_unmark(conversation_id)
        logger.info(
            "flush sweep: conversation dispatched=%s total_pending=%s "
            "skipped_non_user=%s rejected=%s conversation=%s",
            dispatched,
            len(pending),
            skipped_non_user,
            rejected,
            conversation_id,
            extra={"event": "flush_conversation_completed"},
        )
        return _FlushOutcome(
            dispatched=dispatched,
            skipped_non_user=skipped_non_user,
            rejected=rejected,
        )

    def _dispatch_seq_group(
        self,
        *,
        conversation_id: str,
        target_seq: int,
        end_user_id: str,
        config_id: str,
        workspace_id: str,
        qps: float,
    ) -> int:
        group = self._store.seq_group(conversation_id, target_seq)
        if not group:
            return 0
        if not any(row["role"] == "user" and row["should_memorize"] for row in group):
            # The outer scan saw a target row, but the re-read does not (a
            # concurrent rewrite/delete). Advance the cursor like the outer
            # assistant-only branch does, so this seq cannot pin the sweep.
            self._store.advance_write_cursor(conversation_id, target_seq)
            logger.info(
                "flush sweep: group lost its target row on re-read; cursor "
                "advanced conversation=%s seq=%s",
                conversation_id,
                target_seq,
            )
            return 0

        # Claim first: the cursor is what keeps a concurrent sweep or a late
        # ingest from dispatching this group twice. Re-ordering would admit the
        # same group from two sweeps, which is worse than a retry. The claim
        # returns the exact cursor it replaced (read under the same row lock),
        # so a failure before the first row is admitted can safely release it;
        # only a partially admitted group (or a process crash) keeps the loss.
        previous_cursor = self._store.claim_write_cursor(conversation_id, target_seq)
        if previous_cursor is None:
            logger.info(
                "flush sweep: cursor already at or beyond seq conversation=%s seq=%s",
                conversation_id,
                target_seq,
            )
            return 0

        try:
            window_before = self._store.context_before(
                conversation_id, target_seq, WINDOW_SIZE
            )
            window_after = self._store.context_after(
                conversation_id, target_seq, WINDOW_SIZE
            )
        except Exception:
            # Nothing was published yet: the claim can be released safely.
            released = self._release_claim(
                conversation_id, target_seq, previous_cursor, set()
            )
            logger.error(
                "flush sweep: context build failed; retryable=%s conversation=%s "
                "seq=%s",
                released,
                conversation_id,
                target_seq,
                exc_info=True,
            )
            raise

        dispatched = 0
        delivered: set[str] = set()
        first_user_row = True
        try:
            for row_index, row in enumerate(group):
                if row["role"] != "user" or not row["should_memorize"]:
                    continue

                payload = dict(row)
                if first_user_row:
                    first_user_row = False
                else:
                    # Collided seq: give every extra user row its own dialogue
                    # node instead of letting the canonical id overwrite the
                    # first one.
                    payload["_dialogue_suffix"] = (
                        "m" + str(payload["memory_message_id"]).replace("-", "")[:16]
                    )

                params: dict[str, Any] = {
                    "end_user_id": end_user_id,
                    "target_message": payload,
                    "context_before": [*window_before, *group[:row_index]],
                    # API parity: only earlier rows of a collided group join
                    # context_before; rows after the target (same seq) are not
                    # appended, exactly like the API's dispatch_single_message.
                    "context_after": list(window_after),
                    "config_id": config_id,
                    "workspace_id": workspace_id,
                    "conversation_id": conversation_id,
                    "message_seq": target_seq,
                    "language": DEFAULT_LANGUAGE,
                    "dispatch_at": datetime.now(UTC).isoformat(),
                    "skip_cursor_advance": False,
                    # The API's ``push_write_task`` let the row's own source win
                    # over the caller's default, so a workflow row stays workflow.
                    "source": str(payload.get("source") or SOURCE_AGENT),
                }
                self._submitter.submit(
                    GRAPH_WRITE_TASK,
                    user_id=end_user_id,
                    params=params,
                    queue=GRAPH_WRITE_QUEUE,
                    priority=self._priority,
                    qps=qps,
                )
                delivered.add(str(payload["memory_message_id"]))
                dispatched += 1
        except GraphWriteRejected as exc:
            # Expected gate: the caller stops the conversation and keeps the
            # marker armed for the next sweep. Release the claim only when the
            # result is definitive (the gate refused it) and no row was
            # admitted; an ambiguous transport result may have queued the group
            # and must keep the claim to avoid a double dispatch.
            released = self._release_claim(
                conversation_id,
                target_seq,
                previous_cursor,
                delivered,
                definitive=exc.definitive,
            )
            logger.warning(
                "flush sweep: admission rejected; retryable=%s definitive=%s "
                "conversation=%s seq=%s undelivered=%s",
                released,
                exc.definitive,
                conversation_id,
                target_seq,
                _undelivered_ids(group, delivered),
            )
            raise
        except Exception:
            # A submit failure is ambiguous: the broker may have accepted the
            # message before the reply was lost, so keep the claim. Only a
            # definitive rejection (or a context failure above) may release it.
            logger.error(
                "flush sweep: dispatch failed; retryable=False conversation=%s "
                "seq=%s undelivered=%s",
                conversation_id,
                target_seq,
                _undelivered_ids(group, delivered),
                exc_info=True,
            )
            raise
        return dispatched

    def _release_claim(
        self,
        conversation_id: str,
        target_seq: int,
        previous_cursor: int,
        delivered: set[str],
        *,
        definitive: bool = True,
    ) -> bool:
        """Undo the cursor claim when the group admitted nothing.

        A partial group keeps its claim: moving the cursor back would dispatch
        the rows that already went out a second time. An ambiguous admission
        result also keeps it: the message may already be queued.
        """

        if delivered or not definitive:
            return False
        try:
            return self._store.release_write_cursor(
                conversation_id, target_seq, previous_cursor
            )
        except Exception:  # noqa: BLE001 - the recorded claim stays; log and move on
            logger.error(
                "flush sweep: failed to release the cursor claim conversation=%s seq=%s",
                conversation_id,
                target_seq,
                exc_info=True,
            )
            return False

    # ── pending marker ───────────────────────────────────────────────────

    def _safe_unmark(self, conversation_id: str) -> None:
        """Drop the marker, then re-arm it if a concurrent ingest landed."""

        self._activity.unmark_pending(conversation_id)
        try:
            complete = self._store.cursor_complete(conversation_id)
        except Exception:  # noqa: BLE001 - never drop work on a failed verify
            logger.warning(
                "flush sweep: cursor verify failed; re-arming conversation=%s",
                conversation_id,
                exc_info=True,
            )
            self._activity.mark_pending(conversation_id)
            return
        if not complete:
            self._activity.mark_pending(conversation_id)
            logger.info(
                "flush sweep: concurrent ingest detected; marker re-armed conversation=%s",
                conversation_id,
            )


def _by_seq(
    rows: list[dict[str, Any]],
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """Group seq-ordered rows by ``message_seq`` (dirty history may collide)."""

    for seq, group in groupby(rows, key=lambda row: int(row["message_seq"])):
        yield int(seq), list(group)


def _undelivered_ids(
    group: list[dict[str, Any]], delivered: set[str]
) -> list[str]:
    """Memory-message ids of the group's user rows that were not admitted."""

    return [
        str(row["memory_message_id"])
        for row in group
        if row["role"] == "user"
        and row["should_memorize"]
        and str(row["memory_message_id"]) not in delivered
    ]


__all__ = [
    "DEFAULT_LANGUAGE",
    "GRAPH_WRITE_QUEUE",
    "GRAPH_WRITE_TASK",
    "FlushConversationsUseCase",
    "FlushSweepReport",
    "SOURCE_AGENT",
    "WINDOW_SIZE",
]