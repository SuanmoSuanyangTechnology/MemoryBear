"""Regression checks using driver values and the actual API cache implementation."""

# ruff: noqa: E402

from __future__ import annotations

import ast
import sys
import types
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import Mock, patch
from uuid import UUID

from neo4j import Record
from neo4j.time import DateTime
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "memory-jobs"), str(ROOT / "packages/task-bridge-sdk/src")]

from src.application.scene_community.incremental import SceneCommunityIncrementalService
from src.application.scene_community.schemas import SceneCommunityNode, SceneSummaryNode
from src.infrastructure.cache.memory_config_cache import MemoryConfigCache, memory_config_cache_key
from src.infrastructure.persistence.neo4j.scene_community_storage import SceneStorage
from src.infrastructure.persistence.postgres import memory_config_snapshot as snapshot_module
from src.infrastructure.persistence.postgres.memory_config_snapshot import (
    MemoryConfigSnapshot,
    build_memory_config_snapshot,
)
from src.infrastructure.persistence.postgres.scene_community_config import (
    SqlAlchemySceneCommunityConfiguration,
)
from src.infrastructure.scene_community_models import SceneCommunityModelService
from src.models import MemoryConfigRow, ModelConfig, Workspace, WorkspaceDefaultModelPreset

NOW = datetime(2026, 1, 1)
CONFIG = UUID(int=1)
USER = UUID(int=2)
TENANT = UUID(int=3)
LLM = UUID(int=4)
EMBEDDING = UUID(int=5)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.replace(tzinfo=tz)


def load_api(relative, names=None, injected=None):
    """Execute checked-in API definitions without importing its service graph."""
    path = ROOT / "api/app" / relative
    tree = ast.parse(path.read_text(encoding="utf8"))
    if names is not None:
        tree.body = [
            node
            for node in tree.body
            if getattr(node, "name", None) in names
            or (
                isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in names
            )
        ]
    else:
        tree.body = [
            node
            for node in tree.body
            if not (
                isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app")
            )
        ]
    tree.body.insert(
        0, ast.ImportFrom(module="__future__", names=[ast.alias("annotations")], level=0)
    )
    module = types.ModuleType(f"api_reference_{path.stem}_{id(tree)}")
    module.__dict__.update(injected or {})
    sys.modules[module.__name__] = module
    exec(compile(ast.fix_missing_locations(tree), str(path), "exec"), module.__dict__)
    return module


def api_contract():
    aliases = {
        key: value
        for key, value in vars(snapshot_module).items()
        if key.startswith("Scene")
        or key in ("BatchTriggerCount", "CandidateCommunityLimit", "validate_scene_turn_range")
    }
    return load_api(
        "schemas/memory_config_schema.py",
        {"ConfigurationError", "InvalidConfigError", "MemoryConfig"},
        dict(
            BaseModel=BaseModel,
            ConfigDict=ConfigDict,
            Field=Field,
            UUID=UUID,
            datetime=datetime,
            Optional=Optional,
            Dict=dict,
            Any=Any,
            model_validator=model_validator,
            **aliases,
        ),
    ).MemoryConfig


API_CONFIG = api_contract()
API_BUILDER = load_api(
    "services/memory_config_service.py",
    {"_build_memory_config"},
    dict(MemoryConfig=API_CONFIG, utcnow_naive=lambda: NOW),
)._build_memory_config


def config_fixture():
    row = MemoryConfigRow(
        config_id=CONFIG,
        config_name="测试配置",
        workspace_id=USER,
        prediction_candidate_limit=8,
        prediction_participant_limit=3,
        prediction_max_steps=4,
        prediction_recall_limit=20,
        prediction_min_valid_memory_count=3,
        prediction_embedding_min_similarity=0.7,
        pruning_enabled=True,
        emotion_enabled=True,
        batch_trigger_count=20,
        preference_engine_enabled=True,
        preference_custom_keywords=["custom"],
        rebuild_interval_days=7,
        candidate_community_limit=3,
    )
    workspace = Workspace(
        id=USER,
        name="workspace",
        tenant_id=TENANT,
        llm=str(LLM),
        embedding=str(EMBEDDING),
        memory_config=CONFIG,
        is_active=True,
        is_default_config=False,
    )
    kwargs = dict(
        memory_config_row=row,
        workspace=workspace,
        llm_uuid=LLM,
        llm_name="llm",
        embedding_uuid=EMBEDDING,
        embedding_name="embedding",
        rerank_uuid=None,
        rerank_name=None,
        vision_uuid=None,
        vision_name=None,
        audio_uuid=None,
        audio_name=None,
        video_uuid=None,
        video_name=None,
    )
    return row, workspace, kwargs


