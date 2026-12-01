from __future__ import annotations

from abc import abstractmethod
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from kama_claude.core.checkpoint.checkpoint import FileMutationIntent
from kama_claude.core.tools.base import FileTool, ToolResult
from kama_claude.core.tools.errors import ToolError
from kama_claude.core.tools.files import atomic_write, file_hash

FILE_RECOVERY_CONFLICT = "file_recovery_conflict"


@dataclass(frozen=True)
class PreparedFileMutation:
    path: Path
    before_hash: str | None
    content: bytes
    result: ToolResult

    # 只保存内容摘要与实际路径，恢复时从原调用重新生成写入数据。
    def checkpoint(self) -> FileMutationIntent:
        return FileMutationIntent(
            path=str(self.path), before_hash=self.before_hash,
            after_hash=sha256(self.content).hexdigest(),
        )


class FileMutationTool(FileTool):
    # 直调和受管调用共用同一套准备与原子提交。
    async def _invoke_path(self, params: dict[str, object], path: Path) -> ToolResult:
        return await self.commit_mutation(params, self.prepare_mutation(params, path))

    # 子工具负责生成预期内容，准备阶段仅允许读取。
    @abstractmethod
    def prepare_mutation(
        self, params: dict[str, object], path: Path,
    ) -> PreparedFileMutation: ...

    # 恢复时核对实际内容；重试仍须生成与原计划完全相同的写入。
    def recover_mutation(
        self, params: dict[str, object], path: Path, previous: FileMutationIntent,
    ) -> PreparedFileMutation | ToolResult:
        try:
            actual = file_hash(path)
            if actual == previous.after_hash:
                return ToolResult(
                    f"Recovered {self.name}: expected contents already present at {path}"
                )
            if actual == previous.before_hash:
                prepared = self.prepare_mutation(params, path)
                if prepared.checkpoint() == previous:
                    return prepared
        except (ToolError, OSError) as exc:
            raise ToolError(
                f"Cannot verify saved file operation: {exc}", FILE_RECOVERY_CONFLICT,
            ) from exc
        raise ToolError(f"File changed since the saved operation: {path}", FILE_RECOVERY_CONFLICT)

    # 执行前复核原路径与已批准目标，提交时再校验前置内容。
    async def commit_mutation(
        self, params: dict[str, object], prepared: PreparedFileMutation,
    ) -> ToolResult:
        path = self.paths.resolve(str(params["path"]), approved_path=prepared.path)
        self._check_writable(path)
        atomic_write(
            path, prepared.content, expected_hash=prepared.before_hash,
            create_only=prepared.before_hash is None,
        )
        return prepared.result
