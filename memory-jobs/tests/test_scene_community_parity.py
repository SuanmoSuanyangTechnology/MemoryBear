"""SceneCommunity migration differential tests (Python 3.12, no live services).

Run from memory-jobs: python -B tests/test_scene_community_parity.py
Optional baseline: SCENE_COMMUNITY_BASE_ROOT=/path/to/MemoryBear-develop

Reads actual baseline service, schemas, resources and task bodies. AST isolation
removes API imports and Celery decorators ONLY; business function bodies stay
unchanged. Both sides receive independent copies of identical fixtures, fixed
clock/UUIDs and deterministic LLM responses. Compares responses, exception types,
model prompts, embeddings, graph-write payloads and task/display side effects.

Does NOT prove database transaction rollback, Redis mutual exclusion, actual
broker delivery, live model quality or ES convergence. Celery task names, queues,
retry/time-limit policy are intentionally outside this business parity contract.
Missing baseline is an ERROR, never a skipped/passing comparison.
"""

# ruff: noqa: E402
from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import logging
import os
import sys
import time
import types
import unittest
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get("SCENE_COMMUNITY_BASE_ROOT", ROOT.parent.parent / "MemoryBear-develop"))
sys.path[:0] = [str(ROOT), str(ROOT.parent / "packages/task-bridge-sdk/src")]

from billiard.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from src.application.ports.scene_community import (
    OutboxEnqueueError,
    OutboxOperation,
    SceneCommunityConfig,
    SceneMutationIdentity,
    SceneNodeLabel,
    SceneStorageOutboxError,
)
from src.application.scene_community import incremental as migrated
from src.application.scene_community.run import RunSceneCommunityIncrementalUseCase
from src.application.scene_community.scan import ScanSceneCommunityPendingUseCase
from src.infrastructure.prompts.scene_community_resources import FrozenSceneCommunityResources
from src.models import EndUser

USER = str(uuid.UUID(int=1))
OTHER = str(uuid.UUID(int=2))
NOW = datetime(2026, 1, 1, tzinfo=UTC)
BOUNDARIES = tuple(migrated._BOUNDARY_FIELDS)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is not None else NOW.replace(tzinfo=None)


