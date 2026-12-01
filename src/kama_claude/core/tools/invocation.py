from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from kama_claude.core.bus.events import (
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)
from kama_claude.core.checkpoint.checkpoint import CheckpointError
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.permissions.policy import PermissionDecision
from kama_claude.core.run_budget import BudgetExceeded
from kama_claude.core.tools.base import BaseTool, FileTool, ToolResult
from kama_claude.core.tools.builtin.bash import BashTool
from kama_claude.core.tools.errors import RateLimitedError, ToolError
from kama_claude.core.tools.file_mutation import (
    FILE_RECOVERY_CONFLICT,
    FileMutationTool,
    PreparedFileMutation,
)
from kama_claude.core.tools.registry import ToolRegistry
from kama_claude.core.workspace import PathAccess, WorkspacePathError

if TYPE_CHECKING:
    from kama_claude.core.checkpoint.checkpoint import ToolCheckpoint
    from kama_claude.core.permissions.manager import PermissionManager

type ToolCheckpointHook = Callable[[Literal["awaiting_approval", "executing"]], None]
_MAX_RETRIES: int = 2
_RETRY_BASE_S: float = 2.0
_RETRYABLE = frozenset({"runtime_error", "rate_limited"})


# 返回当前 UTC 时间
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 发布工具最终结果，持久化调用方应在保存成功后调用
async def publish_tool_result(
    bus: EventBus,
    run_id: str,
    tool_call: ToolCallBlock,
    result: ToolResult,
    elapsed_ms: int,
    *,
    attempt: int = 1,
) -> None:
    if result.is_error:
        await bus.publish_safe(
            ToolCallFailedEvent(
                run_id=run_id,
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                error_class=result.error_type or "runtime_error",
                error_message=result.content,
                elapsed_ms=elapsed_ms,
                attempt=attempt,
                ts=_now(),
            )
        )
    else:
        await bus.publish_safe(
            ToolCallFinishedEvent(
                run_id=run_id,
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                elapsed_ms=elapsed_ms,
                output=result.content,
                ts=_now(),
            )
        )


# 校验参数、检查权限并执行工具，返回结果；保存错误和取消直接向上传播
async def invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float | None = None,
    *,
    permission_manager: PermissionManager | None = None,
    session_id: str = "",
    workspace: Path | None = None,
    checkpoint_hook: ToolCheckpointHook | None = None,
    tool_checkpoint: ToolCheckpoint | None = None,
    notify_result: bool = True,
    allow_prompt: bool = True,
) -> ToolResult:
    t0 = time.monotonic()
    await bus.publish_safe(
        ToolCallStartedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            ts=_now(),
        )
    )

    # 普通调用直接通知；Loop 会延后到结果保存成功后再通知
    async def finish(result: ToolResult, attempt: int = 1) -> ToolResult:
        if notify_result:
            await publish_tool_result(
                bus, run_id, tool_call, result, int((time.monotonic() - t0) * 1000),
                attempt=attempt,
            )
        return result

    tool = registry.get(tool_call.name)
    if tool is None:
        return await finish(
            ToolResult(
                content=f"unknown tool: {tool_call.name}",
                is_error=True,
                error_type="runtime_error",
            )
        )
    # 显式超时优先；子 Agent 可关闭固定工具超时，仍受父子 Run 预算和取消约束。
    timeout = tool.timeout_s if timeout is None else timeout
    if tool.params_model is not None:
        try:
            tool.params_model.model_validate(dict(tool_call.input))
        except ValidationError as exc:
            return await finish(
                ToolResult(
                    content=str(exc),
                    is_error=True,
                    error_type="schema_error",
                )
            )
    params = dict(tool_call.input)
    previous = tool_checkpoint.file_intent if tool_checkpoint is not None else None
    # 路径预检查在审批和执行意图之前完成，拒绝不代表未知副作用
    try:
        path_access = (
            tool.path_access(params) if isinstance(tool, FileTool) else None
        )
    except WorkspacePathError as exc:
        return await finish(ToolResult(
            content=str(exc), is_error=True,
            error_type=FILE_RECOVERY_CONFLICT if previous else "permission_denied",
        ))
    if previous is not None:
        # 复用原调用的批准，仅限现有策略仍允许、且解析目标与已存意图一致。
        if (
            not isinstance(tool, FileMutationTool) or path_access is None
            or path_access.target != Path(previous.path)
            or (permission_manager is not None and
                permission_manager.evaluate(tool.name, params) == PermissionDecision.DENY)
        ):
            return await finish(ToolResult(
                "The saved file operation no longer matches its approved path or current policy.",
                is_error=True, error_type=FILE_RECOVERY_CONFLICT,
            ))
    else:
        denied = await _authorize(
            tool, tool_call, params, path_access, bus, run_id,
            permission_manager=permission_manager, session_id=session_id,
            workspace=workspace, checkpoint_hook=checkpoint_hook,
            allow_prompt=allow_prompt,
        )
        if denied is not None:
            return await finish(denied)
    network_approved = False
    if isinstance(tool, BashTool) and tool.needs_network_approval(params):
        denied = await _authorize(
            tool, tool_call, params, path_access, bus, run_id,
            permission_manager=permission_manager, session_id=session_id,
            workspace=workspace, checkpoint_hook=checkpoint_hook,
            allow_prompt=allow_prompt, permission_kind="network",
        )
        if denied is not None:
            return await finish(denied)
        network_approved = True
    result, attempt = await _execute_with_retry(
        tool, tool_call, params, path_access, bus, run_id, timeout,
        checkpoint_hook=checkpoint_hook, tool_checkpoint=tool_checkpoint, started_at=t0,
        network_approved=network_approved,
    )
    return await finish(result, attempt)


