from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from kama_claude.core.bus.events import PermissionRequestedEvent
from kama_claude.core.checkpoint.checkpoint import CheckpointError
from kama_claude.core.config import ExecutionConfig, KamaConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.execution.docker import DockerCommandExecutor
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.permissions.mode import PermissionMode
from kama_claude.core.permissions.policy import PermissionDecision, ToolPolicy
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.manager import SessionManager
from kama_claude.core.session.store import SessionStore
from kama_claude.core.tools.builtin.bash import BashTool
from kama_claude.core.tools.command import CommandResult
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry
from tests.unit.test_docker_execution import FakeCli
from tests.unit.test_subagent_runtime import Provider

PARAMS = {"command": "echo hello", "require_network": True,
          "network_reason": "下载测试所需依赖"}


class NetworkCli(FakeCli):
    # 仅模拟 Docker 命令结果，不替换真实审批、工具调用和网络切换顺序。
    def __init__(self) -> None:
        super().__init__()
        self.network_failure = ""

    # 网络检查必须经过 connect，故障可落在切换中的每一个边界。
    async def call(self, *args: str, timeout: float = 30) -> CommandResult:
        result = await super().call(*args, timeout=timeout)
        stage = args[1] if args[0] == "network" else args[0]
        if stage == self.network_failure:
            return CommandResult("network failure", 1)
        if args[0] == "inspect" and "{{json .NetworkSettings.Networks}}" in args:
            if self.network_failure == "invalid_json":
                return CommandResult("invalid-json", 0)
            connected = any(call[:3] == ("network", "connect", "bridge") for call in self.calls)
            return CommandResult(json.dumps({"bridge" if connected else "none": {}}), 0)
        return result


# 组装真实调用链，默认 full 用于证明独立联网审批不会被模式绕过。
def setup(tmp_path: Path) -> tuple[NetworkCli, DockerCommandExecutor, ToolRegistry, PermissionManager, EventBus]:
    cli, bus, registry = NetworkCli(), EventBus(), ToolRegistry()
    executor = DockerCommandExecutor(tmp_path, ExecutionConfig(), cli=cli)
    registry.register(BashTool(tmp_path, executor=executor))
    permissions = PermissionManager()
    permissions.set_mode("s", PermissionMode.FULL)
    return cli, executor, registry, permissions, bus


@pytest.mark.parametrize("mode", list(PermissionMode))
# 功能：三种模式都必须单独批准联网，批准前不创建容器、不提交执行意图。
# 设计：在真实审批 Future 上暂停，检查非法授权、重连快照、状态钩子和 Docker 顺序。
async def test_network_requires_approval_in_every_mode(tmp_path: Path, mode: PermissionMode) -> None:
    cli, executor, registry, permissions, bus = setup(tmp_path)
    permissions.set_mode("s", mode)
    requests: list[dict[str, Any]] = []
    requested = asyncio.Event()
    phases: list[str] = []

    # 普通命令也可能询问；批准普通命令后只在独立联网请求上暂停。
    async def observe(event: Any) -> None:
        if not isinstance(event, PermissionRequestedEvent):
            return
        raw = event.model_dump()
        if event.permission_kind == "tool":
            permissions.respond(event.request_id, "allow_once", session_id="s", run_id="r")
        else:
            requests.append(raw)
            requested.set()

    bus.subscribe(observe)
    task = asyncio.create_task(invoke_tool(
        registry, ToolCallBlock("t", "bash", PARAMS), bus, "r",
        permission_manager=permissions, session_id="s", checkpoint_hook=phases.append,
    ))
    try:
        await asyncio.wait_for(requested.wait(), 2)
        assert not task.done() and cli.calls == [] and "executing" not in phases
        request = requests[0]
        assert request["allowed_decisions"] == ["allow_once", "deny_once"]
        assert request["execution_context"].startswith("Docker")
        assert "下载测试" in request["reason"] and "整个 Docker 容器" in request["approval_scope"]
        pending = permissions.pending_for_session("s")
        assert pending[0]["permission_kind"] == "network"
        with pytest.raises(ValueError):
            permissions.respond(request["request_id"], "always_allow", session_id="s", run_id="r")
        assert permissions.pending_for_session("s") and not task.done()
        permissions.respond(request["request_id"], "allow_once", session_id="s", run_id="r")
        result = await asyncio.wait_for(task, 2)
        assert not result.is_error and executor.network_enabled
        assert phases[-1] == "executing"
        operations = [call[:3] for call in cli.calls]
        assert operations.index(("network", "disconnect", "none")) < operations.index(("network", "connect", "bridge"))
        assert operations.index(("network", "connect", "bridge")) < next(i for i, call in enumerate(cli.calls) if call[0] == "exec")
        # 同一 Run 再次声明需求也不重复询问，省略声明则保持已有 Run 级联网状态。
        for params in (PARAMS, {"command": "echo next"}):
            result = await invoke_tool(registry, ToolCallBlock("next", "bash", params), bus, "r",
                                       permission_manager=permissions, session_id="s")
            assert not result.is_error
        assert len(requests) == 1 and sum(call[0] == "create" for call in cli.calls) == 1
        assert sum(call[:2] == ("network", "connect") for call in cli.calls) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await executor.aclose()