class IsolateAPI(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        if node.module and node.module.split(".")[0] == "app":
            return None
        return node


def load_reference(relative, name, injected=None, selected=None):
    path = BASE / relative
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    if selected is not None:
        tree.body = [node for node in tree.body if getattr(node, "name", None) in selected]
        if {node.name for node in tree.body} != set(selected):
            raise RuntimeError(f"Missing reference definitions in {path}")
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node.decorator_list = []
    tree = ast.fix_missing_locations(IsolateAPI().visit(tree))
    module = types.ModuleType(name)
    module.__file__ = str(path)
    module.__dict__.update(injected or {})
    sys.modules[name] = module
    exec(compile(tree, str(path), "exec"), module.__dict__)
    return module


def references():
    schemas = load_reference("api/app/schemas/scene_community_schema.py", "parity_old_schemas")
    nodes = load_reference(
        "api/app/core/memory/models/graph_models.py",
        "parity_old_nodes",
        dict(BaseModel=BaseModel, Field=Field, datetime=datetime, List=list, Literal=Literal),
        {"SceneCommunityNode", "SceneSummaryNode"},
    )
    resources = load_reference(
        "api/app/core/memory/scene/scene_community_resources.py", "parity_old_resources"
    )
    injected = {
        key: getattr(schemas, key)
        for key in (
            "SceneOntologyRouteOutput",
            "CommunityJudgeOutput",
            "CommunityBoundarySummaryOutput",
        )
    }
    injected.update(
        {key: getattr(nodes, key) for key in ("SceneCommunityNode", "SceneSummaryNode")}
    )
    injected.update(
        {
            key: getattr(resources, key)
            for key in (
                "SceneCommunityOntology",
                "load_scene_community_ontology",
                "load_scene_community_prompt",
            )
        }
    )
    injected.update(
        SceneStorageOutboxError=SceneStorageOutboxError, OutboxOperation=OutboxOperation
    )
    service = load_reference(
        "api/app/core/memory/scene/scene_community_service.py", "parity_old_service", injected
    )
    return service, resources


OLD, OLD_RESOURCES = references()


def scene(index):
    return dict(
        id=f"scene-{index:03}",
        end_user_id=USER,
        content=f"summary-{index}",
        topic_scope="scope",
        summary_embedding=[1.0, 0.0],
        source_message_ids=[f"message-{index}"],
        start_message_id=f"message-{index}",
        end_message_id=f"message-{index}",
        started_at=NOW,
        ended_at=NOW,
        turn_count=2,
        close_reason="idle_timeout",
        community_eligibility="ELIGIBLE",
        community_status="INACTIVE",
        created_at=NOW,
        updated_at=NOW,
    )


def community(stable=False, ident="existing"):
    result = dict(
        id=ident,
        end_user_id=USER,
        category_l1="other",
        topic_name="original name",
        topic_scope="original scope",
        summary="original summary",
        summary_embedding=[1.0, 0.0],
        member_count=1,
        started_at=NOW,
        ended_at=NOW,
        created_at=NOW,
        updated_at=NOW,
        _similarity=1.0,
    )
    result.update({key: f"original {key}" if stable else None for key in BOUNDARIES})
    return result


class AwaitableAdapter:
    def __init__(self, target):
        self.target = target

    def __getattr__(self, name):
        async def invoke(*args, **kwargs):
            return getattr(self.target, name)(*args, **kwargs)

        return invoke


class Store:
    def __init__(self, rows, candidates, failure):
        self.rows = copy.deepcopy(rows)
        self.candidates = copy.deepcopy(candidates)
        self.failure = failure
        self.calls = []
        self.commits = []

    def load_inactive_batch(self, user, size):
        self.calls.append(("batch", user, size))
        return copy.deepcopy(self.rows[:size])

    def load_candidate_communities(self, **kwargs):
        self.calls.append(("candidates", copy.deepcopy(kwargs)))
        return copy.deepcopy(self.candidates)

    def load_community_members(self, user, ids):
        self.calls.append(("members", user, list(ids)))
        return {ident: [scene(999)] for ident in ids}

    def commit_batch(self, **payload):
        self.commits.append(copy.deepcopy(payload))
        if self.failure == "graph":
            raise RuntimeError("graph write failed")
        assigned = {a["scene_summary_id"] for a in payload["assignments"]}
        self.rows = [s for s in self.rows if s["id"] not in assigned]
        if self.failure == "outbox":
            affected = [
                SceneMutationIdentity(SceneNodeLabel.SCENE_COMMUNITY, "element", "community")
            ]
            raise SceneStorageOutboxError(
                OutboxEnqueueError([uuid.UUID(int=500)], "PG failed"), affected
            )

    def count_inactive(self, user):
        self.calls.append(("count", user))
        if self.failure == "count":
            raise RuntimeError("count failed")
        return len(self.rows)


class Models:
    def __init__(self, mode):
        self.mode = mode
        self.prompts = []
        self.embeddings = []

    def chat_model(self, *_args):
        return self

    def validate_models(self, *_args):
        pass

    def call_structured(self, prompt, schema, **kwargs):
        self.prompts.append((prompt, schema.__name__, kwargs))
        if self.mode == "llm_failure":
            raise RuntimeError("model unavailable")
        payload = json.loads(prompt.split("<request_payload>")[-1].split("</request_payload>")[0])
        common = dict(short_reason="fixture", confidence="HIGH")
        if schema.__name__ == "SceneOntologyRouteOutput":
            if self.mode == "invalid_category":
                return dict(category_l1="invalid", reason_code="CLEAR_MAIN_CATEGORY", **common)
            return dict(category_l1="other", reason_code="ROUTED_TO_OTHER", **common)
        if schema.__name__ == "CommunityJudgeOutput":
            if self.mode == "create_new":
                return dict(
                    decision="CREATE_NEW",
                    target_community_id=None,
                    reason_code="NO_MATCHING_INSTANCE",
                    **common,
                )
            target = (
                "outside"
                if self.mode == "invalid_target"
                else payload["existing_communities"][0]["id"]
            )
            return dict(
                decision="ASSIGN_EXISTING",
                target_community_id=target,
                reason_code="SAME_BOUNDED_INSTANCE",
                **common,
            )
        establish = payload["operation_mode"] == "ESTABLISH_BOUNDARY"
        fields = {
            key: f"new {key}" if establish else None
            for key in ("topic_name", "topic_scope", *BOUNDARIES)
        }
        if self.mode == "incomplete_boundary":
            fields[BOUNDARIES[0]] = None
        if self.mode == "rewrite_boundary":
            fields["topic_name"] = "illegal rewrite"
        return dict(summary="refreshed summary", **fields, **common)

    def embed_texts(self, _model, _tenant, texts):
        self.embeddings.append(list(texts))
        if self.mode == "embedding_failure":
            raise RuntimeError("embedding unavailable")
        return [] if self.mode == "empty_embedding" else [[0.0, 1.0]]

    async def aembed_documents(self, texts):
        return self.embed_texts(None, None, texts)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.replays = []

    def emit(self, record):
        message = record.getMessage()
        if "replay_events=" in message:
            self.replays.append(json.loads(message.split("replay_events=")[1]))


def exercise(
    old,
    *,
    total=2,
    batch=2,
    trigger="threshold",
    candidates=(),
    mode="assign",
    failure=None,
    rounds=1,
    missing_scope=False,
    task=False,
    inactive=False,
    display_failure=False,
    publish_failure=False,
    compare_all=False,
    limit=3,
):
    rows = [scene(i) for i in range(total)]
    if missing_scope:
        rows[0]["topic_scope"] = None
    store, models = Store(rows, candidates, failure), Models(mode)
    config = SceneCommunityConfig(
        uuid.UUID(int=3),
        uuid.UUID(int=4),
        uuid.UUID(int=5),
        uuid.UUID(int=6),
        batch,
        limit,
        compare_all,
    )
    module = OLD if old else migrated
    log = Capture()
    module.logger.addHandler(log)
    effects = []
    lock = Mock()

    def publish(user, trigger="threshold"):
        effects.append(("publish", user, trigger))
        if publish_failure:
            raise RuntimeError("publish failed")
        return "next-task"

    def display(user, result):
        effects.append(("display", user, copy.deepcopy(result)))
        if display_failure:
            raise RuntimeError("display failed")

    def service(**_kwargs):
        if old:
            return OLD.SceneCommunityIncrementalService(
                writer=AwaitableAdapter(store),
                memory_config=config,
                llm=AwaitableAdapter(models),
                embedder=models,
                ontology=OLD_RESOURCES.load_scene_community_ontology(),
            )
        return migrated.SceneCommunityIncrementalService(
            writer=store,
            memory_config=config,
            models=models,
            resources=FrozenSceneCommunityResources(),
        )

    if task and old:
        db = Mock()
        db.execute.return_value.scalar_one_or_none.return_value = (
            None if inactive else uuid.UUID(int=7)
        )

        @contextmanager
        def db_context():
            yield db

        async def save_event(*, end_user_id, result):
            display(end_user_id, result)

        client = types.SimpleNamespace(create=None, close=None)

        async def create():
            return client

        async def close():
            pass

        client.create, client.close = create, close
        config_service = Mock()
        config_service.get_workspace_active_config_id.return_value = config.config_id
        config_service.load_memory_config.return_value = config
        env = dict(
            time=time,
            uuid=uuid,
            logger=logging.getLogger("parity_old_task"),
            select=select,
            EndUser=EndUser,
            SoftTimeLimitExceeded=SoftTimeLimitExceeded,
            get_db_context=db_context,
            MemoryConfigService=lambda db: config_service,
            set_asyncio_event_loop=asyncio.new_event_loop,
            _shutdown_loop_gracefully=lambda loop: loop.close(),
            get_thread_safe_sync_redis=lambda: None,
            _acquire_community_clustering_lock=lambda user, **kw: (user, lock),
            Neo4jClient=client,
            SceneStorage=lambda client: None,
            SceneCommunityIncrementalService=service,
            MemoryEngineDisplayService=types.SimpleNamespace(
                save_scene_reconstruction_event=save_event
            ),
        )
        task_module = load_reference(
            "api/app/tasks.py", "parity_old_task", env, {"run_scene_community_incremental"}
        )
        task_module.run_scene_community_incremental.apply_async = lambda **kw: (
            types.SimpleNamespace(id=publish(kw["kwargs"]["end_user_id"]))
        )

        def execute():
            return task_module.run_scene_community_incremental(Mock(), USER, trigger)
    elif task:
        configuration = Mock()
        configuration.resolve_owner.return_value = USER
        configuration.load.return_value = None if inactive else config
        locks = Mock()
        locks.user_write.return_value = lock
        publisher, sink = Mock(), Mock()
        publisher.publish_scene_community.side_effect = lambda **kw: publish(
            kw["end_user_id"], kw["trigger"]
        )
        sink.save.side_effect = display
        use_case = RunSceneCommunityIncrementalUseCase(
            configuration=configuration,
            locks=locks,
            storage=store,
            models=models,
            resources=FrozenSceneCommunityResources(),
            display=sink,
            publisher=publisher,
        )

        def execute():
            return use_case.execute(USER, trigger=trigger).data
    else:

        def execute():
            return (
                asyncio.run(service().run(USER, trigger=trigger))
                if old
                else service().run(USER, trigger=trigger)
            )

    results, error = [], None
    identifiers = iter(uuid.UUID(int=1000 + i) for i in range(100))
    try:
        with (
            patch.object(module, "datetime", FixedClock),
            patch.object(module, "uuid4", lambda: next(identifiers)),
        ):
            for _ in range(rounds):
                results.append(execute())
    except Exception as exc:
        error = (
            type(exc).__name__,
            exc.errors(include_url=False) if isinstance(exc, ValidationError) else str(exc),
        )
    finally:
        module.logger.removeHandler(log)
    return dict(
        results=results,
        error=error,
        reads=store.calls,
        commits=store.commits,
        remaining=store.rows,
        prompts=models.prompts,
        embeddings=models.embeddings,
        effects=effects,
        releases=lock.release.call_count,
        replay_events=log.replays,
    )


class MigrationParityTests(unittest.TestCase):
    def compare(self, **kwargs):
        before, after = exercise(True, **kwargs), exercise(False, **kwargs)
        self.assertEqual(before, after)
        return after

    def test_trigger_boundaries(self):
        for total, trigger, processed, dispatch in [
            (0, "threshold", 0, False),
            (19, "threshold", 0, False),
            (20, "threshold", 20, False),
            (25, "threshold", 20, False),
            (45, "threshold", 20, True),
            (0, "scheduled", 0, False),
            (5, "scheduled", 5, False),
            (45, "scheduled", 20, False),
        ]:
            with self.subTest(total=total, trigger=trigger):
                output = self.compare(total=total, batch=20, trigger=trigger)
                self.assertIsNone(output["error"])
                result = output["results"][0]
                self.assertEqual(result.get("processed", 0), processed)
                self.assertEqual(result["dispatch_next"], dispatch)
                self.assertEqual(len(output["commits"]), int(processed > 0))

    def test_continuations_process_45_as_20_20_then_skip_5(self):
        output = self.compare(total=45, batch=20, rounds=3)
        self.assertEqual([r.get("processed", 0) for r in output["results"]], [20, 20, 0])
        self.assertEqual(len(output["remaining"]), 5)

    def test_single_member_reuses_summary_and_embedding(self):
        output = self.compare(total=1, batch=1)
        node = output["commits"][0]["communities"][0]
        self.assertEqual((node["summary"], node["summary_embedding"]), ("summary-0", [1.0, 0.0]))
        self.assertEqual(output["embeddings"], [])

    def test_reuses_community_planned_in_same_batch(self):
        output = self.compare()
        result = output["results"][0]
        self.assertEqual(
            (result["new_community_count"], result["boundary_established_count"]), (1, 1)
        )
        self.assertEqual(output["commits"][0]["communities"][0]["member_count"], 2)

    def test_existing_community_establishes_boundary(self):
        output = self.compare(total=1, batch=1, candidates=[community()])
        result = output["results"][0]
        self.assertEqual(
            (result["existing_community_update_count"], result["boundary_established_count"]),
            (1, 1),
        )

    def test_existing_stable_boundary_is_preserved(self):
        original = community(stable=True)
        output = self.compare(total=1, batch=1, candidates=[original])
        node = output["commits"][0]["communities"][0]
        for key in ("topic_name", "topic_scope", *BOUNDARIES):
            self.assertEqual(node[key], original[key])
        self.assertEqual(node["summary"], "refreshed summary")

    def test_model_can_choose_new_community(self):
        output = self.compare(mode="create_new")
        self.assertEqual(output["results"][0]["new_community_count"], 2)

    def test_candidate_limits_and_compare_all(self):
        candidates = [community(ident=f"c-{i}") for i in range(5)]
        for compare_all, count in [(False, 2), (True, 5)]:
            with self.subTest(compare_all=compare_all):
                output = self.compare(
                    total=1, batch=1, candidates=candidates, limit=2, compare_all=compare_all
                )
                prompt = next(
                    p for p, name, _ in output["prompts"] if name == "CommunityJudgeOutput"
                )
                payload = json.loads(
                    prompt.split("<request_payload>")[-1].split("</request_payload>")[0]
                )
                self.assertEqual(len(payload["existing_communities"]), count)

    def test_invalid_model_outputs_fail_before_commit(self):
        for mode, candidates in [
            ("invalid_category", []),
            ("invalid_target", []),
            ("incomplete_boundary", []),
            ("rewrite_boundary", [community(True)]),
            ("llm_failure", []),
            ("embedding_failure", []),
            ("empty_embedding", []),
        ]:
            with self.subTest(mode=mode):
                output = self.compare(mode=mode, candidates=candidates)
                self.assertEqual(output["error"][0], "RuntimeError")
                self.assertEqual(output["commits"], [])

    def test_missing_scope_fails_before_models(self):
        output = self.compare(missing_scope=True)
        self.assertEqual(output["error"][0], "ValueError")
        self.assertEqual(output["prompts"], [])

    def test_graph_failure_does_not_report_success(self):
        output = self.compare(failure="graph")
        self.assertEqual(output["error"][0], "RuntimeError")
        self.assertEqual(output["results"], [])

    def test_outbox_failure_preserves_replay_and_continuation(self):
        output = self.compare(total=4, failure="outbox", task=True)
        self.assertEqual(output["results"][0]["status"], "projection_pending")
        self.assertTrue(output["replay_events"])
        self.assertEqual(output["effects"], [("publish", USER, "threshold")])

    def test_remaining_count_failure_does_not_rerun_committed_batch(self):
        output = self.compare(failure="count", task=True)
        self.assertEqual(output["results"][0]["status"], "success")
        self.assertFalse(output["results"][0]["dispatch_next"])
        self.assertEqual(len(output["commits"]), 1)

    def test_task_result_snapshot_and_fingerprint(self):
        output = self.compare(task=True)
        result = output["results"][0]
        self.assertEqual(result["config_id"], str(uuid.UUID(int=3)))
        self.assertEqual(result["batch_trigger_count_snapshot"], 2)
        self.assertEqual(
            result["batch_fingerprint"], hashlib.sha256(b"scene-000\nscene-001").hexdigest()
        )
        self.assertEqual(output["releases"], 1)

    def test_inactive_user_skips_without_side_effects(self):
        output = self.compare(task=True, inactive=True)
        self.assertEqual(output["results"][0]["reason"], "inactive_or_missing_end_user")
        self.assertEqual(output["commits"], [])
        self.assertEqual(output["effects"], [])
        self.assertEqual(output["prompts"], [])
        self.assertEqual(output["releases"], 1)

    def test_display_failure_does_not_fail_successful_batch(self):
        output = self.compare(task=True, display_failure=True)
        self.assertIsNone(output["error"])
        self.assertEqual(output["results"][0]["status"], "success")

    def test_continuation_dispatch_failure_is_reported(self):
        output = self.compare(total=4, task=True, publish_failure=True)
        self.assertTrue(output["results"][0]["next_dispatch_failed"])
        self.assertEqual(output["results"][0]["status"], "success")

    def test_scheduled_task_never_dispatches_continuation(self):
        output = self.compare(total=5, task=True, trigger="scheduled")
        self.assertFalse(output["results"][0]["dispatch_next"])
        self.assertEqual([e for e in output["effects"] if e[0] == "publish"], [])

    def test_duplicate_scheduled_delivery_does_not_reprocess_active_scenes(self):
        output = self.compare(total=2, trigger="scheduled", rounds=2)
        self.assertEqual(output["results"][0]["processed"], 2)
        self.assertEqual(output["results"][1]["reason"], "no_pending")
        self.assertEqual(len(output["commits"]), 1)

    def test_task_failure_releases_user_lock(self):
        for failure, mode in [("graph", "assign"), (None, "llm_failure")]:
            with self.subTest(failure=failure, mode=mode):
                output = self.compare(task=True, failure=failure, mode=mode)
                self.assertEqual(output["error"][0], "RuntimeError")
                self.assertEqual(output["releases"], 1)
                self.assertEqual(output["effects"], [])

    def test_resources_are_identical(self):
        original = BASE / "api/app/core/memory/scene/resources"
        migrated_resources = ROOT / "src/prompts/scene_community"
        for path in migrated_resources.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".jinja2"):
                with self.subTest(resource=path.name):
                    self.assertEqual(
                        path.read_bytes(),
                        (original / path.relative_to(migrated_resources)).read_bytes(),
                    )


