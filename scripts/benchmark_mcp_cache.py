"""Fresh paired native-deferred vs dynamic-tools cache experiment (600 queries)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
from collections import Counter
from pathlib import Path

import anthropic
import benchmark_mcp_routing as base
import httpx2
from mcp_loading_cache_route import make_run, route

from kama_claude.core.config import McpServerConfig, ToolSearchConfig, get_config
from kama_claude.core.discovery.embedding import LocalE5Embedder
from kama_claude.core.discovery.exposure import request_schemas
from kama_claude.core.discovery.retrieval import ToolRetriever
from kama_claude.core.discovery.store import CatalogStore
from kama_claude.core.mcp.server import McpServerManager

PROJECT = Path(__file__).resolve().parents[1]
SOURCE = PROJECT / "runs/mcp-tool-routing-200-20261116"
UPSTREAM = PROJECT / "runs/mcp-tool-routing-20261116/upstream-routing"
ROOT = PROJECT / "runs/mcp-loading-cache-200-20261121"
MODES = ("deferred", "on_demand")


def summarize(root: Path, cases: list[dict]) -> None:
    results = {}
    report = {"planned_queries": len(cases), "planned_runs": 2*len(cases),
              "business_tools": 200, "local_services": 30, "modes": {}, "by_source": {}}
    for mode in MODES:
        rows = []
        for case in cases:
            path = root / "live" / case["id"] / mode / "result.json"
            if path.exists():
                row = json.loads(path.read_bytes())
                results[(case["id"], mode)] = row
                rows.append(row)
        if not rows:
            continue
        requests = [request for row in rows for request in row["requests"]]
        counts = {key: sum(row[key] for row in rows) for key in (
            "total_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
            "input_tokens", "output_tokens", "total_tokens", "request_count")}
        total = counts["total_input_tokens"]
        report["modes"][mode] = {
            "completed": len(rows), "correct": sum(r["correct"] for r in rows),
            "accuracy": sum(r["correct"] for r in rows)/len(rows),
            "status_counts": dict(Counter(r["status"] for r in rows)),
            "usage_complete_runs": sum(r["usage_complete"] for r in rows),
            "mcp_call_succeeded": sum(r["mcp_call_succeeded"] for r in rows),
            **counts,
            "weighted_cache_hit_rate": counts["cache_read_input_tokens"]/total if total else None,
            "requests_with_cache_hits": sum(r["cache_read_input_tokens"] > 0 for r in requests),
            "response_models": dict(Counter(r.get("response_model", "unrecorded") for r in requests)),
            "median_elapsed_s": statistics.median(r["elapsed_s"] for r in rows),
            "mean_requests_per_query": len(requests)/len(rows),
        }
    report["completed_runs"] = len(results)
    for source in sorted({c["source"] for c in cases}):
        report["by_source"][source] = {}
        for mode in MODES:
            rows = [results[(c["id"], mode)] for c in cases if c["source"] == source
                    and (c["id"], mode) in results]
            report["by_source"][source][mode] = {
                "completed": len(rows), "correct": sum(r["correct"] for r in rows)}
    pairs = [(results[(c["id"], "deferred")], results[(c["id"], "on_demand")]) for c in cases
             if all((c["id"], mode) in results for mode in MODES)]
    for label, predicate in (("all_complete_usage", lambda a, b: True),
                              ("both_correct_complete_usage", lambda a, b: a["correct"] and b["correct"])):
        subset = [(a, b) for a, b in pairs if a["usage_complete"] and b["usage_complete"] and predicate(a, b)]
        entry = {"pairs": len(subset), "modes": {}}
        for i, mode in enumerate(MODES):
            values = {key: sum(pair[i][key] for pair in subset) for key in (
                "total_input_tokens", "cache_read_input_tokens", "input_tokens", "output_tokens", "total_tokens")}
            values["weighted_cache_hit_rate"] = (values["cache_read_input_tokens"]/values["total_input_tokens"]
                                                  if values["total_input_tokens"] else None)
            entry["modes"][mode] = values
        report[label] = entry
    base.save(root / "summary.json", report)


def exposure_check(records: list, catalog: list, root: Path) -> None:
    output = {}
    name = records[0].public_name
    for mode in MODES:
        run = make_run(records, "verification", mode)
        before = request_schemas(run)
        assert len(before) == (202 if mode == "deferred" else 2)
        run.loaded_tool_names = [name]
        after = request_schemas(run)
        if mode == "deferred":
            assert before == after
        else:
            assert len(after) == 3 and after[:2] == before
            assert after[-1]["name"] == name and not any(t.get("defer_loading") for t in after)
        output[mode] = {"initial_tool_count": len(before), "after_one_load_tool_count": len(after),
                        "unchanged_top_level_tools": before == after}
    assert len(catalog) == 200
    base.save(root / "exposure-validation.json", output)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    cases = json.loads((SOURCE / "queries.json").read_bytes())
    assert len(cases) == len({c["id"] for c in cases}) == 600
    random.Random(20261121).shuffle(cases)
    root = ROOT / "pilot" if args.pilot else ROOT
    if args.pilot:
        old = [c for c in cases if c["source"] == "MCP-routing/original505"]
        extra = [c for c in cases if c["source"] == "ToolRet/APIGen"]
        cases = [old[0], old[-1], extra[0], extra[-1]]
    root.mkdir(parents=True, exist_ok=True)
    if args.summary:
        summarize(root, cases)
        return
    config = get_config()
    original_manifest = json.loads((SOURCE / "manifest.json").read_bytes())
    for filename, expected in original_manifest["dataset_hashes"].items():
        if base.sha(SOURCE / filename) != expected:
            raise RuntimeError("The 600-query dataset snapshot changed")
    if config.llm.default_model != original_manifest["model"]:
        raise RuntimeError("Configured model alias changed; explicitly choose experiment model")
    dataset = json.loads((UPSTREAM / "data/tools.json").read_bytes())
    for filename, expected in original_manifest["upstream_hashes"].items():
        if base.sha(UPSTREAM / filename) != expected:
            raise RuntimeError("Local synthetic service snapshot changed")
    extra = json.loads((SOURCE / "extra-tools.json").read_bytes())
    search_config = ToolSearchConfig(db_path=str(root / "catalog.sqlite3"),
                                     model_path=config.tool_search.model_path)
    manager = McpServerManager(search_config)
    configs = [McpServerConfig(name=s["server_id"], command=sys.executable, args=[
        str(PROJECT / "scripts/mcp_benchmark_server.py"), str(UPSTREAM), s["server_id"],
    ]) for s in dataset["servers"]]
    configs.extend(McpServerConfig(name=name, command=sys.executable, args=[
        str(PROJECT / "scripts/mcp_toolret_mock_server.py"), str(SOURCE / "extra-tools.json"), name,
    ]) for name in sorted({d["server"] for d in extra}))
    try:
        await manager.start_all(configs)
        tools = manager.get_tools()
        assert len(tools) == 200 and len({t.server_name for t in tools}) == 30
        records = [t.record for t in tools]
        catalog = [{"server": r.server_name, "definition": json.loads(r.definition_json)} for r in records]
        if catalog != json.loads((SOURCE / "catalog.json").read_bytes()):
            raise RuntimeError("Actual MCP schemas differ from the frozen 200-tool directory")
        base.save(root / "catalog.json", catalog)
        exposure_check(records, catalog, root)
        sources = [Path(__file__), PROJECT / "scripts/mcp_loading_cache_route.py",
                   PROJECT / "scripts/benchmark_mcp_routing.py", PROJECT / "scripts/mcp_benchmark_server.py",
                   PROJECT / "scripts/mcp_toolret_mock_server.py",
                   *sorted((PROJECT / "src/kama_claude/core/discovery").glob("*.py")),
                   PROJECT / "src/kama_claude/core/llm/tool_loading.py"]
        manifest = {
            "business_tools": 200, "local_services": 30, "query_ids": [c["id"] for c in cases],
            "planned_runs": 2*len(cases), "modes": list(MODES), "model_alias": config.llm.default_model,
            "system": base.SYSTEM, "seed": 20261121, "max_steps": 8,
            "max_output_tokens": 768, "temperature": 0, "thinking": "disabled",
            "request_wall_timeout_s": 180, "max_loaded_schema_tokens": 10485,
            "source_hashes": {str(p.relative_to(PROJECT)): base.sha(p) for p in sources},
            "source_dataset_hashes": original_manifest["dataset_hashes"],
            "prefix_policy": "Same frozen system and discovery definitions in both arms; no cache-busting nonce",
            "dynamic_tools_policy": "Resident discovery schemas followed by loaded business schemas, append order retained",
            "native_tools_policy": "Full fixed catalog with defer_loading flags, activation via tool_reference",
            "cache_state": "Normal provider-managed best-effort caching; no server-side flush; pilot separate",
            "endpoint": "First business call; additional business calls recorded but not executed",
            "historical_results": "Neither arm reuses results or Usage from November 16",
        }
        p = root / "manifest.json"
        if p.exists() and json.loads(p.read_bytes()) != manifest:
            raise RuntimeError("Frozen experiment changed; do not mix attempts")
        base.save(p, manifest)
        import torch

        torch.set_num_threads(4)
        embedder = LocalE5Embedder(search_config.model_path)
        fingerprint = await asyncio.to_thread(embedder.fingerprint)
        if fingerprint != json.loads((SOURCE / "embedding.json").read_bytes())["fingerprint"]:
            raise RuntimeError("Embedding model changed")
        base.save(root / "embedding.json", {"fingerprint": fingerprint})
        retriever = ToolRetriever(CatalogStore(root / "vectors.sqlite3"), search_config, embedder)
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY missing")
        async with anthropic.AsyncAnthropic(
            api_key=key, base_url="https://api.deepseek.com/anthropic", max_retries=0,
            timeout=120, http_client=httpx2.AsyncClient(trust_env=False, timeout=120),
        ) as client:
            errors = 0
            for i, case in enumerate(cases):
                order = MODES if i % 2 == 0 else tuple(reversed(MODES))
                for mode in order:
                    directory = root / "live" / case["id"] / mode
                    if (directory / "result.json").exists():
                        continue
                    base.save(root / "progress.json", {"status": "running", "position": i+1,
                              "planned_queries": len(cases), "current": case["id"], "mode": mode})
                    row = await route(case, mode, records, manager, retriever, client,
                                      config.llm.default_model, directory)
                    print(i+1, "/", len(cases), case["id"], mode, row["status"], row["correct"],
                          row["cache_read_input_tokens"], "/", row["total_input_tokens"], flush=True)
                    summarize(root, cases)
                    errors = errors+1 if row["status"] == "api_error" else 0
                    if errors >= 3:
                        raise RuntimeError("Three consecutive API errors; stopped without replacing results")
        base.save(root / "progress.json", {"status": "complete", "current": None})
        summarize(root, cases)
    finally:
        await manager.stop_all()


if __name__ == "__main__":
    asyncio.run(main())
