from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field

from kama_claude.core.tools.base import ToolParams, ToolResult
from kama_claude.core.tools.errors import ToolError
from kama_claude.core.tools.file_mutation import FileMutationTool, PreparedFileMutation
from kama_claude.core.tools.files import MAX_FILE_BYTES, encode_text, file_hash, read_editable


class WriteFileParams(ToolParams):
    path: str
    content: str = Field(max_length=MAX_FILE_BYTES)
    mode: Literal["overwrite", "append", "create"] = Field(
        default="overwrite",
        description="overwrite replaces or creates; append adds to an existing UTF-8 file; "
                    "create requires the path to be absent. Include any needed newline in content.",
    )


class WriteFileTool(FileMutationTool):
    params_model = WriteFileParams
    name = "write_file"
    description = (
        "Write UTF-8 text. overwrite (default) replaces or creates the file. "
        "append adds content to an existing file; include any needed newline explicitly. "
        "create succeeds only when the path is absent. Creates required parent directories. "
        "Prefer edit_file for local changes to an existing file. "
        "Relative paths use the fixed workspace; absolute paths are accepted and external paths "
        "require approval. Content is limited to 1 MiB and committed by atomic replacement."
    )
    input_schema = WriteFileParams.model_json_schema()

    # 计算覆盖、新建或追加的目标内容，并记录此次读取的前置版本。
    def prepare_mutation(self, params: dict[str, object], path: Path) -> PreparedFileMutation:
        p = WriteFileParams.model_validate(params)
        content = encode_text(p.content)
        if p.mode == "append":
            if b"\0" in content:
                raise ToolError("append content must be UTF-8 text without null bytes")
            original = read_editable(path)
            if len(original) + len(content) > MAX_FILE_BYTES:
                raise ToolError("appended file exceeds the 1 MiB writing limit", "resource_limit")
            return PreparedFileMutation(
                path, sha256(original).hexdigest(), original + content,
                ToolResult(f"appended {len(content)} bytes to {p.path}"),
            )
        if p.mode == "create" and path.exists():
            raise ToolError("file already exists", "conflict")
        before_hash = None if p.mode == "create" else file_hash(path)
        return PreparedFileMutation(
            path, before_hash, content, ToolResult(f"wrote {len(content)} bytes to {p.path}"),
        )