def scan_response(old, pages, active, *, held=False, failed=None):
    lock = Mock()
    lock.acquire.return_value = not held
    storage, configuration, publisher = Mock(), Mock(), Mock()
    storage.list_pending_user_ids.side_effect = copy.deepcopy(pages)
    configuration.filter_existing_ids.side_effect = lambda ids: {str(i) for i in ids} & active
    dispatched = []

    def publish(user):
        dispatched.append(user)
        if user == failed:
            raise RuntimeError("broker unavailable")

    publisher.publish_scene_community.side_effect = lambda **kw: publish(kw["end_user_id"])
    if old:

        @contextmanager
        def db_context():
            yield None

        client = types.SimpleNamespace()

        async def create():
            return client

        async def close():
            pass

        client.create, client.close = create, close
        module = load_reference(
            "api/app/tasks.py",
            "parity_old_scan",
            dict(
                uuid=uuid,
                logger=logging.getLogger("parity_old_scan"),
                SoftTimeLimitExceeded=SoftTimeLimitExceeded,
                RedisFairLock=lambda **kw: lock,
                get_thread_safe_sync_redis=lambda: None,
                Neo4jClient=client,
                SceneStorage=lambda client: AwaitableAdapter(storage),
                get_db_context=db_context,
                EndUserRepository=lambda db: configuration,
                set_asyncio_event_loop=asyncio.new_event_loop,
                _shutdown_loop_gracefully=lambda loop: loop.close(),
                run_scene_community_incremental=types.SimpleNamespace(
                    apply_async=lambda **kw: publish(kw["kwargs"]["end_user_id"])
                ),
            ),
            {"scan_scene_community_pending"},
        )
        result = module.scan_scene_community_pending()
    else:
        locks = Mock()
        locks.pending_scan.return_value = lock
        result = asdict(
            ScanSceneCommunityPendingUseCase(
                storage=storage,
                configuration=configuration,
                locks=locks,
                publisher=publisher,
            ).execute()
        )
    return result, dispatched, storage.mock_calls, configuration.mock_calls, lock.mock_calls


