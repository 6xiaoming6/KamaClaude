from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kama_claude.core.config import KamaConfig, ToolSearchConfig
from kama_claude.core.config.environment import apply_env
from kama_claude.core.config.toml import apply_toml
from kama_claude.core.discovery import embedding as embedding_module
from kama_claude.core.discovery import vector_store
from kama_claude.core.discovery.embedding import LocalE5Embedder
from kama_claude.core.discovery.model import CatalogTool
from kama_claude.core.discovery.retrieval import (
    ToolRetriever,
    keyword_ranking,
    reciprocal_rank_fusion,
    tokenize,
)
from kama_claude.core.discovery.store import CatalogStore
from tests.unit.discovery_support import FakeEmbedder, record


# 功能：关键词支持完整名称、驼峰、参数名和中文，单工具目录也有正分。
# 设计：覆盖 BM25 常见词和单文档 IDF 的边界，不只测试英文大目录。
def test_keyword_fields_and_small_catalog():
    assert {"get_issue", "get", "issue"} <= set(tokenize("get_issue"))
    assert {"get", "issue"} <= set(tokenize("getIssue"))
    assert "数据库"[:2] in tokenize("数据库")
    tool = record(description="读取数据库表结构")
    for query in ["get_issue", "number", "数据库"]:
        assert keyword_ranking([tool], query)[0][0] == tool.public_name
    assert keyword_ranking([tool], "completely_unknown") == []


# 功能：两路排名按 RRF 融合，不混加原始相似度分数。
# 设计：让一路分数极大，仍由双路共同靠前的工具获胜。
def test_rrf_ranking_and_deduplication():
    ranking = reciprocal_rank_fusion([[('a', 999999), ('b', 1)], [('b', 0.9), ('c', 0.8)]])
    assert [name for name, _ in ranking] == ["b", "a", "c"]
    assert ranking[0][1] == pytest.approx(1 / 62 + 1 / 61)


# 功能：向量仅为缺失或变化文本生成，模型版本与缓存损坏会触发重建。
# 设计：记录真实编码条数，通过 SQLite 写入坏数据验证失效路径。
async def test_embedding_cache_invalidation(tmp_path):
    store = CatalogStore(tmp_path / "tools.db")
    embedding = FakeEmbedder()
    retriever = ToolRetriever(store, ToolSearchConfig(), embedding)
    tool = record()
    assert (await retriever.search([tool], "task", "缺陷详情", ["issue"])).method == "hybrid"
    assert embedding.encoded == 1
    await retriever.search([tool], "task", "缺陷详情", ["issue"])
    await retriever.search([record(default=2)], "task", "缺陷详情", ["issue"])
    assert embedding.encoded == 1
    changed = record(description="Get issue details and comments")
    await retriever.search([changed], "task", "缺陷详情", ["issue"])
    assert embedding.encoded == 2
    embedding.key = "fake-v2"
    await retriever.search([tool], "task", "缺陷详情", ["issue"])
    assert embedding.encoded == 3
    assert (await retriever.search([tool], "task", "缺陷详情", ["issue"])).method == "hybrid"
    assert embedding.encoded == 3


# 验证迁移直接复用有效旧向量，损坏或维度不符的缓存只重算一次。
async def test_migrates_legacy_vectors_without_reencoding_valid_entries(tmp_path):
    store = CatalogStore(tmp_path / "tools.db")
    embedder = FakeEmbedder()
    tools = [record(name) for name in ("valid", "corrupt", "dimension")]
    with sqlite3.connect(store.path) as db:
        db.execute("""CREATE TABLE vectors (
            model_key TEXT, text_hash TEXT, values_json TEXT, PRIMARY KEY(model_key, text_hash)
        )""")
        db.executemany("INSERT INTO vectors VALUES (?, ?, ?)", [
            (embedder.key, tool.search_text_hash, value)
            for tool, value in zip(tools, ("[2,0,0]", "[NaN]", "[1]"), strict=True)
        ])
    first = ToolRetriever(store, ToolSearchConfig(), embedder)
    assert (await first.search(tools, "task", "issue", ["issue"])).method == "hybrid"
    assert first.embedding_recomputations == 2
    restored = ToolRetriever(CatalogStore(store.path), ToolSearchConfig(), embedder)
    assert (await restored.search(tools, "task", "issue", ["issue"])).method == "hybrid"
    assert restored.embedding_recomputations == 0


