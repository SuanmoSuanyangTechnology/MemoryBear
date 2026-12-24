"""在线迁移运维入口。手动 plan → run → verify，后台任务不切读源、不清理 ES。"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import time
import uuid
from collections import Counter
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from elasticsearch import ApiError, TransportError
from redis.exceptions import RedisError
from sqlalchemy import select, text

from ..application.runtime import get_worker_runtime
from ..models.owned import Document, Knowledge
from ..rag.vdb.snapshot import require_complete
from . import chunk_audit as audit
from . import chunk_backfill as bf
from . import chunk_online as online
from . import chunk_online_audit as check


class Paused(Exception):
    pass


class State:
    """放在持久目录。锁随进程退出释放，PG 每一页已经提交的行是续跑依据。"""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.progress = self.folder / "status.json"
        self.manifest = self.folder / "plan.json"
        self.stop = self.folder / "pause"
        self.counts = Counter(inserted=0, planned_rows=0)
        self.started = self._reported = time.monotonic()
        self.mode = ""
        self.total = 0
        self.run_id = None
        self.current = None

    def save(self, path, obj):
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(obj, stream, ensure_ascii=False, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)

    def save_status(self, status, **extra):
        value = dict(
            run_id=self.run_id,
            action=self.mode,
            status=status,
            updated_at=datetime.now(UTC).isoformat(),
            documents=self.total,
            elapsed_s=round(time.monotonic() - self.started, 2),
            current=self.current,
            counts=dict(self.counts),
            **extra,
        )
        self._reported = time.monotonic()
        self.save(self.progress, value)
        print(json.dumps(value, ensure_ascii=False, default=str), flush=True)

    def record(self, event):
        value = {
            "at": datetime.now(UTC).isoformat(),
            "action": self.mode,
            "run_id": self.run_id,
            **event,
        }
        with (self.folder / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(value, default=str, ensure_ascii=False) + "\n")

    def page_committed(self, count, elapsed_ms):
        # 按已提交的页累加。中断时本篇尚无完成事件，但已提交部分仍应可见。
        self.counts["inserted"] += count
        self.counts["committed_pages"] += 1
        self.counts["max_page_ms"] = max(self.counts["max_page_ms"], elapsed_ms)
        self.record(
            {
                "status": "page_committed",
                "target": self.current,
                "inserted": count,
                "page_ms": elapsed_ms,
            }
        )
        if self.counts["committed_pages"] == 1 or time.monotonic() - self._reported >= 5:
            self.save_status("running")

    def pause_point(self):
        if self.stop.exists():
            raise Paused

    def plan(self, runtime, ids, all_libraries):
        if self.manifest.exists():
            raise ValueError("请使用本轮新的持久目录，已有计划请续跑")
        self.run_id = uuid.uuid4().hex
        scope = {}
        preexisting_residuals = {}
        for kb in ids:
            self.pause_point()
            identity = check.index_identity(runtime, kb)
            scope[str(kb)] = identity
            preexisting_residuals[str(kb)] = check.capture_preexisting_residuals(
                runtime, kb, identity, pause=self.pause_point
            )
        data = dict(
            format=1,
            run_id=self.run_id,
            environment=bf._environment(runtime),
            all_libraries=all_libraries,
            scope=scope,
            preexisting_residuals=preexisting_residuals,
        )
        self.save(self.manifest, {**data, "checksum": audit.fingerprint(data)})
        return data

    def load(self, runtime):
        data = json.loads(self.manifest.read_text(encoding="utf-8"))
        checksum = data.pop("checksum", None)
        if (
            checksum != audit.fingerprint(data)
            or data["format"] != 1
            or data["environment"] != bf._environment(runtime)
            or not data["scope"]
        ):
            raise ValueError("执行环境或迁移清单发生变化，重新预检")
        self.run_id = data["run_id"]
        return data


def _inventory(runtime, selected=None):
    with runtime.database.sync_session() as db:
        if db.scalar(text("SELECT current_database()")) != runtime.settings.db_name:
            raise ValueError("数据库与目标配置不符")
        stmt = select(Knowledge.id).where(Knowledge.status == 1, Knowledge.type != "Folder")
        if selected:
            stmt = stmt.where(Knowledge.id.in_(selected))
        libraries = list(db.scalars(stmt.order_by(Knowledge.id)))
        if not libraries or (selected and set(libraries) != set(selected)):
            raise ValueError("范围为空、包含失效知识库或目录")
        return libraries


def _documents(runtime, kb):
    with runtime.database.sync_session() as db:
        return list(
            db.scalars(
                select(Document.id)
                .where(
                    Document.kb_id == kb,
                    ~Document.chunks_initialized,
                    Document.chunks_delete_requested_at.is_(None),
                )
                .order_by(Document.id)
            )
        )


def _work(runtime, args, state, plan):
    items = [(uuid.UUID(k), v) for k, v in plan["scope"].items()]
    work = {kb: _documents(runtime, kb) for kb, _ in items}
    state.total = sum(map(len, work.values()))
    state.save_status("running")
    passed = True
    for kb, identity in items:
        state.pause_point()
        state.current = str(kb)
        baseline = plan.get("preexisting_residuals", {}).get(str(kb), {})
        if args.action == "plan" and baseline.get("total", 0):
            state.record(
                {
                    "knowledge_id": kb,
                    "status": "preexisting_residuals",
                    "count": baseline["total"],
                    "reasons": baseline.get("reasons", {}),
                }
            )
        if check.index_identity(runtime, kb) != identity:
            raise bf.StopLibrary("index_changed")
        if args.action == "repair-references":
            for doc, count in check.repair_references(runtime, kb, state.pause_point, args.delay):
                state.counts["queued"] += count
                state.record(dict(knowledge_id=kb, document_id=doc, status="queued", count=count))
            continue
        if args.action == "verify":
            continue
        if args.action == "plan":
            state.record(
                {
                    "knowledge_id": kb,
                    "status": "inventory",
                    "uninitialized": len(work[kb]),
                    **identity,
                }
            )
        if work[kb] and args.action in {"run", "resume"} and identity["uuid"] != "absent":
            # 旧写入请求成功不等于最后一批已可搜索。只刷新本轮范围，绝不删除源数据。
            refresh = runtime.elasticsearch.sync_client().indices.refresh(index=identity["index"])
            require_complete(refresh, "handoff_refresh")
            if check.index_identity(runtime, kb) != identity:
                raise bf.StopLibrary("index_changed")
            state.record({"knowledge_id": kb, "status": "refreshed"})
        pending = work[kb]
        attempt = 0
        while pending:
            retry = []
            for doc in pending:
                state.pause_point()
                state.current = f"{kb}/{doc}"
                try:
                    result = online.initialize(
                        runtime,
                        kb,
                        doc,
                        dry_run=args.action == "plan",
                        limit=args.page_size,
                        delay=args.delay,
                        pause=state.pause_point,
                        expected_index_id=identity["uuid"],
                        on_commit=state.page_committed,
                    )
                except (ApiError, TransportError, RedisError) as exc:
                    result = online.Result("busy", reason=type(exc).__name__)
                attempt += 1
                state.record(
                    dict(knowledge_id=kb, document_id=doc, attempt=attempt, **asdict(result))
                )
                if args.action == "plan":
                    state.counts["planned_rows"] += result.count
                if result.status == "busy" and args.action in {"run", "resume"}:
                    retry.append(doc)
                else:
                    state.counts[result.status] += 1
                    if result.status not in {
                        "planned",
                        "migrated",
                        "current",
                        "preserved",
                        "withdrawn",
                    }:
                        passed = False
                state.save_status("running", busy_documents=len(retry))
                if args.delay:
                    time.sleep(args.delay)
            if not retry:
                break
            # busy 文档留到最后，直到用户操作结束或运维主动 pause。
            state.save_status("waiting_busy", busy_documents=len(retry))
            time.sleep(min(max(attempt, 1), 5))
            pending = retry
    if args.action in {"plan", "repair-references"}:
        return passed
    for kb, identity in items:
        state.current = str(kb)
        state.save_status("checking")
        ok = check.verify_library(
            runtime,
            kb,
            identity,
            pause=state.pause_point,
            emit=lambda event, key=kb: state.record({"knowledge_id": key, **event}),
            attempts=args.attempts,
            delay=max(1, args.delay),
            preexisting_residuals=plan.get("preexisting_residuals", {}).get(str(kb)),
        )
        state.counts["verified" if ok else "blocked_libraries"] += 1
        passed &= ok
    if plan["all_libraries"] and set(_inventory(runtime)) != {kb for kb, _ in items}:
        raise bf.StopLibrary("inventory_changed")
    return passed


def execute(runtime, args):
    state = State(args.state_dir)
    state.mode = args.action
    if args.action == "plan":
        state.folder.mkdir(parents=True, exist_ok=False, mode=0o700)
    with (state.folder / "run.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            if args.action == "plan":
                plan = state.plan(runtime, _inventory(runtime, args.knowledge_id), args.all)
            else:
                plan = state.load(runtime)
                ids = {uuid.UUID(key) for key in plan["scope"]}
                if set(_inventory(runtime, None if plan["all_libraries"] else ids)) != ids:
                    raise bf.StopLibrary("inventory_changed")
            if args.action in {"run", "resume", "repair-references"}:
                if not args.writers_drained:
                    raise ValueError("写入前需确认旧写入已交接")
                if args.action == "resume":
                    state.stop.unlink(missing_ok=True)
                state.record({"status": "handoff"})
            passed = _work(runtime, args, state, plan)
            verified = passed and args.action in {"run", "resume", "verify"}
            preexisting_residuals = sum(
                value.get("total", 0)
                for value in plan.get("preexisting_residuals", {}).values()
            )
            state.save_status(
                "completed" if passed else "blocked",
                verified=verified,
                all_libraries=plan["all_libraries"],
                scope_size=len(plan["scope"]),
                preexisting_residuals=preexisting_residuals,
            )
            return 0 if passed else 2
        except (Paused, KeyboardInterrupt):
            state.save_status("paused", verified=False)
            return 3
        except Exception as exc:
            reason = str(exc) if isinstance(exc, bf.StopLibrary) else type(exc).__name__
            state.save_status("failed", reason=reason, verified=False)
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "plan",
            "run",
            "verify",
            "status",
            "pause",
            "resume",
            "repair-references",
        ),
    )
    parser.add_argument("--state-dir", type=Path, required=True, help="本轮独立持久目录")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--knowledge-id", type=uuid.UUID, action="append")
    group.add_argument("--all", action="store_true", help="预检全部有效非目录库")
    parser.add_argument("--writers-drained", action="store_true", help="旧版直接写 ES 的进程已交接")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--attempts", type=int, default=3, help="对账重试轮数，busy 文档会持续重试")
    parser.add_argument("--delay", type=float, default=0.05, help="每页及文档间隔，秒")
    args = parser.parse_args()
    if (
        not 1 <= args.page_size <= 500
        or not 1 <= args.attempts <= 20
        or not math.isfinite(args.delay)
        or not 0 <= args.delay <= 60
    ):
        parser.error("非法限速、页大小或重试次数")
    if (args.action == "plan") != bool(args.knowledge_id or args.all):
        parser.error("仅 plan 指定范围，之后按原清单执行")
    state = State(args.state_dir)
    if args.action != "plan" and not state.manifest.is_file():
        parser.error("未找到本轮 plan.json，请核对持久目录")
    if args.action == "plan" and state.folder.exists():
        parser.error("预检必须使用新的运行目录，继续原计划请使用 resume")
    if args.action == "status":
        if not state.progress.is_file():
            parser.error("计划没有生成状态记录，请核对预检进程")
        print(state.progress.read_text(encoding="utf-8"))
        return 0
    if args.action == "pause":
        state.stop.touch()
        print("已请求暂停，待当前页提交后查看 status")
        return 0
    runtime = get_worker_runtime()
    try:
        return execute(runtime, args)
    except BlockingIOError:
        parser.error("本轮已有执行进程")
    except bf.StopLibrary as exc:
        parser.error(str(exc))
    except ValueError:
        parser.error("运行目录、恢复点或清单校验失败，请核对范围和配置")
    finally:
        runtime.close_sync()


if __name__ == "__main__":
    raise SystemExit(main())