class ScanParityTests(unittest.TestCase):
    def test_scan_cases(self):
        cases = [
            ("empty", [[]], set(), False, None),
            ("mixed", [[USER, OTHER, "invalid"], []], {USER}, False, None),
            ("filtered_page", [[OTHER, "invalid"], [USER], []], {USER}, False, None),
            ("publish_failure", [[USER, OTHER], []], {USER, OTHER}, False, USER),
            ("lock_held", [[]], set(), True, None),
        ]
        for name, pages, active, held, failed in cases:
            with self.subTest(case=name):
                before = scan_response(True, pages, active, held=held, failed=failed)
                after = scan_response(False, pages, active, held=held, failed=failed)
                self.assertEqual(before, after)
                if name == "filtered_page":
                    self.assertEqual((after[0]["skipped"], after[0]["dispatched"]), (2, 1))


if __name__ == "__main__":
    logging.basicConfig(handlers=[logging.NullHandler()], level=logging.ERROR)
    print(f"Reference implementation: {BASE}")
    print(f"Migrated implementation: {ROOT}")
    for relative in ("api/app/tasks.py", "api/app/core/memory/scene/scene_community_service.py"):
        digest = hashlib.sha256((BASE / relative).read_bytes()).hexdigest()
        print(f"Baseline SHA256 {relative}: {digest}")
    unittest.main(verbosity=2)
