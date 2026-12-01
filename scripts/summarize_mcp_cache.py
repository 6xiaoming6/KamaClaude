"""Manual cache experiment audit/report, including per-phase actual Usage."""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import benchmark_mcp_cache as benchmark


def read(path: Path):
    return json.loads(path.read_bytes()) if path.exists() else None


def pct(value):
    return f"{value*100:.2f}%" if value is not None else "—"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    root = benchmark.ROOT / "pilot" if args.pilot else benchmark.ROOT
    manifest, report = read(root / "manifest.json"), read(root / "summary.json")
    if not manifest or not report:
        print("No model results yet")
        return
    cases = {c["id"]: c for c in read(benchmark.SOURCE / "queries.json")}
    phases = defaultdict(lambda: {"requests": 0, "total_input_tokens": 0, "cache_read_input_tokens": 0,
                                  "input_tokens": 0, "output_tokens": 0})
    counts, api_errors = 0, []
    for case_id in manifest["query_ids"]:
        for mode in benchmark.MODES:
            directory = root / "live" / case_id / mode
            row = read(directory / "result.json")
            if not row:
                continue
            gold = cases[case_id]["expected_server"] + "__" + cases[case_id]["expected_tool"]
            assert row["correct"] == (row.get("selected_tool") == gold)
            first_tools = None
            native_tools = None
            for step, usage in enumerate(row["requests"], 1):
                request = read(directory / f"request-{step:02}.json")
                response = read(directory / f"response-{step:02}.json")
                assert request["system"] == manifest["system"]
                assert request["messages"][0] == {"role": "user", "content": cases[case_id]["query"]}
                tools = request["tools"]
                if mode == "deferred":
                    assert len(tools) == 202 and sum(bool(t.get("defer_loading")) for t in tools) == 200
                    if native_tools is None:
                        native_tools = tools
                    assert tools == native_tools
                else:
                    assert not any(t.get("defer_loading") for t in tools)
                    if first_tools is None:
                        first_tools = tools
                        assert len(first_tools) == 2
                    assert tools[:2] == first_tools
                raw = response["usage"]
                total = raw["input_tokens"] + (raw.get("cache_read_input_tokens") or 0) + (
                    raw.get("cache_creation_input_tokens") or 0)
                assert usage["total_input_tokens"] == total
                assert usage["cache_read_input_tokens"] == (raw.get("cache_read_input_tokens") or 0)
                calls = [b for b in response["content"] if b["type"] == "tool_use"]
                phase = calls[0]["name"] if calls else "no_tool_call"
                if phase not in ("search_tool_candidates", "get_tool_schema", "no_tool_call"):
                    phase = "business_call"
                group = phases[(mode, phase)]
                group["requests"] += 1
                for key in ("total_input_tokens", "cache_read_input_tokens", "input_tokens", "output_tokens"):
                    group[key] += usage[key]
            for key in ("total_input_tokens", "cache_read_input_tokens", "input_tokens", "output_tokens"):
                assert row[key] == sum(r[key] for r in row["requests"])
            if not row["usage_complete"]:
                api_errors.append({"id": case_id, "mode": mode, "error": row.get("error")})
            counts += 1
    assert counts == report["completed_runs"]
    phase_report = {}
    for (mode, phase), row in phases.items():
        row["weighted_cache_hit_rate"] = row["cache_read_input_tokens"]/row["total_input_tokens"]
        phase_report.setdefault(mode, {})[phase] = row
    benchmark.base.save(root / "phase-summary.json", phase_report)
    benchmark.base.save(root / "artifact-validation.json", {
        "checked_runs": counts, "planned_runs": report["planned_runs"],
        "completed": counts == report["planned_runs"], "raw_usage_recomputed": True,
        "native_directory_stability_checked": True, "dynamic_resident_prefix_checked": True,
        "gold_mapping_checked": True, "api_errors": api_errors,
        "scope": "Request and Usage consistency, not server KV internals or real business correctness",
    })
    lines = ["# 原生延迟加载与动态 tools 数组：缓存对照", "",
             f"更新：{datetime.now().astimezone().isoformat(timespec='seconds')}", "",
             f"已完成 {counts} / {report['planned_runs']} 次运行。", "",
             "| 方案 | 已测查询 | 正确率 | 缓存命中率 | 总输入Token | 未缓存输入Token | 输出Token | 有Usage请求数 | 中位耗时 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for mode, row in report["modes"].items():
        lines.append(f"| {mode} | {row['completed']} | {pct(row['accuracy'])} | "
                     f"{pct(row['weighted_cache_hit_rate'])} | {row['total_input_tokens']:,} | "
                     f"{row['input_tokens']:,} | {row['output_tokens']:,} | {row['request_count']} | "
                     f"{row['median_elapsed_s']:.2f}s |")
    lines += ["", "## 按响应阶段统计", "",
              "| 方案 | 下一动作阶段 | 请求数 | 缓存命中率 | 未缓存输入Token |",
              "|---|---|---:|---:|---:|"]
    for mode, values in phase_report.items():
        for phase, row in values.items():
            lines.append(f"| {mode} | {phase} | {row['requests']} | {pct(row['weighted_cache_hit_rate'])} | "
                         f"{row['input_tokens']:,} |")
    lines += ["", "## 两组Usage完整的配对", "", "```json",
              json.dumps(report["all_complete_usage"], ensure_ascii=False, indent=2), "```", "",
              "## 解释边界", "",
              "- 同一200工具、30本地模拟服务和600原始查询；两个方案本轮重新运行，不复用历史成绩。",
              "- deferred保持完整目录不变、通过引用加载；on_demand保持两个发现工具常驻，按加载顺序追加实际Schema。",
              "- 两组共用搜索/选择/加载流程、模型别名、system、预算和判分终点，仅交付方式不同。",
              "- 命中率为缓存读取Token之和/总输入Token之和；总输入包含普通输入、缓存读取和缓存创建。",
              "- 搜索、加载、换查询和失败的全部已收到Usage都计入，异常Usage缺失单独标记；请求数列统计有Usage的请求。",
              "- 使用服务商正常缓存，不声称独立冷启动或隔离缓存；交替运行顺序，试运行不计入正式成绩但可能影响缓存状态。",
              "- 仅测首次业务调用路由；并非完整长程Coding Agent，也不据此推断所有模型/供应商的KV行为。",
              "- Token、缓存读取量和命中率都不直接等于账单，需要结合当次模型费率判断。", ""]
    (root / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print("complete" if counts == report["planned_runs"] else "partial verified report written")


if __name__ == "__main__":
    main()