@pytest.mark.parametrize("answer", ["deny_once", "timeout", "cancel", "session_close"])
# 功能：拒绝、超时、取消或会话关闭不会启动命令或开放网络。
# 设计：从未联网的现有容器发起申请，验证失败后依然可保持断网而非丢失之前状态。
async def test_network_denial_and_wait_cleanup(tmp_path: Path, answer: str) -> None:
    cli, executor, registry, permissions, bus = setup(tmp_path)
    await executor.execute("echo offline", 5)
    requested = asyncio.Event()
    if answer == "timeout":
        permissions._timeout_s = 0.05

    # 使用事件握手，避免测试取消发生在创建审批 Future 之前。
    async def observe(event: Any) -> None:
        if isinstance(event, PermissionRequestedEvent):
            requested.set()
            if answer == "deny_once":
                permissions.respond(event.request_id, answer, session_id="s", run_id="r")

    bus.subscribe(observe)
    task = asyncio.create_task(invoke_tool(
        registry, ToolCallBlock("t", "bash", PARAMS), bus, "r",
        permission_manager=permissions, session_id="s",
    ))
    try:
        await asyncio.wait_for(requested.wait(), 2)
        if answer == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if answer == "session_close":
                permissions.cancel_session("s")
            result = await asyncio.wait_for(task, 2)
            assert result.error_type == "permission_denied" and not result.outcome_unknown
        assert not permissions.pending_for_session("s") and not executor.network_enabled
        assert not any(call[0] == "network" for call in cli.calls)
        assert sum(call[0] == "exec" for call in cli.calls) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await executor.aclose()


# 功能：缺少审批管理器、直接调用或伪造内部授权字段均不能打开网络。
# 设计：沿不同入口执行同一申请，覆盖模型 Schema 和工具自身的双重保护。
async def test_network_cannot_be_enabled_without_backend_approval(tmp_path: Path) -> None:
    cli, executor, registry, _, bus = setup(tmp_path)
    tool = registry.get("bash")
    assert isinstance(tool, BashTool)
    try:
        direct = await tool.invoke(PARAMS)
        unmanaged = await invoke_tool(registry, ToolCallBlock("t", "bash", PARAMS), bus, "r")
        forged = await invoke_tool(registry, ToolCallBlock("f", "bash", {
            **PARAMS, "network_approved": True,
        }), bus, "r")
        invalid = await invoke_tool(registry, ToolCallBlock("i", "bash", {
            "command": "echo hello", "require_network": True,
        }), bus, "r")
        assert direct.error_type == unmanaged.error_type == "permission_denied"
        assert forged.error_type == invalid.error_type == "schema_error"
        assert cli.calls == []
    finally:
        await executor.aclose()