# 审批是独立步骤；真正执行前仍会重新核对已批准的实际路径。
async def _authorize(
    tool: BaseTool, tool_call: ToolCallBlock, params: dict[str, object],
    path_access: PathAccess | None, bus: EventBus, run_id: str, *,
    permission_manager: PermissionManager | None, session_id: str,
    workspace: Path | None, checkpoint_hook: ToolCheckpointHook | None,
    allow_prompt: bool,
    permission_kind: Literal["tool", "network"] = "tool",
) -> ToolResult | None:
    if permission_kind == "network" and permission_manager is None:
        return ToolResult("Network approval unavailable; sandbox remains offline.",
                          is_error=True, error_type="permission_denied")
    # 并行只读调用在路径或策略变化后停止，不在后台创建新的审批等待。
    if not allow_prompt and (
        path_access is None or path_access.outside_workspace
        or (permission_manager is not None and not permission_manager.can_auto_allow(
            tool_call.name, params, session_id, path_access=path_access,
        ))
    ):
        return ToolResult(
            "Path or permission changed; retry this operation through normal approval.",
            is_error=True, error_type="permission_denied",
        )
    if path_access is not None and path_access.outside_workspace and permission_manager is None:
        return ToolResult(
            content=f"outside workspace; approval unavailable: {path_access.target}",
            is_error=True, error_type="permission_denied",
        )
    if permission_manager is not None:
        # 将审批事件安全交给观察者，Future 的生命周期仍由权限管理器负责
        request_id = ""

        async def emit_permission(raw: dict[str, Any]) -> None:
            nonlocal request_id
            request_id = raw["request_id"]
            # 只有确实需要询问时才提交等待状态，保存失败不能发出审批或执行工具。
            if checkpoint_hook:
                checkpoint_hook("awaiting_approval")
            await bus.publish_safe(PermissionRequestedEvent(**raw))

        path_options = {"path_access": path_access} if path_access is not None else {}
        allowed, decision = await permission_manager.check_and_wait(
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=params,
            session_id=session_id,
            event_emitter=emit_permission,
            run_id=run_id,
            # 命令以工具实际绑定的 cwd 为准，独立构造工具时也不能借用别的目录授权。
            workspace=tool.workspace if isinstance(tool, BashTool) else workspace,
            command_platform=tool.platform if isinstance(tool, BashTool) else None,
            execution_context=tool.execution_context if isinstance(tool, BashTool) else "",
            permission_kind=permission_kind,
            **path_options,
        )
        if not allowed:
            if request_id:
                await bus.publish_safe(
                    PermissionDeniedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        request_id=request_id,
                        decision=decision,
                        ts=_now(),
                    )
                )
            return ToolResult(
                    content="Permission denied. Do not execute this operation.",
                    is_error=True,
                    error_type="permission_denied",
                )
        if decision != "auto_allow":
            await bus.publish_safe(
                PermissionGrantedEvent(
                    run_id=run_id,
                    tool_use_id=tool_call.id,
                    request_id=request_id,
                    decision=decision,
                    ts=_now(),
                )
            )

    return None