# 功能：模型、维度或数据库出错明确降级关键词，不误称混合检索。
# 设计：注入错误到不同边界，要求仍返回可解释的关键词结果。
@pytest.mark.parametrize("failure", ["model", "dimension", "database", "extension"])
async def test_semantic_failures_fall_back(tmp_path, monkeypatch, failure):
    store = CatalogStore(tmp_path / "tools.db")
    embedding = FakeEmbedder()
    if failure == "model":
        embedding.fingerprint = Mock(side_effect=RuntimeError("missing model"))
    elif failure == "dimension":
        embedding.documents = Mock(return_value=[[1.0]])
    elif failure == "extension":
        monkeypatch.setattr(vector_store, "import_module", Mock(side_effect=ModuleNotFoundError))
    else:
        monkeypatch.setattr(
            vector_store.VectorIndex, "save", Mock(side_effect=RuntimeError("disk full")),
        )
    result = await ToolRetriever(store, ToolSearchConfig(), embedding).search(
        [record()], "task", "issue", ["issue"],
    )
    assert result.method == "keyword_only" and result.reason
    assert result.ranking[0][0] == "github__get_issue"


# 功能：未获准工具即使语义高度匹配也不会进入检索候选。
# 设计：检索器只接受调用方提供的目录，测试没有从数据库补出隐藏工具。
async def test_filtered_catalog_and_query_context(tmp_path):
    store = CatalogStore(tmp_path / "tools.db")
    hidden = record()
    allowed = CatalogTool.from_definition("server", "db", {
        "name": "database", "description": "Query SQL database", "inputSchema": {},
    })
    store.sync(hidden.server_id, [hidden])
    embedding = FakeEmbedder()
    retriever = ToolRetriever(store, ToolSearchConfig(), embedding)
    assert (await retriever.search([hidden], "", "缺陷", [], mode="semantic")).ranking
    result = await retriever.search(
        [allowed], "x" * 2000, "缺陷", ["unknown_keyword"],
    )
    assert result.ranking == []
    assert len(embedding.queries[-1][0]) == 1000
    assert embedding.queries[-1][1] == "缺陷"


# 已缓存的高分隐藏工具不能挤掉允许项；边界并列按工具名稳定排序。
async def test_native_top_k_filters_before_ranking_and_handles_ties(tmp_path):
    store = CatalogStore(tmp_path / "tools.db")
    embedder = FakeEmbedder()
    allowed = [record(f"allowed_{i:02}") for i in reversed(range(12))]
    hidden = [record(f"hidden_{i:02}") for i in range(15)]
    with vector_store.open_vector_index(store.path, embedder.key, 3) as index:
        index.save({
            **{tool.search_text_hash: [1.0, 0.0, 0.0] for tool in hidden},
            **{tool.search_text_hash: [0.6, 0.8, 0.0] for tool in allowed},
        })
    result = await ToolRetriever(store, ToolSearchConfig(), embedder).search(
        allowed, "", "issue", [], mode="semantic",
    )
    assert result.method == "semantic", result.reason
    assert [name for name, _ in result.ranking] == sorted(tool.public_name for tool in allowed)[:10]
    assert [score for _, score in result.ranking] == pytest.approx([0.6] * 10)
    assert embedder.encoded == 0


# 任务背景、描述故意指向数据库；词面检索只能被明确传入的 issue 关键词影响。
@pytest.mark.parametrize("degraded", [False, True])
async def test_keywords_are_independent_from_semantic_description(tmp_path, degraded):
    embedder = FakeEmbedder()
    if degraded:
        embedder.fingerprint = Mock(side_effect=RuntimeError("model unavailable"))
    retriever = ToolRetriever(CatalogStore(tmp_path / "tools.db"), ToolSearchConfig(), embedder)
    issue = record()
    database = CatalogTool.from_definition("server", "db", {
        "name": "query_database", "description": "Query SQL database", "inputSchema": {},
    })
    mode = "hybrid" if degraded else "keyword"
    result = await retriever.search(
        [issue, database], "database SQL " * 80, "query database", ["get_issue"], mode=mode,
    )
    assert result.method == "keyword_only"
    assert [name for name, _ in result.ranking] == [issue.public_name]
    assert bool(result.reason) == degraded
    assert embedder.queries == []


