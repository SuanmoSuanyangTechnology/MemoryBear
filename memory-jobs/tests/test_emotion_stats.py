"""Exercise the registered tasks without a broker or external datastores."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from celery.exceptions import Retry
from neo4j.time import DateTime
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from task_bridge.redis_fair_lock import UNLOCK_SCRIPT

from src.application import emotion_stats
from src.application.ports.emotion_stats import DialogueEmotion
from src.celery_app import celery_app
from src.composition.emotion_stats import build_emotion_stats_wiring
from src.infrastructure.publishing import CeleryUnitPublisher
from src.interfaces.tasks import registry
from src.models.dialogue_emotion_raw_model import DialogueEmotionRaw

SCAN = "memory_jobs.emotion_stats.scan"
SYNC = "memory_jobs.emotion_stats.sync_for_user"
NOW = datetime(2026, 12, 31, 17)
END = datetime(2026, 12, 31, 16)
USER = str(UUID(int=0xAB01))
KEY = f"emotion_stats:inflight:{USER}"


@pytest.fixture
def jobs(monkeypatch):
    engine = create_engine("sqlite://")
    DialogueEmotionRaw.__table__.create(engine)
    sessions = sessionmaker(engine)
    runtime = Mock()
    runtime.postgres.session_factory.return_value = sessions
    sender = Mock()
    stats = build_emotion_stats_wiring(
        runtime, SimpleNamespace(publisher=CeleryUnitPublisher(sender))
    )
    monkeypatch.setattr(registry, "_container", lambda: SimpleNamespace(emotion_stats=stats))
    monkeypatch.setattr(emotion_stats, "utc_now_naive", lambda: NOW)
    redis = runtime.result_backend_redis.client.return_value
    redis.get.return_value = "token"
    yield SimpleNamespace(
        stats=stats,
        redis=redis,
        graph=runtime.neo4j,
        sender=sender,
        sessions=sessions,
        backend=runtime.result_backend_redis,
    )
    engine.dispose()


def test_registration_and_schedule():
    entry = celery_app.conf.beat_schedule["scan-emotion-stats"]
    assert celery_app.conf.timezone == "UTC"
    assert entry["task"] == SCAN
    assert entry["schedule"].hour == {17}
    assert entry["schedule"].minute == {0}
    assert entry["options"]["queue"] == "memory_sweep_tasks"
    for name, queue, retries in [(SCAN, "memory_sweep_tasks", 0), (SYNC, "memory_jobs_tasks", 3)]:
        assert celery_app.amqp.router.route({}, name)["queue"].name == queue
        task = celery_app.tasks[name]
        assert (task.time_limit, task.soft_time_limit, task.max_retries) == (300, 270, retries)
        assert not task.acks_late and not task.ignore_result


def test_scan_uses_write_time_only_and_rolls_back_failed_publish(jobs):
    with jobs.sessions.begin() as db:
        db.connection().exec_driver_sql("CREATE TABLE end_users (id TEXT, write_time DATETIME)")
        threshold = NOW - timedelta(hours=49)
        for i, written in enumerate(
            [threshold, NOW, NOW, NOW, threshold - timedelta(seconds=1), None], 1
        ):
            db.connection().exec_driver_sql(
                "INSERT INTO end_users VALUES (?, ?)",
                (
                    UUID(int=0xAB00 + i).hex,
                    written.isoformat(" ", timespec="microseconds") if written else None,
                ),
            )
    jobs.redis.set.side_effect = [True, False, OSError(), True]
    jobs.sender.send_task.side_effect = [None, OSError()]
    report = celery_app.tasks[SCAN].run()
    assert report["status"] == "SUCCESS"
    assert report["total_candidates"] == 4
    assert (report["dispatched"], report["skip_inflight"], report["failed"]) == (1, 1, 2)
    first, *_, last = jobs.redis.set.call_args_list
    assert first.args[0] == KEY
    assert first.kwargs == {"nx": True, "ex": 1800}
    sent = jobs.sender.send_task.call_args_list[0]
    assert sent.args == (SYNC,)
    assert sent.kwargs["kwargs"] == {"end_user_id": USER, "inflight_token": first.args[1]}
    jobs.redis.eval.assert_called_once_with(UNLOCK_SCRIPT, 1, *last.args)


def test_scan_without_redis_does_not_publish(jobs):
    jobs.backend.client.side_effect = OSError()
    with pytest.raises(RuntimeError, match="Redis unavailable"):
        celery_app.tasks[SCAN].run()
    jobs.sender.send_task.assert_not_called()


@pytest.mark.parametrize("covered", [True, False])
def test_sync_window_and_idempotent_upsert(jobs, covered):
    previous = END - timedelta(days=2)
    yesterday = END - timedelta(days=1)
    jobs.stats.repository.upsert(
        USER, [DialogueEmotion("existing", previous if covered else yesterday, "joy")]
    )
    jobs.graph.execute_query.return_value = [
        {"id": "Dialog_1", "created_at": "2026-12-31T09:00:00+08:00", "emotion": "fear"},
        {"id": "Dialog_2", "created_at": DateTime(2026, 12, 31, 2), "emotion": "unknown"},
    ]
    task = celery_app.tasks[SYNC]
    result = task.run(USER, "token")
    start = yesterday if covered else previous
    assert result["status"] == "SUCCESS" and result["total_dialogues"] == 2
    assert jobs.graph.execute_query.call_args.kwargs == {
        "end_user_id": USER,
        "start_dt": start,
        "end_dt": END,
    }
    jobs.redis.eval.assert_called_once_with(UNLOCK_SCRIPT, 1, KEY, "token")
    with jobs.sessions() as db:
        row = db.get(DialogueEmotionRaw, uuid5(NAMESPACE_URL, "Dialog_1"))
        assert (row.created_at, row.emotion) == (datetime(2026, 12, 31, 1), "anxiety")
    jobs.graph.execute_query.return_value[0]["emotion"] = "surprise"
    task.run(end_user_id=USER)
    with jobs.sessions() as db:
        rows = dict(
            db.execute(select(DialogueEmotionRaw.dialogue_id, DialogueEmotionRaw.emotion)).all()
        )
        assert rows == {"existing": "joy", "Dialog_1": "neutral", "Dialog_2": "unknown"}


def test_stale_token_and_empty_window(jobs):
    task = celery_app.tasks[SYNC]
    assert task.run(USER, "old")["status"] == "SKIPPED_STALE_INFLIGHT"
    jobs.graph.execute_query.assert_not_called()
    jobs.redis.eval.assert_not_called()
    jobs.graph.execute_query.return_value = []
    assert task.run(USER, "token")["total_dialogues"] == 0
    assert not jobs.stats.repository.has_dialogue(USER, END - timedelta(days=2), END)


def test_failed_sync_retries_with_same_token_and_keeps_lock_on_exhaustion(jobs):
    task = celery_app.tasks[SYNC]
    jobs.graph.execute_query.side_effect = OSError("read failed")
    kwargs = {"end_user_id": USER, "inflight_token": "token"}
    for retries in range(4):
        task.push_request(
            id="sync", called_directly=False, is_eager=True, retries=retries, args=(), kwargs=kwargs
        )
        try:
            if retries < 3:
                with pytest.raises(Retry) as retry:
                    task.run(**kwargs)
                assert retry.value.when == 60
                assert retry.value.sig.kwargs == kwargs
            else:
                with pytest.raises(OSError, match="read failed"):
                    task.run(**kwargs)
        finally:
            task.pop_request()
    jobs.redis.eval.assert_not_called()


def test_second_batch_failure_rolls_back_whole_window(jobs):
    from sqlalchemy.exc import IntegrityError

    rows = [DialogueEmotion(f"Dialog_{i}", NOW, "joy") for i in range(1001)]
    rows[-1] = DialogueEmotion("invalid", NOW, None)
    with pytest.raises(IntegrityError):
        jobs.stats.repository.upsert(USER, rows)
    with jobs.sessions() as db:
        assert db.scalar(select(DialogueEmotionRaw.dialogue_id)) is None