async def _execute_attempt(
    tool: BaseTool, params: dict[str, object], path_access: PathAccess | None,
    timeout: float | None,
    *, network_approved: bool = False, prepared_file: PreparedFileMutation | None = None,
    recovering_file: bool = False,
) -> ToolResult:
    try:
        # 可信批准路径作为 Python 关键字传入，不读取模型提供的同名参数
        if isinstance(tool, FileMutationTool) and prepared_file is not None:
            operation = tool.commit_mutation(params, prepared_file)
        elif isinstance(tool, FileTool) and path_access is not None:
            operation = tool.invoke(params, approved_path=path_access.target)
        elif isinstance(tool, BashTool) and network_approved:
            operation = tool.invoke(params, network_approved=True)
        else:
            operation = tool.invoke(params)
        result = await asyncio.wait_for(
            operation,
            timeout=timeout,
        )
    except (BudgetExceeded, CheckpointError):
        raise
    except WorkspacePathError as exc:
        result = ToolResult(
            content=str(exc), is_error=True,
            error_type=FILE_RECOVERY_CONFLICT if recovering_file else "permission_denied",
        )
    except ToolError as exc:
        result = ToolResult(
            content=str(exc), is_error=True,
            error_type=FILE_RECOVERY_CONFLICT if recovering_file else exc.error_type,
        )
    except PermissionError as exc:
        result = ToolResult(
            content=str(exc), is_error=True,
            error_type="permission_denied" if tool.retry_safe else "runtime_error",
            outcome_unknown=not tool.retry_safe,
        )
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, UnicodeError) as exc:
        # 读取失败是明确错误；修改类工具未经明确分类的异常仍按未知副作用处理
        known = tool.retry_safe
        result = ToolResult(
            content=str(exc), is_error=True,
            error_type=("not_found" if isinstance(exc, FileNotFoundError)
                        else "invalid_operation") if known else "runtime_error",
            outcome_unknown=not known,
        )
    except RateLimitedError as exc:
        result = ToolResult(content=str(exc), is_error=True, error_type="rate_limited")
    # 超时不代表操作未发生，非安全工具要保守记录结果未知
    except TimeoutError:
        result = ToolResult(
            content=(f"tool timed out after {timeout}s" if timeout is not None
                     else "tool operation timed out"),
            is_error=True,
            error_type="timeout",
            outcome_unknown=not tool.retry_safe,
        )
    except Exception as exc:
        result = ToolResult(
            content=str(exc),
            is_error=True,
            error_type="runtime_error",
            outcome_unknown=not tool.retry_safe,
        )

    return result


async def _execute_with_retry(
    tool: BaseTool, tool_call: ToolCallBlock, params: dict[str, object],
    path_access: PathAccess | None, bus: EventBus, run_id: str, timeout: float | None, *,
    checkpoint_hook: ToolCheckpointHook | None, started_at: float,
    tool_checkpoint: ToolCheckpoint | None,
    network_approved: bool = False,
) -> tuple[ToolResult, int]:
    if isinstance(tool, FileMutationTool):
        assert path_access is not None
        previous = tool_checkpoint.file_intent if tool_checkpoint is not None else None
        prepared: PreparedFileMutation | ToolResult
        try:
            target = tool.paths.resolve(
                path_access.requested_path, approved_path=path_access.target,
            )
            prepared = (
                tool.prepare_mutation(params, target) if previous is None
                else tool.recover_mutation(params, target, previous)
            )
        except WorkspacePathError as exc:
            return ToolResult(
                str(exc), is_error=True,
                error_type=FILE_RECOVERY_CONFLICT if previous else "permission_denied",
            ), 1
        except ToolError as exc:
            return ToolResult(str(exc), is_error=True, error_type=exc.error_type), 1
        except OSError as exc:
            return ToolResult(str(exc), is_error=True, error_type="runtime_error"), 1
        if isinstance(prepared, ToolResult):
            return prepared, 1
        if tool_checkpoint is not None:
            tool_checkpoint.file_intent = prepared.checkpoint()
        # 哈希与 executing 一起提交；失败时不进入文件提交阶段。
        if checkpoint_hook:
            checkpoint_hook("executing")
        result = await _execute_attempt(
            tool, params, path_access, timeout, prepared_file=prepared,
            recovering_file=previous is not None,
        )
        return result, 1
    for attempt in range(1, _MAX_RETRIES + 2):
        if isinstance(tool, FileTool) and path_access is not None:
            try:
                tool.paths.resolve(path_access.requested_path, approved_path=path_access.target)
            except WorkspacePathError as exc:
                return ToolResult(
                    content=str(exc), is_error=True, error_type="permission_denied",
                ), attempt
        # 执行意图提交成功后，才允许进入可能产生副作用的工具函数
        if checkpoint_hook:
            checkpoint_hook("executing")
        result = await _execute_attempt(
            tool, params, path_access, timeout, network_approved=network_approved,
        )

        retry = (
            result.is_error
            and not result.outcome_unknown
            and tool.retry_safe
            and result.error_type in _RETRYABLE
            and attempt <= _MAX_RETRIES
        )
        # 成功、不可重试或次数耗尽时，返回本次调用的最终结果
        if not retry:
            return result, attempt
        await bus.publish_safe(
            ToolCallFailedEvent(
                run_id=run_id,
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                error_class=result.error_type or "runtime_error",
                error_message=result.content,
                elapsed_ms=int((time.monotonic() - started_at) * 1000),
                attempt=attempt,
                retrying=True,
                ts=_now(),
            )
        )
        await asyncio.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
    raise AssertionError("unreachable")