# 关键词反过来指向 issue，向量查询仍只收到任务背景和语义描述。
async def test_semantic_query_does_not_include_keywords(tmp_path):
    embedder = FakeEmbedder()
    retriever = ToolRetriever(CatalogStore(tmp_path / "tools.db"), ToolSearchConfig(), embedder)
    database = CatalogTool.from_definition("server", "db", {
        "name": "query_database", "description": "Query SQL database", "inputSchema": {},
    })
    result = await retriever.search(
        [record(), database], "inspect tables", "query database", ["get_issue"], mode="semantic",
    )
    assert [name for name, _ in result.ranking] == [database.public_name]
    assert embedder.queries == [("inspect tables", "query database")]


# 功能：本地目录不存在时绝不触发 Hugging Face 下载。
# 设计：使用真实离线加载入口，无需安装推理框架也能验证目录校验。
def test_local_model_missing_is_explicit(tmp_path):
    with pytest.raises(RuntimeError, match="missing"):
        embedding_module.model_directory(str(tmp_path / "missing"))


# 功能：配置覆盖与直接构造使用同一校验边界。
# 设计：先读 TOML，再用环境覆盖，拒绝超出 Top-K 和非法布尔值。
def test_tool_search_config(monkeypatch):
    config = KamaConfig()
    apply_toml(config, {"tool_search": {"model_path": "local/e5", "top_k": 2}})
    monkeypatch.setenv("KAMA_TOOL_SEARCH_TOP_K", "5")
    monkeypatch.setenv("KAMA_TOOL_SEARCH_ENABLED", "false")
    apply_env(config)
    assert config.tool_search.top_k == 5 and not config.tool_search.enabled
    assert config.tool_search.model_path == "local/e5"
    monkeypatch.setenv("KAMA_TOOL_SEARCH_ENABLED", "maybe")
    with pytest.raises(SystemExit):
        apply_env(config)
    with pytest.raises(SystemExit):
        apply_toml(KamaConfig(), {"tool_search": {"top_k": 6}})


# 功能：模型与推理依赖已由用户准备时，验证真实离线 E5 可生成有限向量。
# 设计：缺少显式本地路径就跳过，禁止为了测试自动下载模型。
@pytest.mark.skipif(not os.environ.get("KAMA_TEST_E5_MODEL_PATH"), reason="local E5 model not provided")
async def test_real_local_e5_smoke(tmp_path):
    embedder = LocalE5Embedder(os.environ["KAMA_TEST_E5_MODEL_PATH"])
    retriever = ToolRetriever(CatalogStore(tmp_path / "tools.db"), ToolSearchConfig(), embedder)
    result = await retriever.search([record()], "查看 GitHub 问题", "获取 issue 详情", ["issue"])
    assert result.method == "hybrid", result.reason
    assert result.ranking[0][0] == "github__get_issue"
    assert retriever.embedding_recomputations == 1
    await retriever.search([record()], "查看 GitHub 问题", "获取 issue 详情", ["issue"])
    assert retriever.embedding_recomputations == 1
    # 模拟模型实例重建，已有文本向量继续从 SQLite 读取。
    restored = ToolRetriever(retriever.store, ToolSearchConfig(), LocalE5Embedder(
        os.environ["KAMA_TEST_E5_MODEL_PATH"],
    ))
    assert (await restored.search([record()], "查看 GitHub 问题", "获取 issue 详情", ["issue"])).method == "hybrid"
    assert restored.embedding_recomputations == 0


