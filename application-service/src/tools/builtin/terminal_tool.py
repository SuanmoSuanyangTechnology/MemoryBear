"""终端内置工具 - 在独立沙箱服务（sandbox-service）里执行 shell 命令

定位说明
--------
- 命令不在主应用进程里跑，而是通过 ``integrations.sandbox`` 调用 sandbox-service
  的 ``/internal/commands``；沙箱按 (tenant_id, workspace_id, end_users.id) 隔离，
  与代码解释器共用同一台微虚机和 ``/workspace`` 文件系统。
- 每次调用启动一个全新的 ``/bin/bash -lc`` 进程，不保留 shell 状态（cd、export 不会带到下一次），
  没有标准输入和交互式终端；需要跨调用保留的状态请写文件。
- 返回真实的 ``exit_code``，非 0 表示命令失败，交给模型自行读取并修正。
- 运行时上下文由 chat 服务注入：缺少 ``user_id``（end_users.id）、``workspace_id``、
  ``conversation_id`` 任意一项都会拒绝执行，而不是退化成共用一个沙箱。
- 沙箱服务未启用（``ENABLE_SANDBOX_SERVICE=false``）时返回明确的配置错误。
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, List, Optional

from ...schemas.tool_schema import ParameterType, ToolParameter, ToolResult
from .base import BuiltinTool
from .sandbox_output import sanitize_sandbox_output

logger = logging.getLogger(__name__)

_ANONYMOUS_USER_IDS = {"", "anonymous"}

# Heredoc whose closing delimiter never arrived. bash feeds what it got to the command
# and still exits 0, so exit_code alone says "success" while the file is only half
# written; the sole signal is this warning on stderr.
_HEREDOC_UNTERMINATED_RE = re.compile(
    r"here-document at line \d+ delimited by end-of-file", re.IGNORECASE
)


class TerminalTool(BuiltinTool):
    """终端 - 在隔离沙箱中执行 shell 命令并返回 exit_code / stdout / stderr"""

    @property
    def name(self) -> str:
        return "terminal_tool"

    @property
    def description(self) -> str:
        return (
            "终端：在一台隔离的 Linux 沙箱中执行一条 shell 命令（/bin/bash），返回退出码 exit_code、标准输出和错误输出。"
            "适合运行脚本（如 `python scripts/run.py --arg x`）、查看和操作文件（ls、cat、cp、unzip）、"
            "调用命令行工具（libreoffice、node 等）。常用库已预装，缺库时先用 `pip list` 确认。"
            "每次调用是全新进程：cd、export 状态不会保留，需要时用 cwd 参数或用 && 串联；不支持标准输入和交互式程序。"
            "长时间运行的服务要放到后台并重定向输出，如 `nohup python server.py > /tmp/server.log 2>&1 &`，"
            "否则会一直占用到超时被终止；后台服务只能在沙箱内部访问，沙箱回收后消失。"
            "文件位于 /workspace，同一终端用户的所有会话共享。"
            "exit_code 非 0 表示失败，请阅读 stderr。"
        )

    @property
    def parameters(self) -> List[ToolParameter]:
        return [
            ToolParameter(
                name="command",
                type=ParameterType.STRING,
                description="要执行的一条 shell 命令（最长 64KB），可用 &&、| 串联",
                required=True,
            ),
            ToolParameter(
                name="cwd",
                type=ParameterType.STRING,
                description="工作目录，必须是 /workspace 下的绝对路径；缺省为当前会话目录 /workspace/sessions/<会话ID>",
                required=False,
            ),
            ToolParameter(
                name="timeout",
                type=ParameterType.NUMBER,
                description="执行超时（秒），不能超过沙箱服务的上限；超时会终止整个进程组",
                required=False,
                minimum=1,
                maximum=300,
            ),
        ]

    def resolve_execution_timeout(self, parameters: dict) -> float:
        """命令自身的 timeout 参数 + 30 秒余量；未传时按沙箱服务读超时 330s 再留余量。"""
        try:
            requested = float(parameters.get("timeout"))
        except (TypeError, ValueError):
            return 360.0
        return max(requested, 1.0) + 30.0

    async def execute(self, **kwargs) -> ToolResult:
        start_time = time.time()

        def _elapsed() -> float:
            return time.time() - start_time

        from ...integrations.sandbox.client import SandboxPrincipal
        from ...integrations.sandbox.errors import (
            SandboxClientError,
            SandboxConfigurationError,
            SandboxServiceError,
        )
        from ...integrations.sandbox.runtime import get_sandbox_service_client

        command = kwargs.get("command")
        cwd = kwargs.get("cwd")
        timeout = kwargs.get("timeout")

        if not isinstance(command, str) or not command.strip():
            return ToolResult.error_result(
                error="command 不能为空", error_code="INVALID_ARGUMENT", execution_time=_elapsed()
            )

        user_id = str(self.get_runtime_context("user_id") or "")
        workspace_id = str(self.get_runtime_context("workspace_id") or "")
        conversation_id = str(self.get_runtime_context("conversation_id") or "")
        if user_id in _ANONYMOUS_USER_IDS or not workspace_id or not conversation_id:
            return ToolResult.error_result(
                error="终端需要在有终端用户、工作空间和会话的对话中使用",
                error_code="SANDBOX_CONTEXT_MISSING",
                execution_time=_elapsed(),
            )

        try:
            client = get_sandbox_service_client()
        except SandboxConfigurationError as exc:
            return ToolResult.error_result(
                error=str(exc), error_code="SANDBOX_NOT_ENABLED", execution_time=_elapsed()
            )

        tenant_id = await self._resolve_tenant_id(workspace_id)
        if not tenant_id:
            return ToolResult.error_result(
                error="无法确定工作空间所属租户",
                error_code="SANDBOX_TENANT_NOT_FOUND",
                execution_time=_elapsed(),
            )

        principal = SandboxPrincipal(
            tenant_id=tenant_id, workspace_id=workspace_id, end_user_id=user_id
        )
        try:
            result = await client.run_command(
                principal,
                conversation_id=conversation_id,
                cmd=command,
                cwd=str(cwd) if cwd not in (None, "") else None,
                timeout_s=float(timeout) if timeout not in (None, "") else None,
            )
        except SandboxServiceError as exc:
            logger.warning(
                "sandbox_command_refused kind=%s retryable=%s", exc.kind, exc.retryable
            )
            hint = "，请稍后重试" if exc.retryable else ""
            return ToolResult.error_result(
                error=f"沙箱服务拒绝了请求（{exc.kind}）{hint}",
                error_code=f"SANDBOX_{exc.kind.upper()}",
                execution_time=_elapsed(),
                metadata={"retryable": exc.retryable, "retry_after_s": exc.retry_after_s},
            )
        except SandboxClientError as exc:
            logger.warning("sandbox_command_failed error=%s", type(exc).__name__)
            return ToolResult.error_result(
                error=f"沙箱服务不可用：{exc}",
                error_code="SANDBOX_UNAVAILABLE",
                execution_time=_elapsed(),
            )

        stdout = sanitize_sandbox_output(result.stdout)
        stderr = sanitize_sandbox_output(result.stderr)

        # Report a truncated heredoc as a failure. The command itself exited 0, but the
        # body was cut short, so treating it as success hands the model a half-written
        # file it will then read back, publish, or build on.
        if _HEREDOC_UNTERMINATED_RE.search(stderr):
            logger.warning("sandbox_command_heredoc_unterminated exit_code=%s", result.exit_code)
            return ToolResult.error_result(
                error=(
                    "命令里有未闭合的 heredoc（缺少结束标记）：bash 只把已收到的部分交给了命令，"
                    "仍以 exit_code 0 结束，所以文件内容并不完整。"
                    "请让结束标记（如 EOF）单独占一行放在命令末尾后重新执行；"
                    "内容较长时改用 sandbox_write_file 先写骨架，再用 old_string/new_string 分段追加。"
                ),
                error_code="SANDBOX_HEREDOC_UNTERMINATED",
                execution_time=_elapsed(),
                metadata={"exit_code": result.exit_code, "stderr": stderr[:2000]},
            )

        data: dict[str, Any] = {
            "status": result.status,
            "exit_code": result.exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "error": sanitize_sandbox_output(result.error),
            "duration_ms": result.duration_ms,
        }
        if result.stdout_truncated or result.stderr_truncated:
            data["truncated"] = True
        # 127 is bash's "command not found" convention, but a program may also exit 127
        # on its own; require bash's own diagnostic on stderr before claiming the
        # command is missing, otherwise the real error would be overwritten.
        if result.exit_code == 127 and "command not found" in stderr.lower():
            data["error"] = (
                "命令不存在（exit 127）：沙箱镜像里没有这个命令。"
                "先用 `command -v <命令>` 确认，或改用 python / coreutils 完成同样的事"
            )
            data["missing_command"] = True
        if result.workspace_reset:
            data["notice"] = "沙箱已重建，/workspace 中的文件已丢失"
        # 命令失败/超时是"执行成功但结果不是 ok"，交给模型自行读 exit_code 与 stderr 修正。
        # 但结果本身必须带上失败标记：否则工具节点永远是 completed，
        # 失败的命令在日志/节点状态里和成功无法区分。
        #
        # 为什么用 data["success"] 而不直接返回 error_result：
        # _format_result_for_langchain（langchain_adapter.py）在 ToolResult.success 为 False
        # 时只回传 {success, error, error_code, execution_time}，data 会被整个丢掉，
        # 模型就看不到 exit_code / stderr，无法自行修正命令。
        # 而 agent 的 _tool_failure_reason 读的是序列化后 payload 里的 success，
        # 所以在 data 里给出 success=False，既保住诊断信息，工具节点也能标成 failed。
        #
        # 注意这个折中的代价：ToolResult.success 仍是 True，而
        # ToolService.execute_tool（tool_service.py 的 _record_execution_complete*）
        # 按 ToolResult.success 记 COMPLETED 并且不写 error_message。
        # 目前安全——沙箱工具不在 BUILTIN_TOOLS 里、没有 tool_id，不走 ToolService；
        # 但若日后把沙箱工具登记进工具库或按 ID 挂到工作流工具节点，
        # 必须改成：返回 ToolResult.error_result，并让 _format_result_for_langchain
        # 在失败时把 data 一并回传。
        # 沙箱只返回 ok / error / timeout / oom / cancelled 这几个终态，非零退出码已在
        # 沙箱侧（verdict.py + shell.fold_result）归为 error，所以 status 单值即可判定，
        # 不再叠加 exit_code 分支 —— 与 code_interpreter / skill_script 口径一致，
        # 避免两处派生规则日后跑偏。
        data["success"] = result.status == "ok"
        if not data["success"] and not data["error"]:
            data["error"] = (
                "命令未正常结束（超时或被终止）"
                if result.exit_code is None
                else f"命令以退出码 {result.exit_code} 结束"
            )
        return ToolResult.success_result(data=data, execution_time=_elapsed())

    @staticmethod
    async def _resolve_tenant_id(workspace_id: str) -> Optional[str]:
        from ...db import get_async_db_context
        from ...repositories.tool_repository import ToolRepository

        try:
            async with get_async_db_context() as db:
                tenant_id = await ToolRepository.get_tenant_id_by_workspace_id_async(
                    db, workspace_id
                )
        except Exception as exc:  # noqa: BLE001 - lookup failure must not crash the agent turn
            logger.warning("sandbox_tenant_lookup_failed error=%s", type(exc).__name__)
            return None
        return str(tenant_id) if tenant_id else None