def full_snapshot():
    with patch.object(snapshot_module, "datetime", FixedClock):
        return build_memory_config_snapshot(**config_fixture()[2])


class RedisFixture:
    def __init__(self):
        self.values = {}
        self.expiry = {}
        self.now = 0
        self.writes = 0

    def get(self, key):
        if self.expiry.get(key, float("inf")) <= self.now:
            self.values.pop(key, None)
        return self.values.get(key)

    def set(self, key, value, *, ex):
        self.values[key] = value
        self.expiry[key] = self.now + ex
        self.writes += 1


def api_cached_loader(redis, fetch):
    module = load_api(
        "utils/redis_cache.py",
        injected=dict(get_thread_safe_sync_redis=lambda: redis),
    )

    class MemoryConfigService:
        @module.redis_cache(
            ttl=300,
            prefix="memory_config",
            skip_args=["self"],
            id_arg="config_id",
            return_type=API_CONFIG,
        )
        def load_memory_config(self, config_id):
            return fetch()

    # Match the class defined at module scope in the API.
    original = MemoryConfigService.load_memory_config.__wrapped__
    original.__qualname__ = "MemoryConfigService.load_memory_config"
    return MemoryConfigService().load_memory_config


class ConfigurationCacheTests(unittest.TestCase):
    def setUp(self):
        self.redis = RedisFixture()
        self.cache = MemoryConfigCache(lambda: self.redis)
        self.snapshot = full_snapshot()

    def test_complete_snapshot_matches_api_builder_and_fields(self):
        _, _, args = config_fixture()
        self.assertEqual(set(API_CONFIG.model_fields), set(MemoryConfigSnapshot.model_fields))
        self.assertEqual(
            API_BUILDER(**args).model_dump(mode="json"), self.snapshot.model_dump(mode="json")
        )
        self.assertEqual(
            API_CONFIG.model_validate_json(self.snapshot.model_dump_json()).model_dump(mode="json"),
            self.snapshot.model_dump(mode="json"),
        )

    def test_api_warm_cache_wins_over_changed_database_without_extending_ttl(self):
        old_fetch = Mock(return_value=API_CONFIG.model_validate(self.snapshot.model_dump()))
        old_load = api_cached_loader(self.redis, old_fetch)
        old_load(CONFIG)
        key = memory_config_cache_key(CONFIG)
        self.assertIn(key, self.redis.values)
        self.redis.now = 100
        changed = self.snapshot.model_copy(update={"batch_trigger_count": 30})
        fetch = Mock(return_value=changed)
        self.assertEqual(self.cache.load(CONFIG, fetch).batch_trigger_count, 20)
        fetch.assert_not_called()
        self.assertEqual(self.redis.expiry[key], 300)
        self.assertEqual(self.redis.writes, 1)

    def test_worker_cold_cache_is_readable_by_api(self):
        self.cache.load(CONFIG, lambda: self.snapshot)
        fetch = Mock(side_effect=AssertionError("API must read worker cache"))
        loaded = api_cached_loader(self.redis, fetch)(CONFIG)
        self.assertEqual(loaded.model_dump(mode="json"), self.snapshot.model_dump(mode="json"))
        self.assertEqual(loaded.preference_custom_keywords, ("custom",))
        self.assertEqual(loaded.rebuild_interval_days, 7)

    def test_expiry_invalidation_and_new_id_use_fresh_snapshot(self):
        self.cache.load(CONFIG, lambda: self.snapshot)
        changed = self.snapshot.model_copy(update={"batch_trigger_count": 30})
        self.redis.now = 300
        self.assertEqual(self.cache.load(CONFIG, lambda: changed).batch_trigger_count, 30)
        self.redis.values.clear()
        self.assertEqual(self.cache.load(CONFIG, lambda: self.snapshot).batch_trigger_count, 20)
        new_id = UUID(int=99)
        other = changed.model_copy(update={"config_id": new_id})
        self.assertEqual(self.cache.load(new_id, lambda: other).batch_trigger_count, 30)

    def test_corrupt_and_incomplete_cache_fall_back(self):
        key = memory_config_cache_key(CONFIG)
        for payload in (
            "{",
            "{}",
            self.snapshot.model_copy(
                update={"scene_min_turns": 10, "scene_max_turns": 5}
            ).model_dump_json(),
        ):
            with self.subTest(payload=payload):
                self.redis.values[key] = payload
                fetch = Mock(return_value=self.snapshot)
                self.cache.load(CONFIG, fetch)
                fetch.assert_called_once()

    def test_cache_get_and_set_failures_still_load_database(self):
        redis = Mock()
        redis.get.side_effect = RuntimeError("offline")
        redis.set.side_effect = RuntimeError("offline")
        self.assertEqual(
            MemoryConfigCache(lambda: redis).load(CONFIG, lambda: self.snapshot), self.snapshot
        )

    def test_fetch_failure_is_not_cached_and_lock_is_released(self):
        fetch = Mock(side_effect=ValueError("invalid model"))
        with self.assertRaises(ValueError):
            self.cache.load(CONFIG, fetch)
        self.assertEqual(self.redis.writes, 0)
        self.assertEqual(self.cache.load(CONFIG, lambda: self.snapshot), self.snapshot)

    def test_same_key_cold_load_is_serialized(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        start = Barrier(4)
        fetch = Mock(return_value=self.snapshot)

        def load():
            start.wait(timeout=10)
            return self.cache.load(CONFIG, fetch)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: load(), range(4)))
        self.assertTrue(all(result == self.snapshot for result in results))
        fetch.assert_called_once()

    def test_user_current_config_id_is_queried_on_every_load(self):
        session = Mock()
        user = SimpleNamespace(workspace_id=USER)
        other = self.snapshot.model_copy(
            update={"config_id": UUID(int=99), "batch_trigger_count": 30}
        )
        for value in (self.snapshot, other):
            self.redis.set(
                memory_config_cache_key(value.config_id), value.model_dump_json(), ex=300
            )
        session.scalar.side_effect = [user, CONFIG, user, other.config_id]
        postgres = Mock()
        postgres.session.return_value = nullcontext(session)
        # Each call gets a fresh scope, just as PostgresManager does.
        postgres.session.side_effect = lambda: nullcontext(session)
        cfg = SqlAlchemySceneCommunityConfiguration(postgres, lambda: self.redis)
        self.assertEqual(cfg.load(str(USER)).batch_trigger_count, 20)
        self.assertEqual(cfg.load(str(USER)).batch_trigger_count, 30)
        session.execute.assert_not_called()

    def test_default_preset_and_optional_empty_slots_are_cached_completely(self):
        row, workspace, _ = config_fixture()
        workspace.is_default_config = True
        workspace.rerank = str(UUID(int=100))
        preset = WorkspaceDefaultModelPreset(
            llm_model_config_id=LLM, embedding_model_config_id=EMBEDDING
        )
        models = {
            model_id: ModelConfig(
                id=model_id, name=name, is_active=True, is_public=False, tenant_id=TENANT
            )
            for model_id, name in ((LLM, "llm"), (EMBEDDING, "embedding"))
        }
        session = Mock()
        session.scalar.side_effect = [SimpleNamespace(workspace_id=USER), CONFIG, preset]
        session.execute.return_value.one_or_none.return_value = (row, workspace)
        session.get.side_effect = lambda _, model_id: models[model_id]
        postgres = Mock()
        postgres.session.side_effect = lambda: nullcontext(session)
        cfg = SqlAlchemySceneCommunityConfiguration(postgres, lambda: self.redis)
        with patch.object(snapshot_module, "datetime", FixedClock):
            self.assertEqual(cfg.load(str(USER)).llm_model_id, LLM)
        cached = API_CONFIG.model_validate_json(self.redis.get(memory_config_cache_key(CONFIG)))
        self.assertIsNone(cached.rerank_model_id)
        self.assertEqual(cached.preference_custom_keywords, ("custom",))

    def test_cached_disabled_model_fails_before_remote_model_call(self):
        session = Mock()
        session.get.return_value = ModelConfig(
            id=LLM, name="off", is_active=False, is_public=True, tenant_id=TENANT
        )
        postgres, remote = Mock(), Mock()
        postgres.session.side_effect = lambda: nullcontext(session)
        with self.assertRaisesRegex(ValueError, "inactive"):
            SceneCommunityModelService(postgres, remote).validate_models(LLM, EMBEDDING, TENANT)
        remote.chat_model.assert_not_called()

    def test_both_cached_model_references_are_checked_before_o1(self):
        session = Mock()
        session.get.side_effect = [
            ModelConfig(id=LLM, name="llm", is_active=True, is_public=True),
            ModelConfig(id=EMBEDDING, name="off", is_active=False, is_public=True),
        ]
        postgres, remote = Mock(), Mock()
        postgres.session.side_effect = lambda: nullcontext(session)
        service = SceneCommunityIncrementalService(
            writer=Mock(),
            memory_config=SimpleNamespace(
                llm_model_id=LLM, embedding_model_id=EMBEDDING, tenant_id=TENANT
            ),
            models=SceneCommunityModelService(postgres, remote),
            resources=Mock(),
        )
        with self.assertRaisesRegex(ValueError, "inactive"):
            service._ensure_clients()
        remote.chat_model.assert_not_called()
        service.writer.commit_batch.assert_not_called()


class SceneStorageDriverTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.client = Mock()
        self.client.session.side_effect = lambda **_: nullcontext(self.session)
        self.storage = SceneStorage(self.client, outbox_repository=Mock())

    def rows(self, rows):
        self.session.run.return_value.data.return_value = [
            Record(list(row.items())).data() for row in rows
        ]

    def scene(self):
        value = dict(
            id="scene",
            end_user_id=str(USER),
            content="content",
            topic_scope="scope",
            summary_embedding=[1.0],
            source_message_ids=["m"],
            start_message_id="m",
            end_message_id="m",
            turn_count=2,
            close_reason="IDLE_TIMEOUT",
            community_eligibility="ELIGIBLE",
            community_status="INACTIVE",
        )
        for field in ("started_at", "ended_at", "created_at", "updated_at"):
            value[field] = DateTime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
        return value

    def test_summary_and_member_driver_times_validate_as_utc(self):
        value = self.scene()
        self.rows([{"scene_summary": value}])
        scene = SceneSummaryNode.model_validate(self.storage.load_inactive_batch(str(USER), 20)[0])
        self.assertEqual(scene.created_at, NOW)
        self.rows([{"scene_community_id": "community", "scene_summary": value}])
        member = self.storage.load_community_members(str(USER), ["community"])["community"][0]
        self.assertEqual(SceneSummaryNode.model_validate(member).started_at, NOW)

    def test_candidate_driver_times_and_nested_values_are_converted(self):
        candidate = dict(
            id="community",
            end_user_id=str(USER),
            category_l1="other",
            summary="summary",
            summary_embedding=[1.0],
            member_count=1,
            **{
                field: DateTime(2026, 1, 1)
                for field in ("started_at", "ended_at", "created_at", "updated_at")
            },
            nested=[{"date": DateTime(2026, 1, 1)}],
        )
        self.rows([{"community": candidate, "similarity": 0.9}])
        row = self.storage.load_candidate_communities(
            end_user_id=str(USER),
            category_l1="other",
            summary_embedding=[1.0],
            candidate_limit=3,
            compare_all=False,
        )[0]
        self.assertEqual(SceneCommunityNode.model_validate(row).created_at, NOW)
        self.assertIsInstance(row["nested"][0]["date"], datetime)

    def test_all_five_reads_use_short_write_sessions_and_consume_results(self):
        cases = (
            ([{"end_user_id": str(USER)}], lambda: self.storage.list_pending_user_ids("")),
            ([{"inactive_count": 5}], lambda: self.storage.count_inactive(str(USER))),
            (
                [{"scene_summary": self.scene()}],
                lambda: self.storage.load_inactive_batch(str(USER), 20),
            ),
            (
                [],
                lambda: self.storage.load_candidate_communities(
                    end_user_id=str(USER),
                    category_l1="other",
                    summary_embedding=[1.0],
                    candidate_limit=3,
                    compare_all=True,
                ),
            ),
            ([], lambda: self.storage.load_community_members(str(USER), ["community"])),
        )
        for rows, read in cases:
            with self.subTest(read=read):
                self.rows(rows)
                read()
                self.client.session.assert_called_with(access_mode="WRITE")
        self.assertEqual(self.session.run.return_value.consume.call_count, 5)
        self.client.execute_query.assert_not_called()


if __name__ == "__main__":
    unittest.main()
