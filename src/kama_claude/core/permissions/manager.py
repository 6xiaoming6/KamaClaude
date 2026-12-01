from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from kama_claude.core.context import RunStopRequested
from kama_claude.core.permissions.mode import PermissionMode
from kama_claude.core.permissions.policy import (
    DEFAULT_POLICIES,
    PermissionAssessment,
    PermissionDecision,
    ToolPolicy,
    assess,
    param_preview,
)
from kama_claude.core.permissions.scope import ApprovalScope, approval_scope
from kama_claude.core.permissions.storage import load_policy_file
from kama_claude.core.workspace import PathAccess

logger = logging.getLogger(__name__)
_DEFAULT_DECISIONS = ("allow_once", "always_allow", "deny_once", "always_deny")
_FILE_DECISIONS = ("allow_once", "deny_once", "always_allow")
_ONCE_DECISIONS = ("allow_once", "deny_once")
_FILE_TOOLS = {
    "read_file", "write_file", "edit_file", "list_dir", "find_files", "search_text",
    "get_file_outline", "search_symbol", "read_symbol",
}


@dataclass
class _PendingRequest:
    future: asyncio.Future[str]
    payload: dict[str, Any]


class PermissionManager:
    # 审批等待和会话授权只放内存，不保存一次性批准或 Future。
    def __init__(
        self, policies: dict[str, ToolPolicy] | None = None, *,
        policy_file: Path | None = None, timeout_s: float = 60.0,
    ) -> None:
        self._policies = dict(DEFAULT_POLICIES if policies is None else policies)
        self._pending: dict[str, _PendingRequest] = {}
        self._file_grants: set[tuple[str, str, str]] = set()
        self.session_premission_modes: dict[str, PermissionMode] = {}
        # 其他工具保留完整参数授权；文件不再使用目录或资源范围。
        self._session_grants: dict[ApprovalScope, bool] = {}
        # 旧文件只保留拒绝记录；旧工具级允许不再自动放行，也不改写原文件。
        stored = load_policy_file(policy_file) if policy_file is not None else {}
        self._persistent_denials = {name for name, value in stored.items() if value == "deny"}
        if "allow" in stored.values():
            logger.warning("legacy tool-wide allows ignored; approve scoped operations again")
        self._timeout_s = timeout_s

    # 模式只属于当前 Core 中的会话；不写入检查点，不允许模型参数覆盖。
    def get_mode(self, session_id: str) -> PermissionMode:
        return self.session_premission_modes.get(session_id, PermissionMode.ASK)

    def set_mode(self, session_id: str, mode: PermissionMode) -> None:
        self.session_premission_modes[session_id] = PermissionMode(mode)

    # 查询静态禁止与默认策略，不读取会话文件授权。
    def evaluate(
        self, tool_name: str, params: dict[str, Any], *, command_platform: str | None = None,
    ) -> PermissionDecision:
        if self._is_persistently_denied(tool_name, params):
            return PermissionDecision.DENY
        return assess(tool_name, params, self._policies.get(tool_name),
                      command_platform=command_platform).decision

    # 只预判是否无需询问，不创建 Future、不修改授权；真实调用仍重新校验。
    def can_auto_allow(
        self, tool_name: str, params: dict[str, Any], session_id: str, *,
        path_access: PathAccess,
    ) -> bool:
        return not self._is_persistently_denied(tool_name, params) and assess(
            tool_name, params, self._policies.get(tool_name), path_access=path_access,
            mode=self.get_mode(session_id),
        ).decision == PermissionDecision.ALLOW

    # 旧策略只继续保留明确拒绝，不重新启用工具级永久允许。
    def _is_persistently_denied(self, tool_name: str, params: dict[str, Any]) -> bool:
        return tool_name in self._persistent_denials or (
            tool_name == "memory_write" and params.get("scope", "project") == "global"
            and "memory_write_global" in self._persistent_denials
        )

    # 先统一判断禁止和强制审批，再考虑本会话内的有限授权。
    async def check_and_wait(
        self, tool_use_id: str, tool_name: str, params: dict[str, Any], session_id: str,
        event_emitter: Callable[[dict[str, Any]], Awaitable[None]],
        path_access: PathAccess | None = None, *, run_id: str = "",
        workspace: Path | None = None,
        command_platform: str | None = None, execution_context: str = "",
        permission_kind: Literal["tool", "network"] = "tool",
    ) -> tuple[bool, str]:
        params = deepcopy(params)
        assessment = assess(
            tool_name, params, self._policies.get(tool_name), path_access=path_access,
            mode=self.get_mode(session_id),
            command_platform=command_platform,
        )
        if (
            assessment.decision == PermissionDecision.DENY
            or self._is_persistently_denied(tool_name, params)
        ):
            return False, "auto_deny"
        if permission_kind == "network":
            # 联网是独立权限，full、工具授权和会话缓存都不能自动批准。
            if tool_name != "bash" or not params.get("require_network"):
                raise ValueError("network approval requires an explicit bash network request")
            assessment = PermissionAssessment(
                PermissionDecision.ASK,
                "申请当前 Run 容器联网：" + str(params.get("network_reason", "")),
                reusable=False,
            )
        root = path_access.workspace if path_access is not None else (workspace or Path.cwd())
        file_key = None
        scope = None
        description = (
            "仅当前 Run 的整个 Docker 容器（含已有后台进程）；后续命令保持联网；"
            "新 Run、子 Run 和恢复执行需重新申请"
            if permission_kind == "network" else "仅本次操作"
        )
        decisions: tuple[str, ...] = _ONCE_DECISIONS
        if (
            tool_name in {"write_file", "edit_file"} and path_access is not None
            and not path_access.outside_workspace and session_id
        ):
            # 只取后端解析的目标；原始输入、父目录与正文都不参与授权键。
            file_key = (session_id, tool_name, os.path.normcase(str(path_access.target)))
            description = f"本会话允许使用 {tool_name} 操作此文件：{path_access.target}"
            decisions = _FILE_DECISIONS
            if file_key in self._file_grants:
                return True, "auto_allow"
        elif (
            tool_name not in _FILE_TOOLS and tool_name != "bash"
            and assessment.reusable and session_id
        ):
            scope, description = approval_scope(session_id, root, tool_name, params)
            decisions = _DEFAULT_DECISIONS
            if scope in self._session_grants:
                allowed = self._session_grants[scope]
                return allowed, "auto_allow" if allowed else "auto_deny"
        if assessment.decision == PermissionDecision.ALLOW:
            return True, "auto_allow"

        request_id = uuid4().hex
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        payload: dict[str, Any] = {
            "type": "permission.requested", "request_id": request_id,
            "run_id": run_id, "session_id": session_id,
            "tool_use_id": tool_use_id, "tool_name": tool_name,
            "params": params, "param_preview": param_preview(tool_name, params),
            "workspace": str(root.resolve()),
            "permission_kind": permission_kind,
            "execution_context": execution_context,
            "reason": assessment.reason + (f"；{execution_context}" if execution_context else ""),
            "approval_scope": description,
            "allowed_decisions": list(decisions),
            "ts": datetime.now(UTC).isoformat(),
        }
        if path_access is not None:
            payload.update(
                resolved_path=str(path_access.target),
                outside_workspace=path_access.outside_workspace,
            )
        self._pending[request_id] = _PendingRequest(future, payload)
        try:
            # 观察者和重连返回值拿到副本，不能修改绑定本次审批的参数与身份。
            await event_emitter(deepcopy(payload))
            raw = (
                await asyncio.wait_for(future, self._timeout_s)
                if self._timeout_s > 0 else await future
            )
            if request_id not in self._pending:
                return False, "deny_once"  # 会话已关闭，即使回答先到达也不能重新授予权限。
            # 等待期间策略可能被收紧，已有回答不能覆盖新的硬性禁止。
            if self.evaluate(
                tool_name, params, command_platform=command_platform,
            ) == PermissionDecision.DENY:
                return False, "auto_deny"
            allowed = raw in {"allow_once", "always_allow"}
            if file_key is not None and raw == "always_allow":
                self._file_grants.add(file_key)
            elif scope is not None and raw in {"always_allow", "always_deny"}:
                self._session_grants[scope] = allowed
            return allowed, raw
        except TimeoutError:
            return False, "timeout"
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # 事件发布失败时也回收已设置的停止异常。

    # 停止会话当前任务树的审批等待；不取消已开始的工具或撤销会话授权。
    def interrupt_waiting(self, session_id: str) -> None:
        for request in list(self._pending.values()):
            if (
                request.payload["session_id"] == session_id
                and not request.future.done()
            ):
                request.future.set_exception(RunStopRequested())

    # 只重现活跃请求，不持久化 Future 和单次授权。
    def pending_for_session(self, session_id: str) -> list[dict[str, Any]]:
        return [
            deepcopy(req.payload) for req in self._pending.values()
            if req.payload["session_id"] == session_id and not req.future.done()
        ]

    # 先核对身份和有效选项，非法回复不消费仍在等待的请求。
    def respond(
        self, request_id: str, decision: str, *, session_id: str, run_id: str,
    ) -> None:
        req = self._pending.get(request_id)
        if req is None or req.future.done():
            raise ValueError("approval request has expired or was already answered")
        if (session_id, run_id) != (req.payload["session_id"], req.payload["run_id"]):
            raise ValueError("approval does not belong to this session/run")
        if decision not in req.payload["allowed_decisions"]:
            raise ValueError(f"decision is not allowed for this request: {decision}")
        req.future.set_result(decision)

    # 主动关闭会话时拒绝待审批调用，并撤销该会话内的所有授权。
    def cancel_session(self, session_id: str, reason: str = "session_closed") -> None:
        self.session_premission_modes.pop(session_id, None)
        for request_id, req in list(self._pending.items()):
            if req.payload["session_id"] == session_id:
                self._pending.pop(request_id)
                if not req.future.done():
                    req.future.set_result("deny_once")
        self._session_grants = {
            key: value for key, value in self._session_grants.items()
            if key.session_id != session_id
        }
        self._file_grants = {key for key in self._file_grants if key[0] != session_id}
        logger.debug("permission: cleared session=%s reason=%s", session_id, reason)