# 功能：离线适配明确指定 CPU、禁止远程代码，并为背景和需求保留 Token 空间。
# 设计：替换模型库边界，验证真实适配代码的参数和输入，不下载真实权重。
def test_local_e5_adapter_uses_offline_parameters_and_prefixes(tmp_path, monkeypatch):
    (tmp_path / "model.safetensors").write_bytes(b"local test weights")
    calls = []
    tokenizer = SimpleNamespace(encode=lambda text, **kwargs: list(text), decode=lambda ids: "".join(ids))

    # 模拟模型对象，仅捕获适配器实际传入的文本与加载选项。
    class Model:
        # 记录模型加载参数，提供确定性的测试分词器。
        def __init__(self, path, **kwargs):
            calls.append((path, kwargs))
            self.tokenizer = tokenizer

        # 不模拟语义，仅返回有限向量以检查输入预处理。
        def encode(self, texts, **kwargs):
            calls.append(texts)
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedding_module.importlib, "import_module",
                        lambda name: SimpleNamespace(SentenceTransformer=Model))
    embedder = LocalE5Embedder(str(tmp_path))
    first_key = embedder.fingerprint()
    assert calls[0][1] == {"device": "cpu", "local_files_only": True, "trust_remote_code": False}
    embedder.documents(["tool information"])
    assert calls[-1] == ["passage: tool information"]
    embedder.query("B" * 1000, "CURRENT_NEED" + "D" * 1000)
    query = calls[-1][0]
    assert query.startswith("query: ") and "CURRENT_NEED" in query
    assert query.count("B") == 128 and len(query) <= 508
    (tmp_path / "model.safetensors").write_bytes(b"changed weights")
    assert LocalE5Embedder(str(tmp_path)).fingerprint() != first_key


# 功能：搜索等待者取消后，后续搜索不能并发进入同一个模型。
# 设计：第一条查询阻塞真实工作线程，取消协程后确认第二条仍等待工作锁。
async def test_cancelled_waiter_keeps_model_serialized(tmp_path):
    entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
    embedding = FakeEmbedder()
    original = embedding.query

    # 只有第一条请求阻塞，其余请求记录进入时间。
    def query(background, description):
        if description == "first":
            entered.set()
            assert release.wait(5)
        else:
            second_entered.set()
        return original(background, description)

    embedding.query = query
    retriever = ToolRetriever(CatalogStore(tmp_path / "tools.db"), ToolSearchConfig(), embedding)
    first = asyncio.create_task(retriever.search([record()], "task", "first", ["issue"]))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(retriever.search([record()], "task", "second", ["issue"]))
        await asyncio.sleep(0.05)
        assert not second_entered.is_set()
    finally:
        release.set()
    assert (await asyncio.wait_for(second, 3)).method == "hybrid"


# 功能：评估脚本三种模式使用相同样本，正确报告真实编码次数和召回指标。
# 设计：使用标注测试向量验证指标计算，明确不代表真实 E5 效果。
async def test_evaluation_modes_and_metrics(tmp_path):
    from scripts.eval_tool_search import evaluate
    data = json.loads((Path(__file__).parents[1] / "fixtures/tool_search_eval.json").read_text(encoding="utf-8"))
    tools = [CatalogTool.from_definition("eval", "eval", item) for item in data["tools"]]
    for mode in ["keyword", "semantic", "hybrid"]:
        result = await evaluate(tools, data["queries"], CatalogStore(tmp_path / f"{mode}.db"),
                                FakeEmbedder(), mode)
        assert result["status"] == "ok" and result["queries"] == 8
        assert 0 <= result["recall_at_3"] <= 1
        assert result["mean_schema_estimated_tokens"] >= 0
        assert result["embedding_recomputations"] == (0 if mode == "keyword" else len(tools))


# 功能：完整默认缓存不联网，缓存不完整才请求下载必要权重。
# 设计：替换 Hugging Face 边界，不在普通测试中下载几百 MB 的模型。
@pytest.mark.parametrize("complete", [True, False])
def test_default_model_uses_cache_before_download(tmp_path, monkeypatch, complete):
    files = ["model.safetensors", "config.json", "modules.json", "1_Pooling/config.json",
             "tokenizer.json", "tokenizer_config.json", "sentencepiece.bpe.model"]
    if complete:
        for name in files:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
    snapshot = Mock(return_value=str(tmp_path))
    monkeypatch.setattr(embedding_module.importlib, "import_module",
                        lambda name: SimpleNamespace(snapshot_download=snapshot))
    assert embedding_module.model_directory("") == tmp_path
    assert snapshot.call_count == (1 if complete else 2)
    assert snapshot.call_args_list[0].kwargs["local_files_only"] is True
    if not complete:
        kwargs = snapshot.call_args.kwargs
        assert kwargs["local_files_only"] is False
        assert "model.safetensors" in kwargs["allow_patterns"]
        assert "onnx/*" in kwargs["ignore_patterns"]