# 功能：明确禁止命令时不申请联网，普通命令审批拒绝时也不继续申请。
# 设计：full 下禁止整个工具、ask 下拒绝普通命令，验证审批顺序及网络授权独立性。
@pytest.mark.parametrize("forbid", [True, False])
async def test_command_denial_precedes_network(tmp_path: Path, forbid: bool) -> None:
    cli, executor, registry, _, bus = setup(tmp_path)
    permissions = PermissionManager({"bash": ToolPolicy(
        PermissionDecision.DENY if forbid else PermissionDecision.ASK,
    )})
    permissions.set_mode("s", PermissionMode.FULL if forbid else PermissionMode.ASK)
    requests = []

    # 普通命令拒绝以后，后端不得继续发送联网申请。
    async def deny(event: Any) -> None:
        if isinstance(event, PermissionRequestedEvent):
            requests.append(event.permission_kind)
            permissions.respond(event.request_id, "deny_once", session_id="s", run_id="r")

    bus.subscribe(deny)
    try:
        result = await invoke_tool(registry, ToolCallBlock("t", "bash", PARAMS), bus, "r",
                                   permission_manager=permissions, session_id="s")
        assert result.error_type == "permission_denied" and cli.calls == []
        assert requests == ([] if forbid else ["tool"])
    finally:
        await executor.aclose()


@pytest.mark.parametrize("failure", ["disconnect", "connect", "inspect", "invalid_json"])
# 功能：切换网络任一环节失败都关闭容器，不执行待批准命令，不冒充未知命令结果。
# 设计：先建立断网容器并产生既有状态，再逐步注入故障，验证不会退回宿主或重建执行。
async def test_network_switch_failure_stops_before_command(tmp_path: Path, failure: str) -> None:
    cli, executor, _, _, _ = setup(tmp_path)
    try:
        await executor.execute("echo before", 5)
        cli.network_failure = failure
        result = await executor.execute("echo never", 5, network_approved=True)
        assert result.error_type == "configuration_error" and not result.outcome_unknown
        assert not executor.network_enabled
        assert sum(call[0] == "exec" for call in cli.calls) == 1
        assert sum(call[0] == "rm" for call in cli.calls) == 1
    finally:
        await executor.aclose()


# 功能：保存执行意图失败时，已经收到联网批准也不能开放容器网络或执行命令。
# 设计：走真实 invoke_tool，在 executing 保存边界注入存储错误，不将其降级成工具失败。
async def test_network_approval_cannot_bypass_failed_checkpoint(tmp_path: Path) -> None:
    cli, executor, registry, permissions, bus = setup(tmp_path)

    # 用户批准只能产生内部许可，尚未提交 executing 时不能触发 Docker。
    async def approve(event: Any) -> None:
        if isinstance(event, PermissionRequestedEvent):
            permissions.respond(event.request_id, "allow_once", session_id="s", run_id="r")

    # 模拟磁盘写入失败，审批等待状态可以保存但执行意图不能保存。
    def checkpoint(phase: str) -> None:
        if phase == "executing":
            raise CheckpointError("disk full")

    bus.subscribe(approve)
    try:
        with pytest.raises(CheckpointError):
            await invoke_tool(registry, ToolCallBlock("t", "bash", PARAMS), bus, "r",
                              permission_manager=permissions, session_id="s", checkpoint_hook=checkpoint)
        assert cli.calls == [] and not executor.network_enabled
    finally:
        await executor.aclose()


# 功能：同一会话、同一 Run ID 的新执行器也不继承旧容器授权，子 Run 同样独立。
# 设计：保留 PermissionManager，分别模拟恢复和子任务创建，而非只测试清空一个布尔值。
async def test_recreated_executor_and_child_need_new_approval(tmp_path: Path) -> None:
    cli, executor, _, permissions, _ = setup(tmp_path)
    try:
        await executor.execute("echo online", 5, network_approved=True)
        assert executor.network_enabled
    finally:
        await executor.aclose()
    for run_id in ("r", "child"):
        fresh_cli, bus, registry = NetworkCli(), EventBus(), ToolRegistry()
        fresh = DockerCommandExecutor(tmp_path, ExecutionConfig(), cli=fresh_cli, run_id=run_id)
        registry.register(BashTool(tmp_path, executor=fresh))
        requests = []

        # 原会话的 full 模式和其他容器的联网授权都不得影响新的执行器。
        async def deny(event: Any) -> None:
            if isinstance(event, PermissionRequestedEvent):
                requests.append(event.permission_kind)
                permissions.respond(event.request_id, "deny_once", session_id="s", run_id=run_id)

        bus.subscribe(deny)
        try:
            result = await invoke_tool(registry, ToolCallBlock("t", "bash", PARAMS), bus, run_id,
                                       permission_manager=permissions, session_id="s")
            assert result.error_type == "permission_denied" and requests == ["network"]
            assert fresh_cli.calls == [] and not fresh.network_enabled
        finally:
            await fresh.aclose()
    assert sum(call[0] == "create" for call in cli.calls) == 1


# 功能：切换网络期间取消仍回收容器，不把未完成批准变成可复用授权。
# 设计：在 Docker network 调用上精确暂停，验证异常传播与清理而非固定等待。
async def test_cancellation_during_network_switch(tmp_path: Path) -> None:
    cli, executor, _, _, _ = setup(tmp_path)
    cli.wait_on = "network"
    task = asyncio.create_task(executor.execute("echo never", 5, network_approved=True))
    try:
        await asyncio.wait_for(cli.entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not executor.network_enabled
        assert not any(call[0] == "exec" for call in cli.calls)
        assert sum(call[0] == "rm" for call in cli.calls) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await executor.aclose()


# 功能：恢复同一 Run 必须重新审批联网，已完成调用不重跑，授权不写入检查点。
# 设计：实际运行 Manager、Runner、Loop 和持久化，仅替换模型及 Docker CLI。
async def test_persisted_run_resume_does_not_restore_network_grant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    clis: list[NetworkCli] = []

    # 每次 Runner 获取独立 CLI，便于核对恢复前后的容器和命令次数。
    def cli_factory() -> NetworkCli:
        cli = NetworkCli()
        clis.append(cli)
        return cli

    monkeypatch.setattr("kama_claude.core.execution.docker.DockerCli", cli_factory)
    providers = iter([
        Provider(LlmResponse("tool_use", tool_calls=[ToolCallBlock("first", "bash", PARAMS)]),
                 RuntimeError("controlled model interruption")),
        Provider(LlmResponse("tool_use", tool_calls=[ToolCallBlock("second", "bash", PARAMS)])),
    ])
    store, bus, permissions = SessionStore(tmp_path / "sessions"), EventBus(), PermissionManager()

    # 新建和恢复沿用同一套配置及权限管理器，只替换本轮假模型。
    def runner_factory() -> AgentRunner:
        return AgentRunner(KamaConfig(), provider=next(providers), bus=bus,
                           permission_manager=permissions)

    manager = SessionManager(store, runner_factory, bus, permission_manager=permissions)
    session = await manager.create("chat")
    permissions.set_mode(session.id, PermissionMode.FULL)
    requests = []

    # 自动回答测试审批，但检查点应只记录工具参数，不保存网络批准。
    async def approve(event: Any) -> None:
        if isinstance(event, PermissionRequestedEvent):
            requests.append(event)
            permissions.respond(event.request_id, "allow_once",
                                session_id=event.session_id, run_id=event.run_id)

    bus.subscribe(approve)
    try:
        await manager.send_message(session.id, "network task")
        checkpoint = store.checkpoints.load(session.id)
        assert checkpoint.run is not None and checkpoint.run.status == "interrupted"
        run_id = checkpoint.run.run_id
        assert "network_approved" not in checkpoint.model_dump_json()
        await manager.resume(session.id, checkpoint.revision, "continue")
        await asyncio.wait_for(asyncio.shield(manager._tasks[session.id]), 3)
        restored = store.checkpoints.load(session.id)
        assert restored.run is not None and restored.run.status == "success"
        assert restored.run.run_id == run_id
        assert [request.permission_kind for request in requests] == ["network", "network"]
        assert all(request.run_id == run_id for request in requests)
        assert len(clis) == 2 and all(sum(call[0] == "exec" for call in cli.calls) == 1 for cli in clis)
        assert all(sum(call[0] == "rm" for call in cli.calls) == 1 for cli in clis)
    finally:
        await manager.shutdown()
