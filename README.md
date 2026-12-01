# KamaClaude

一个基于 Python 的本地 Coding Agent。用户通过 TUI 或 CLI 输入目标，独立 Core 调用模型、执行工具并保存运行状态，前端实时显示回复、工具进度和审批。

`dev` 已整合 S0–S13，覆盖**可恢复执行、上下文组织、工具权限、MCP 按需发现、子 Agent 协作和代码仓库探索**。仓库工具支持 Python、JS/JSX、TS/TSX、C++、Java、Rust、Go 的语法定义定位，以及视觉模型的本地图片读取。当前面向单用户、单 Core 使用；运行机制与工具正确性已有测试，真实复杂任务的成功率和成本收益仍需独立评估。

## 先理解几个核心问题

**一次对话和一次执行是什么关系？**

Session 是会话，每次用户输入创建一个 Run；Run 内每次模型请求是一个 Step。新 Run 通过 `finish(result)` 提交完整回复或待确认的问题。成功表示本轮回复已提交，chat 会话可以继续输入，不代表业务已经通过独立验收。

**前端关闭后，任务会停止吗？**

Core 持有后台 Task，客户端通过 `asyncio.shield()` 等待。TUI 断线只断开连接；重连会重新打开原会话。Core 重启后，从检查点识别中断状态，由用户选择继续、核实后重试未知工具或终止本轮。

**压缩后还能查看完整对话吗？**

可以。`checkpoint.json` 保存模型工作历史；`thread.jsonl` 始终追加完整原文。压缩只替换工作历史。前端分页读取固定范围的完整原文，加载期间缓冲实时事件，再按事件水位去重。

**接入很多 MCP 工具，会全部塞进模型上下文吗？**

发现与加载分开：先调用 `search_tool_candidates(description, keywords, topk=3)`，本地 BM25＋E5 向量检索、RRF 融合只返回候选的工具名、服务名、简短描述及是否已激活；模型看过结果后，再调用 `get_tool_schema(names)`，一次选择 1～10 个工具，只为尚未激活的工具返回引用，不再加载所有候选。

DeepSeek / Anthropic 使用原生延迟加载模式：完整目录及顺序在本轮冻结，MCP 标记 `defer_loading=true`，内置工具与两个发现工具常驻。`get_tool_schema` 返回所选工具的 `tool_reference`，由接口展开定义，下一次模型请求才能使用该工具。完整目录仍通过 HTTP 发送；非原生 Provider 则在确认加载后的下一次请求中展示完整 Schema。候选搜索本身不改变可见 Schema、不占用已加载额度。

`search_tool_candidates` 接收两个必填参数：`description` 用于“本轮原始用户输入＋描述”的语义检索；`keywords` 是 1～3 个关键词，只供 BM25 词面匹配，例如服务名、工具名或参数名。两路用 RRF 融合，关键词不是必须全部命中的硬过滤。语义模型不可用时明确降级为 `keyword_only`。例如先搜索：

```json
{"description": "读取 GitHub 问题的详情及讨论，定位用户反馈的故障", "keywords": ["github", "get_issue", "comments"]}
```

可选参数 `topk` 控制本次最多返回多少候选，范围 1～10。省略时使用 `[tool_search].top_k`，默认 3；结果不合适时，模型可以调整检索词或传入 `"topk": 10` 扩大候选范围。它不扩大白名单，不自动加载定义，也不修改后续调用的默认值。

看到候选后，调用 `get_tool_schema({"names":["github__get_issue","github__list_comments"]})`；确认加载成功，下一步再调用业务工具。不能跳过候选搜索，也不能把首次搜索与猜测候选的加载放在同一模型回复中。重复名称自动去重；当前上下文已激活的工具只返回 `already_loaded`，不重复返回引用。超出 Schema 预算的工具不加载。搜索和加载均不授予执行权限。

关键词去掉首尾空白后每项为 1～100 字符，描述最多 2000 字符。候选及激活列表随检查点保存；压缩保留近期必需的真实加载记录，并从激活列表移除已丢弃引用的工具，下次需要时可以重新加载。旧 `search_tool` 不再注册；冻结旧工具定义的中断 Run 仍按原规则拒绝续跑，可终止旧 Run 后开始新任务。详见[渐进式 MCP 工具加载](docs/MCP-Progressive-Loading.md)。

**加载工具或 Skill，就获得执行权限了吗？**

没有。Skill 提供流程说明，工具搜索只发现定义。实际操作仍经过参数校验、权限审批、路径复核、执行意图保存和结果提交。

## 一次任务的执行主线

```mermaid
flowchart TD
    UI[TUI / CLI 输入] --> IPC[WebSocket · JSON-RPC]
    IPC --> SM[SessionManager：保存输入，登记后台任务]
    SM --> R[Runner：准备 Context，装配组件]
    R --> L[AgentLoop：ready → llm → tools]
    L --> C[请求前预算检查，必要时摘要旧历史]
    C --> P[Provider 调用模型]
    P --> D{模型回复}
    D -->|业务工具| T[校验 → 审批 → 保存意图 → 执行 → 保存结果]
    T --> L
    D -->|finish| F[提交完整回复与终态，通知前端]
    L -.提交边界.-> CP[检查点 + 完整历史]
    T -.进度与审批事件.-> B[EventBus → 广播器 → 前端]
```

普通执行与恢复使用同一条 Loop。`context.run` 是唯一执行状态来源；Runner 负责组装和收尾，Loop 通过注入的组件管理上下文、工具批次、预算和保存。

**同一回复中的工具会并行吗？**

`read_file`、`list_dir`、`find_files`、`search_text` 在工作区内且无需审批时，每组最多 3 个并行执行。按模型声明顺序分组，整组结束后才处理下一组；写入、编辑、Bash、MCP 和修改运行状态的工具保持串行。例如 `read(A), read(B), edit(A), read(C)` 会先并行读取 A/B，编辑结束后再读取 C。

每个结果完成就单独保存；模型工作历史按声明顺序排列，完整 `thread.jsonl` 保留实际完成时追加的原文。游标后也可能存在已完成工具，恢复会复用其结果。Ctrl+C 不再启动下一组，等待已启动组结束后保存中断；真正取消后仍未提交的调用沿用 `unknown` 确认流程。详见[只读工具受控并行](docs/Parallel-Read-Tools.md)。

| 职责 | 代码入口 |
| --- | --- |
| 会话、锁、Core 持有的后台任务 | [session/manager.py](./src/kama_claude/core/session/manager.py) |
| 上下文准备、依赖装配、运行收尾 | [runner.py](./src/kama_claude/core/runner.py)、[assembly.py](./src/kama_claude/core/assembly.py) |
| 阶段推进、模型回复与结束判断 | [loop.py](./src/kama_claude/core/loop.py)、[finish.py](./src/kama_claude/core/tools/builtin/finish.py) |
| 工具批次、恢复游标、逐工具保存 | [tools/batch.py](./src/kama_claude/core/tools/batch.py)、[tools/invocation.py](./src/kama_claude/core/tools/invocation.py) |
| 原子快照、完整历史、恢复决定 | [checkpoint/](./src/kama_claude/core/checkpoint/)、[session/store.py](./src/kama_claude/core/session/store.py) |
| 统一 Provider、受管重试和累计预算 | [llm/](./src/kama_claude/core/llm/)、[run_budget.py](./src/kama_claude/core/run_budget.py) |
| 重复读取与短循环保护 | [progress.py](./src/kama_claude/core/progress.py)、[工具批次入口](./src/kama_claude/core/tools/batch.py) |
| 估算、近期保留、摘要候选与提交 | [compact/](./src/kama_claude/core/compact/) |
| 规则、自动记忆、全局 Skill 加载 | [memory/](./src/kama_claude/core/memory/)、[skills/](./src/kama_claude/core/skills/) |
| MCP 连接、目录哈希、混合检索 | [mcp/](./src/kama_claude/core/mcp/)、[discovery/](./src/kama_claude/core/discovery/) |
| 子 Agent、额度、有界等待、成果交接 | [subagent/](./src/kama_claude/core/subagent/)、[agents/](./src/kama_claude/core/agents/) |
| 工作区、审批、文件与命令工具 | [workspace.py](./src/kama_claude/core/workspace.py)、[permissions/](./src/kama_claude/core/permissions/)、[tools/builtin/](./src/kama_claude/core/tools/builtin/) |
| TUI、通信协议、事件与 Trace | [tui/app.py](./src/kama_claude/tui/app.py)、[transport/](./src/kama_claude/core/transport/)、[events/](./src/kama_claude/core/events/)、[trace/](./src/kama_claude/core/trace/) |

## 启动

需要 Python **3.12** 和 uv，支持 Windows、macOS、Linux。以下命令从本仓库根目录执行，Core 启动目录成为本轮固定 workspace。用于其他仓库时，在已安装本包的环境中从目标目录启动 Core。命令工具默认使用本机 Docker 的 Linux 容器；显式选择 host 后端时，Windows 使用 cmd。

```text
uv sync
```

在启动目录创建 UTF-8 `.env`，填写实际密钥和当前接口可用的模型名：

```dotenv
DEEPSEEK_API_KEY=你的密钥
KAMA_LLM_DEFAULT_MODEL=你的DeepSeek模型名
```

当前 Core 默认装配 `DeepseekProvider`，走 Anthropic 兼容接口。请显式设置模型名，配置类中的历史默认值仍是 Claude 示例。Anthropic、OpenAI 适配器可以通过代码注入；使用 OpenAI 还需安装 `openai` SDK，目前没有 Provider 切换配置项。

分别打开两个终端：

```text
uv run kama-core
uv run kama-tui
```

默认连接 `127.0.0.1:7437`。TUI 启动后选择历史会话或新建会话；`Ctrl+O` 切换会话。快捷键如下，CLI 的 Ctrl+C 行为见下文。

| TUI 快捷键 | 行为 |
|---|---|
| `Ctrl+C` | 请求有序停止当前 Run，留在会话中。正在执行的模型或工具调用先结束并保存结果，再停止；尚未开始的工具不执行。检查点保留，可确认继续。 |
| `Ctrl+W` | 离开当前会话，返回会话选择页；任务继续在 Core 后台运行，不发送停止或关闭请求。 |
| `Ctrl+Q` | 等待当前调用完成及 Run 收尾，关闭当前会话后退出 TUI；没有选中会话时直接退出，不关闭后台其他会话。 |

等待审批时停止不会执行工具，恢复后重新审批。主、子 Agent 共用有序停止信号，已开始的调用仍受原有超时和 Run 预算限制；调用自身超时或 Core 强制退出仍可能产生未知副作用，需先核实。关闭会话保留完整历史，但不能继续该会话。网络错误或保存失败时，不会假装关闭成功。Core 终端的 Ctrl+C 仍走原来的进程关闭与取消收尾。

CLI 调试同样需要 Core：

```text
uv run kama ping
uv run kama run --goal "读取 README.md，解释项目执行主线"
uv run kama chat
```

`run` 会先创建一次性会话并打印会话 ID，再订阅该会话的主任务与子任务审批。按屏幕提供的 `y/n/a/d` 选项回答，只有当前请求允许的选项有效；无审批输入时拒绝操作。`chat` 支持相同审批。断线或本轮中断时停止输入等待、显示原因与会话 ID，可在 TUI 中恢复；Ctrl+C 仅断开 CLI，Core 已登记的任务继续运行。chat 的 EOF 保留原来的关闭会话行为，屏幕会先显示关闭提示。

后台管理可用 `uv run kama core start/status/stop`。启动最多等待 15 秒，必须收到属于本次启动进程或其子进程的 `core.ping` 才报告成功；启动日志保存在 `~/.kama/logs/core-startup.log`。PID 文件记录实际 Core 的 PID、创建时间、解释器和端点，Windows 不再用 `os.kill(pid, 0)` 探活。`stop` 校验身份后发送 `core.shutdown`，走检查点、子任务、MCP、连接和 Trace 的原有收尾链，确认退出后才删除记录；超时不会强制杀死进程。旧的纯数字 PID 文件不能证明进程身份，会明确拒绝使用：确认旧 Core 已退出后再删除旧记录、重新启动。前台 Core 仍使用 Ctrl+C 停止。

## 代码仓库探索：先定位，再阅读

模型可以根据任务组合以下工具，不会自动创建搜索子 Agent：

```text
list_dir / find_files → search_text → get_file_outline → read_symbol / read_file
```

`SearchSymbolTool` 保留实现，但不再默认注册给主 Agent 或子 Agent；按文件定位后，通过大纲获取符号名再阅读源码。

| 工具 | 适合的问题 | 返回及下一步 |
|---|---|---|
| `list_dir` | 大致有哪些目录？ | 有界目录树，深度边界标记未展开 |
| `find_files` | 某类文件在哪里？ | glob 匹配路径，再搜索内容或查看大纲 |
| `search_text` | 哪些文件或行包含这段文字？ | `files` 返回匹配文件与匹配行数；`matches` 返回行号和短上下文 |
| `get_file_outline` | 这个文件定义了什么？ | 定义名称、类型、签名、首尾行及文件哈希，不返回正文 |
| `read_symbol` | 这个函数具体怎么实现？ | 源码页、文件哈希和续读行号；同名歧义要求明确选择 |
| `read_file` | 查看文本或本地图片 | 文本带行号和 `next_start_line`；图片作为视觉内容返回模型 |

`read_file({"path":"screenshots/game.png"})` 会读取 PNG、JPEG、WebP 或 GIF 并把真实图片附在工具结果中，模型才能直接看图。图片输入限制为 5 MiB、2,000 万像素，长边最多缩到 1,536 px，发送图片不超过 1 MiB；GIF 只取首帧。图片不支持按行参数，也不自动生成截图。需要支持视觉输入的模型：当前 DeepSeek 适配识别 Flash 与官方对应的 Claude 别名，Pro/Opus 别名会明确拒绝；其他 Provider 需自行配置视觉模型。[DeepSeek 图片兼容说明](https://api-docs.deepseek.com/guides/anthropic_api/)。

基础提示明确要求优先使用匹配的文件、搜索、编辑和图片读取工具；运行程序、测试或没有对应专用工具时再使用 `bash`。长任务给出简短可见进展，完成要求及必要验证后使用 `finish`，避免继续增加可选工作。Windows Python 子进程默认 UTF-8；命令超时会保留已捕获输出，副作用不确定时仍需用户核实。具体实现和限制见 [S13 图片读取说明](https://github.com/6xiaoming6/KamaClaude/blob/s13/docs/S13-代码仓库探索工具.md#9-图片读取与长任务的小优化)。

示例工具参数：

```json
{"pattern":"handle","path":"src","output_mode":"files"}
```

```json
{"path":"src/service.py"}
```

```json
{"path":"src/service.py","name":"Service.handle","max_lines":100}
```

`read_symbol` 续读时传上次的 `next_start_line` 和 `expected_hash=file_hash`，文件变化返回 `conflict`。所有行号从 1 开始，结束行包含在范围内。工具返回中的路径相对 `root`，调用时需要组成对应的完整或工作区相对路径。

符号提取共用 [symbols.py](./src/kama_claude/core/tools/symbols.py) 的读取、预算和结果处理，各语言规则独立放在 [syntax/](./src/kama_claude/core/tools/syntax/)。新增语言不改变 Agent 主循环或审批链路：

| 语言 | 常见文件 | 支持的主要定义与限定名 |
|---|---|---|
| Python、JS/JSX、TS/TSX | `.py`、`.js`、`.jsx`、`.ts`、`.tsx` 等 | 保留装饰器、类、函数、方法、箭头函数、接口和类型定义；如 `Service.handle` |
| C++ | `.cpp`、`.cc`、`.cxx`、`.C`、`.h`、`.hpp`、`.hh`、`.hxx`、`.ipp`、`.tpp` 等 | 类/结构体、枚举、普通函数及声明、构造/析构、常见运算符、模板和别名；如 `demo::Store::get` |
| Java | `.java` | 类、接口、枚举、record、注解类型、方法和构造器；如 `Service.API.fetch` |
| Rust | `.rs` | struct/union、enum、trait、类型别名、函数及 impl/trait 内方法；如 `demo::Store::get`，连续属性包含在读取范围内 |
| Go | `.go` | 普通函数、接收者方法、结构体、接口及方法、具名类型和别名；如 `Store.Get`，支持指针和泛型接收者 |

结果继续使用 `class/function/method/interface/type/enum` 六种类型：struct/union 归为 `class`，Rust trait 归为 `interface`，构造器归为 `method`。C++/Rust 使用 `::` 分隔作用域，其余使用 `.`；Java 包名和 Go 包名不添加到文件内限定名中。C++ 命名空间、Rust 内联模块用于限定子定义，不额外生成模块记录。重载、声明与定义或多个 trait 实现可能返回相同限定名，需按候选的 `start_line` 明确选择；同一行内仍无法区分的同名定义继续报告歧义。

这些是语法级导航，不解析导入、头文件、继承关系或运行时类型，不展开 C++ 宏和 Rust 宏，也不提供引用查询。C++ 类外限定函数仅在同文件存在对应类型声明时进一步归为方法；复杂声明或解析不完整时，结合 `search_text` 和 `read_file` 核对源码。能力测试使用真实语法包，不等于编译通过或真实模型任务效果验证。

符号工具及结构化查找、搜索结果最多 50 KiB。按完整记录或整行源码限长，保留有效 JSON。因输出限额移除记录时，`omitted_records` 给出省略数量。结果仍计入模型输入预算。目录扫描沿用忽略规则、不跟随链接，受 5 秒、20 MiB 读取和 20,000 条目录项预算约束。符号解析每文件最多 1 MiB。`truncated=true` 表示需要缩小范围。部分扫描的空结果仅表示在已扫描范围内没有找到符号。未支持语言继续使用文本工具。

安装运行 `uv sync --inexact` 可保留当前环境已有可选依赖。Tree-sitter 运行时约束为 `>=0.25.2,<0.26`，规避在位置属性读取中复现的 0.26.0 原生内存错误，并验证了现有 Bash 解析。新增工具和 Schema 变化仍受冻结定义校验约束：升级前先完成或终止旧中断 Run，不自动替换其工具目录。

## 上下文、记忆与 Skill

- **固定前缀**：基础/角色提示＋全局用户 `AGENTS.md`＋项目用户 `AGENTS.md`，同一 Run 内冻结；完整允许工具目录与顺序同样冻结；非原生兼容模式的可见子集可按需变化，恢复使用保存值。
- **自动记忆**：全局 `AGENTS.auto.md` 和项目 `MEMORY.md` 索引通过标准上下文消息注入，不写入完整对话。普通步骤复用快照；真正采用摘要后刷新并与候选历史一起提交。主题详情通过 `memory_read` 按需读取，`memory_write` 维护自动信息和项目主题。
- **输出入口限长**：普通工具正文超过 2,000 行或 50 KiB 时，先归档已经捕获的全文，再把开头和末尾的省略提示放进工作历史。提示给出归档路径及省略的行数和字节数。输出整理失败会中断，已完成工具不重跑。
- **请求前估算**：使用有效的上次实际输入＋输出 Usage，加上新增部分 UTF-8 字节数除以四向上取整；前缀改变则重新全文估算。没有 tokenizer 或动态阈值校准。
- **历史摘要**：默认有效上下文窗口为 1M，输入估算达到其中 80%（约 800K）时尝试一次；优先保留最近三轮，工具调用与结果不可拆开。旧历史合并成一份六节结构化摘要，校验后才保存。`/compact` 与自动入口共用规则，未达阈值不调用摘要模型。
- **服务端超限恢复**：自动摘要开启且本步尚未收到流式正文时，明确的 API 上下文超限会触发一次应急压缩。只发送缩小后的旧历史给摘要模型，长工具结果用短预览和归档路径表示。摘要输入仍超限时，从摘要输入中移除最旧的完整轮次或工具交互，最多尝试三次。候选通过校验和检查点提交后，在原 Step 重试一次。正式请求再次超限或压缩未成功时，以 `context_window_exceeded` 中断。
- **Skill**：只从 `~/.kama/skills/<name>/SKILL.md` 加载。system prompt 简列可用名称和描述，要求相关任务先调用 `load_skill(name)`；工具描述不携带目录，正文按需进入工作历史。也可输入 `/review src`。每个 Run 最多一个活动 Skill，目录随 system 冻结，正文随检查点保存，压缩后按需补回。内置 review、summarize、orchestrate、init、github-issue-fix 示例；首次使用及升级时只补齐尚未安装的新名称，不覆盖用户内容，也不恢复主动删除的示例。

旧 `context.md`、`notes.md` 不再自动读取或迁移；已删除 `note_save`、`/memory` 和 `memory.inspect`。用户维护的 `AGENTS.md` 对内置写入工具只读。Skill 不覆盖基础 system，不扩大工具白名单。

修复 Issue 可在新一轮输入：

```text
/github-issue-fix 修复以下问题：……（附复现步骤、预期行为及相关限制）
```

也可调用 `load_skill({"name":"github-issue-fix"})`。该 Skill 按“验收清单 → 根因定位与修复前复现 → 最小修改 → 对照与回归验证 → 补丁审查和证据化回复”组织任务。普通 `finish` 仍只结束回复，不代表缺陷验收通过；受阻时必须如实报告。具体复盘和使用边界见 [GitHub Issue 修复 Skill](./docs/GitHub-Issue-Fix-Skill.md)。

## 配置与默认参数

默认按“全局 `~/.kama/config.toml` → 项目 `.kama/config.toml` → 环境变量”覆盖；`.env` 不覆盖已有系统环境变量。设置 `KAMA_CONFIG` 时只读取指定 TOML，再应用环境覆盖。解析入口见 [config/](./src/kama_claude/core/config/)。

提供两个完整列出上下文份额的配置，内建默认值采用 1M：

| 配置 | 用途 | 有效窗口 | 摘要触发线 | 近期原文上限 | 单次输出 / 摘要上限 | 摘要软目标上限 |
|---|---|---:|---:|---:|---:|---:|
| [context-256k.toml](./configs/context-256k.toml) | 日常代码阅读、修改、验证 | 262,144 | 209,715 | 65,536 | 16,384 / 16,384 | 8,192 |
| [context-1m.toml](./configs/context-1m.toml) | 需要大量上下文的长任务 | 1,048,576 | 838,860 | 209,715 | 32,768 / 32,768 | 8,192 |

在项目根目录用 PowerShell 选择一个配置，再启动 Core：

```powershell
# 日常使用
$env:KAMA_CONFIG = (Resolve-Path .\configs\context-1m.toml).Path
uv run kama-core

# 停止 Core 后，可切换到长任务配置再启动
$env:KAMA_CONFIG = (Resolve-Path .\configs\context-1m.toml).Path
uv run kama-core
```

绝对的 `KAMA_CONFIG` 路径也可用于从其他工作目录启动 Core。显式选择后不会合并原来的全局或项目 TOML；需要的 MCP 等配置应写入选中的文件，凭据仍通过环境变量提供。`KAMA_COMPACT_*` 等环境变量优先于文件中的值，比较两个配置时应清除不需要的同名覆盖。切换需重启 Core，不会自动切换模型；1M 配置只适用于实际支持该窗口的模型。两档均保留相同的工具输出字符限制，以及约 512 / 1K 的自动记忆和约 10K 的 MCP Schema 额度。

下方展示内建默认值（1M）：

```toml
[agent]
max_steps = 0             # 0 不限步数，仍累计 Step 并保存在检查点中
max_run_seconds = 1800    # 30 分钟；0 关闭累计时间限制
max_total_tokens = 0      # 整棵任务树累计 Token 上限，0 关闭
repeat_failure_limit = 5
no_progress_limit = 5     # 只读调用模式重复上限；0 关闭，启用范围 4～20

[compaction]
auto_threshold = 0.8      # 0 关闭自动摘要，硬预算检查仍生效
context_window_tokens = 1048576   # 默认使用 1M；不能超过模型实际窗口
output_reserve_ratio = 0.03125    # 1M 下单次输出最多 32K
safety_margin_ratio = 0.02
keep_recent_turns = 3
recent_history_ratio = 0.20       # 1M 下近期原文最多约 200K
summary_max_ratio = 0.03125       # 摘要硬上限 32K
summary_target_ratio = 0.0078125  # 摘要软目标最多 8K

[subagent]
max_active = 2
max_total = 6

[permission]
timeout_s = 300          # 给用户留出查看命令和编辑内容的时间

[memory]
global_auto_ratio = 0.0005
project_index_ratio = 0.001

[tool_search]
max_loaded_schema_ratio = 0.01  # 1M 下约 10K，不会默认注入所有 MCP Schema
```

Run 的累计执行时间包含模型、工具和审批等待；恢复不重置原 Run 的预算。普通模型调用、自动摘要与子 Agent 的模型请求纳入整棵树的共享预算，手动压缩单独记用量。

所有上下文额度按 `context_window_tokens × ratio` 即时推导，不另存固定 Token 配置。默认有效窗口为 1M，另保留 256K 预设供切换；这是应用层上限，不改变服务端支持的最大窗口，模型实际窗口较小时必须相应调小。自动摘要在有效窗口的 80% 触发，`0` 关闭自动摘要但保留硬预算检查；默认普通输入硬预算扣除 3.125% 输出预留和 2% 安全余量。摘要请求独立扣除 3.125% 摘要输出上限和相同安全余量。软阈值不是强制裁切线，摘要失败但未超过硬预算时仍可继续。

近期原文使用当前 `recent_history_ratio` 的额度，默认 1M 预设为窗口的 20%，256K 预设为 25%，优先保留最近三轮；固定 system、用户规则、工具定义和自动记忆按实际估算占用扣除，剩余空间不足时进一步缩小近期额度，完整工具配对不可拆开。用户规则不静默截断，放不下会明确失败。

摘要继续使用六节结构。默认软目标取“窗口的 0.78125%”与“被摘要旧历史的四分之一”中的较小值；API 上限为窗口的 3.125%，不要求用满。空摘要、截断或缩减不足仍不采用。以默认 1M 为例：触发线 838860，近期额度最多 209715，摘要软目标最多 8192、输出上限 32768，普通输出预留 32768，安全余量 20972，普通输入硬预算 994836 Token。两套预设各自提供配套比例；切到 256K 后摘要会更早发生，也可能增加摘要请求和历史前缀缓存重建，需结合任务完成率、实际用量和缓存统计评估。

`KAMA_COMPACT_WINDOW_TOKENS` 指定窗口；`KAMA_COMPACT_OUTPUT_RATIO`、`KAMA_COMPACT_SAFETY_RATIO`、`KAMA_COMPACT_RECENT_RATIO`、`KAMA_COMPACT_SUMMARY_RATIO`、`KAMA_COMPACT_SUMMARY_TARGET_RATIO` 覆盖对应比例。自动记忆用 `KAMA_MEMORY_GLOBAL_AUTO_RATIO`、`KAMA_MEMORY_PROJECT_INDEX_RATIO`；MCP 加载额度用 `KAMA_TOOL_SEARCH_MAX_LOADED_SCHEMA_RATIO`。比例必须有限且在 0 与 1 之间，合计必须给固定提示留空间，触发线也须给摘要输出留余量。

升级时移除旧的 `output_reserve_tokens`、`recent_token_budget`、`summary_max_tokens`、`global_auto_tokens`、`project_index_tokens`、`max_loaded_schema_tokens` 及对应旧环境变量；检测到旧字段会明确提示迁移，不静默混用。自动记忆保持精简的小比例；缩小窗口后，超额的自动文件需精简或调高比例，不会被自动截断。配置加载需重启 Core。新 Run 的 MCP Schema 额度按比例推导后随检查点冻结，旧 Run 续跑保留已提交限制；步数和累计 Token、时间限额也保持原有恢复语义。

普通工具文本固定最多 2,000 行且不超过 50 KiB（UTF-8 字节，包含截断提示），与模型窗口大小无关。结构化搜索结果按完整记录限长，保留 JSON 格式。旧配置 `tool_result_limit`、`tool_result_keep` 和环境变量 `KAMA_COMPACT_TOOL_LIMIT`、`KAMA_COMPACT_TOOL_KEEP` 已不生效。Bash 仍在采集端最多捕获 64 KiB，归档可回读的是已捕获的部分。累计 Token 和执行时间继续独立配置。

以上默认面向代码阅读、局部修改和测试验证。步数暂不设上限，但正常完成、取消、30 分钟执行时间、重复失败及无进展保护仍会结束本轮。TOML 或 `KAMA_MAX_STEPS` 设置正整数可重新启用步数限制，负数无效。主、子 Agent 沿用本轮冻结的限制，恢复不会因更改配置而重置旧 Run 的预算。

TUI 在每次模型回复旁只显示输入 Token、输出 Token、缓存命中率和回复后的上下文占用。流式阶段使用 Usage 锚点或字节估算，并用 `≈` 标记；结束后改用 API 真实 Usage，输出包含服务端统计的工具参数及思考用量。缓存命中率为“缓存读取 / 总输入”，占用率为“本次总输入＋当前回复输出 / Core 配置窗口”，缓存输入不重复相加。生成期间只能估算已收到的可见文本，未收到的思考与工具参数在最终 Usage 到达后校正；旧累计预算行不再展示，预算记账、停止和重试提示仍保留。

重复失败保护处理连续相同错误；无进展保护检测文件读取、查找、文本搜索及`get_file_outline`、`read_symbol`中连续重复且结果不变的调用，支持长度 1～3 的短循环。重复 3 轮时提醒模型改变方法，默认 5 轮时以 `no_progress` 停止本轮；至少等模型看到提醒后的下一 Step 仍重复才停止。同一查询结果变化、写入或其他工具调用会清空观察窗口，子 Agent 等待不纳入此检测。该机制不判断任务语义，其他形式的循环仍依靠 Step、时间及 Token 上限。

`no_progress_limit` 可通过 `KAMA_AGENT_NO_PROGRESS_LIMIT` 覆盖。限制与指纹随 Run 检查点保存，恢复不重置；新 Run 重新计数，旧 Run 缺少该字段时保持关闭。工具结果未知时不自动重试，仍需用户核实。

MCP 支持标准 stdio 和 Streamable HTTP。HTTP 配置示例需要替换为真实端点：

```toml
[[mcp.servers]]
name = "remote"
transport = "streamable-http"
url = "https://your-mcp-server.example/mcp"

[tool_search]
enabled = true
top_k = 3
max_loaded_schema_ratio = 0.01
# model_path = "C:/models/multilingual-e5-small"
```

使用 `uv sync --extra retrieval` 安装本地 E5 和 `sqlite-vec`。模型目录留空时首次下载并缓存；指定目录时离线读取。向量存入现有 SQLite 文件的 `vec0` 表，按当前 Run 白名单执行原生精确 Top-K 查询，只把近邻返回给 Python。有效旧向量随查询迁移，检索文本和模型指纹未变时复用。依赖、模型或向量库不可用会明确降级为 `keyword_only`。工具目录在启动和重新连接时同步，完整列表拉取成功后按定义哈希事务更新。

## Run 级 Docker 命令沙箱

`bash` 默认使用本机 Docker 的 Linux 容器。在仓库根目录先启动 Docker Desktop 的 Linux 引擎，再显式构建开发镜像：

```powershell
docker build -t kamaclaude-sandbox:py312-node24 -f docker/sandbox/Dockerfile docker/sandbox
uv run kama-core
```

镜像包含 Python 3.12、pip、pytest、Node.js 24、npm、Git 和 Bash。运行时不自动拉取或构建镜像；Docker 不可用就明确失败，不会偷偷执行宿主命令。需要本机执行时显式配置 `KAMA_EXECUTION_BACKEND=host`，重启 Core 后对新 Run 生效。

每个 Run 第一次实际执行 Bash 时创建一个容器，后续通过 `docker exec` 复用。仅把本轮工作区挂载为 `/workspace`，非 root、只读根文件系统，提供有限的可写 `/tmp` 和用户目录。默认 2 CPU、2 GiB 内存、128 个进程，使用 `none` 网络，不映射端口、不挂 Docker socket。创建时遮蔽根目录已有 `.env` 与 `.env.*`，保留 `.env.example`，宿主原文件不变。

需要下载依赖或访问远程服务时，模型显式调用 `bash(command=..., require_network=true, network_reason="下载测试依赖")`。后端先检查命令权限，再单独请求“允许当前 Run 联网 / 拒绝联网”；`full` 也不能跳过联网审批。批准后，同一容器切换到 bridge，保留之前的文件和依赖，直到本轮容器销毁。授权覆盖整个容器，包括其后台进程，不是单条命令或域名白名单。拒绝或超时不执行这条命令；网络错误不会自动开放网络或自动重试。

命令每次从 `/workspace` 开始，`cd`、`export` 不跨调用保留；工作区文件、用户安装依赖和临时文件可在容器存续期间复用。Runner 退出、异常或取消时回收；TUI 断线不结束 Run，也不销毁容器。超时或失联时销毁容器并保留未知结果确认，恢复使用新容器，不复活旧进程或恢复联网授权。新 Run、子 Agent 的独立 Run 均默认断网。配置、限制和阅读入口见 [Docker 沙箱说明](./docs/Docker-Run-Sandbox.md)。

```toml
[execution]
backend = "docker" # host 为显式本机执行

[execution.docker]
image = "kamaclaude-sandbox:py312-node24"
cpus = 2
memory_mb = 2048
pids_limit = 128
```

## 文件、命令与审批

`write_file(path, content, mode)` 默认 `overwrite`，创建文件或覆盖全部内容。
`create` 仅在路径不存在时创建，已有目标返回 `conflict`。
`append` 要求已有 UTF-8 文件，按传入文本追加，换行由调用者提供，写后文件仍限 1 MiB。
`edit_file` 用于替换文件中唯一匹配的一段旧文本。

`write_file` 和 `edit_file` 在执行前把批准的实际路径和前后内容哈希写入检查点。
继续中断 Run 时，内容符合预期就补记完成，仍是原内容就自动重试。重试复用原调用的批准，目标变化、策略明确禁止或内容冲突都会结束该 Run。Bash 等缺少可验证文件意图的操作仍按未知结果流程处理。

按 `Ctrl+P` 切换当前会话的审批模式，顶部显示 Core 确认的实际模式，`Esc` 关闭选择框。模式弹窗和 WebSocket 连接使用独立的 Worker 组，切换时连接和请求继续运行。

| 操作 | ASK（默认） | APPROVE | FULL |
|---|---|---|---|
| 工作区内读取、搜索 | 允许 | 允许 | 允许 |
| 工作区内写入、编辑 | 询问，可授权同工具操作同文件 | 允许 | 允许 |
| 工作区外读取 | 单次询问 | 允许 | 允许 |
| 工作区外写入、编辑 | 单次询问 | 单次询问 | 允许 |
| 完整解析的普通命令 | 按命令允许规则 | 允许 | 允许 |
| 高危、无法分析或要求询问的命令 | 按现有命令规则，未允许则询问 | 单次询问 | 允许 |
| 其他已开放工具（含 MCP） | 沿用各工具策略 | 默认允许 | 允许 |
| 明确禁止的操作 | 拒绝 | 拒绝 | 拒绝 |

ASK 下的文件授权键仍是“会话＋工具＋后端实际文件路径”，不匹配原始字符串或父目录。所有模式执行前都重新解析路径，目标变化则拒绝。明确禁止包括工具策略、持久拒绝和可识别的命令禁止规则；用户 `AGENTS.md` 只读保护、工具白名单、Run 预算和未知结果恢复确认不会因切换模式失效。

Bash 按实际后端独立判断：Docker 始终使用 Bash AST，包括 Windows 宿主；host 模式在 Windows 使用保守 cmd 解析，其他平台使用 Bash AST。ASK 下只有完整解析且所有命令匹配允许规则时才自动允许，默认允许规则为空。APPROVE 额外保留高危询问：删除、格式化、权限修改、终止进程、危险 Git 操作，以及解释器执行脚本、嵌套 Shell 等无法分析内容的调用；普通允许规则不能盖过该检查，显式询问规则也仍有效。该列表是保守分类，不能识别任意程序内部的危险行为；FULL 仍检查可识别的禁止规则，但不会因为无法解析而询问。

模式保存在 `PermissionManager.session_premission_modes`，只在当前 Core 内存中生效；主、子 Agent 共用所属会话模式。断线重连保留，切换会话同步对应模式，关闭会话清除，Core 重启默认恢复 ASK。切换只影响后续工具调用，已发出的审批仍需按原选项回答，正在执行的工具不会被撤回。模式通过 `session.set_permission_mode` 修改，并向同一会话的前端广播；不写入检查点或模型参数。

审批与隔离是两层：Docker Bash 受容器边界限制，host 模式是明确的宿主执行。Docker 联网另行审批，不受三种命令审批模式放行；批准联网仍不能绕过明确禁止的命令。工作区内的真实文件仍能被获批命令修改或删除；远程 MCP 的能力不由本地容器约束。文件工具对 `AGENTS.md` 的保护不等于容器内 Shell 对该文件只读。批准 bridge 联网后仍可能访问可达的局域网服务或上传工作区内容；Core 的模型请求和 MCP 连接不受 Bash 容器断网影响。

## 子 Agent 协作

采用“多个只读助手＋前台修改任务”的轻量分工。默认 `explorer` 定位代码；`planner`、`reviewer` 提供只读分析；`executor` 实施修改并验证，只能前台执行。自定义角色也按与父白名单交集后的工具范围检查，包含 Shell、写记忆、写文件、派生能力或未知工具的角色不能后台运行。权限审批继续生效；这是协作约束，不是系统沙箱。

模型通过以下工具协作（以下为工具参数示意）：

```text
spawn_agent(description="检查连接处理", prompt="目标、范围、约束、证据和完成条件",
            subagent_type="explorer", run_in_background=true)
agent_result(run_ids=["child-one", "child-two"], wait_s=10)
agent_cancel(run_ids=["unneeded-child"])
```

以上 ID 需替换为 spawn_agent 返回的真实 Run ID。`agent_result` 一次查询 1～8 个 ID；已有结果立即返回，否则最多等到任意任务完成或超时。取消查询不取消子任务。取消子任务后仍需查询终态；父任务未收集完后台结果时不能 `finish`。父任务退出时清理自己的后代，单轮取消等待最多 2 秒，不承诺强制终止忽略取消的协程。

普通工具默认有 120 秒执行期限，部分工具另行指定。`spawn_agent` 不继承这个固定期限，前台等待由父子 Run 剩余时间、Token 和 Step 预算约束；取消仍传递到前台子任务。调用入口显式指定的工具超时仍优先，超时后继续保留未知副作用的保守语义。

角色从项目 `.kama/agents/`、用户 `~/.kama/agents/`、内建配置依次选择。精简目录进入 `spawn_agent` 描述，实例保存配置快照；恢复时角色定义指纹变化会被冻结 Schema 校验拒绝。未选择角色默认使用只读 explorer。

后台子任务结束后，完成事件进入直接父任务的轻量通知队列。在父任务下一次模型请求的准备边界，将未投递提醒合并追加到工作上下文：`子任务 <run_id> 已结束，状态为 success，请调用 agent_result 获取结果`。提醒不包含完整报告、不算真实用户输入、不写入完整对话；重复事件去重，已收集的结果不再提醒。队列及投递记录随检查点保存，不主动打断正在进行的模型请求，也不额外创建模型请求。

**预算按树共享**：每个 Run 的 `actual_tokens`、`estimated_tokens` 已包含所有后代；`child_actual_tokens`、`child_estimated_tokens` 表示其中的后代部分。自身用量为总量减后代部分。祖先只接收每笔请求的增量，不再次累加子任务报告。普通请求、自动摘要和每次重试都先检查各级余额、预留“输入估计＋输出上限”，提交根检查点后才调用模型；有效 Usage 替换预留，缺失、失败和取消保留估算占用。并发兄弟不能各自领取一份完整根预算。实际 Usage 可能超过估算，运行器会据此停止后续操作，不承诺账单绝不超过配置值。

任务数量默认同根同时 3 个、累计派生 8 个，包含前台、后台与嵌套任务；数量限制随新 Run 冻结。`max_steps` 仍为每个 Agent 的循环保护；执行时间按祖先墙钟剩余量约束，不叠加并行子任务耗时。`max_total_tokens=0` 仍表示关闭 Token 上限。

子 Run 在 `report.md` 外保存 `result.json`，包含真实终态、有限摘要、用量、来源和报告路径。缓存淘汰或 Core 重启后可从当前会话的运行目录重新查询，绝不自动重派。损坏记录明确报错。已完成且结果明确的子任务不会阻碍父任务续跑收集成果；没有完成记录的子任务树、结果未知的子任务及结果未知的 `spawn_agent` 仍拒绝自动恢复。

升级提示：`agent_result` 参数统一为 `run_ids` 列表，旧 `run_id` 参数不再接受；新增 `agent_cancel`，角色目录进入 Schema。先完成或终止旧中断 Run，不能绕过冻结工具校验。沙箱、worktree 和子 Agent 追问本轮未实现。

## 数据保存

| 默认路径 | 内容 |
| --- | --- |
| `~/.kama/sessions/<sid>/checkpoint.json` | 权威工作历史、Run 状态、工具游标、提示与预算快照 |
| 同目录 `thread.jsonl`、`meta.json` | 只追加的完整对话、导出的会话元数据 |
| 同目录 `runs/<run_id>/` | `events.jsonl`、`.tasks/`、长输出 `outputs/`、摘要副本；子 Agent 有 `report.md`、`result.json` |
| `~/.kama/AGENTS.md`、项目 `AGENTS.md` | 用户维护的全局/项目规则 |
| `~/.kama/AGENTS.auto.md` | Agent 维护的精简全局信息 |
| `~/.kama/projects/<project-id>/memory/` | `MEMORY.md` 索引与主题 Markdown；项目 ID 根据规范化项目路径生成 |
| `~/.kama/skills/` | 全局 Skill 目录 |
| `~/.kama/tool_catalog.sqlite3`、`~/.kama/models/` | 工具目录与向量缓存、默认 Embedding 模型缓存 |
| `~/.kama/policy.toml` | 旧策略的明确拒绝记录；当前会话授权只保存在内存 |
| `~/.kama/traces/daemon.jsonl`、`~/.kama/logs/` | Trace、Core/TUI 日志 |

`KAMA_SESSIONS_DIR` 可覆盖会话根目录。独立运行未绑定 Session 的 Runner 时，默认写入当前目录的 `runs/`。

启动日志只输出明确挑选的配置摘要，例如模型、步数、预算和 MCP 服务数量，不输出完整配置对象、请求头、环境变量值、MCP URL 或启动参数。JSON 日志使用真正的 JSON 序列化；引号、换行及异常堆栈会被转义，保持每条记录一行。这不是对任意业务消息或 Trace 内容的通用脱敏。

WebSocket 单条消息上限为 64 MiB，按 UTF-8 字节计量。`session.open` 返回历史首屏、`next_cursor` 和固定的 `history_end`。TUI 接着调用 `session.get_history` 分页加载完整快照，每页目标为 1 MiB 或 200 条消息。发送前发现 RPC 消息超限时返回 `-32033`。收到超限 WebSocket 消息时以 `1009` 关闭连接，结束该连接上等待中的 RPC。

## 通信保护与关闭

CLI 和 TUI 默认连接 `ws://127.0.0.1:7437/`，每条 WebSocket 文本消息承载一个 JSON 对象。地址与端口由 `KAMA_HOST` 和 `KAMA_PORT` 控制，Core 拒绝带 `Origin` 的浏览器握手。升级时先用旧版关闭运行中的 Core，再同时升级 Core 和 CLI／TUI。

服务端先校验请求、检查额度，再创建并登记 Task。普通请求默认每连接 8 个、全局 64 个；`permission.respond`、`core.ping`、`core.shutdown`、`session.interrupt` 与权限模式切换使用独立控制额度，每连接 2 个、全局 8 个。额度包含 handler 执行和等待响应写出；超额返回 `-32034 Server busy`，没有无限排队的请求 Task。

每条连接的 RPC 响应、事件和历史回放共用一个 `ConnectionSender`。实时广播快速入队，RPC 和回放等待各自的 `ws.send()` 完成。队列最多容纳 128 条消息、64 MiB 正文，包含发送中的消息。队列满、发送超过 5 秒或写入失败时，仅断开对应连接并结束发送等待。客户端重连后通过 `session.open` 同步已提交历史、执行状态和待审批请求。

Core 退出先停止新业务接入，已有连接仍能回答审批，普通请求返回 `-32035 Server shutting down`。Core 随后取消并保存业务 Run、关闭 MCP，再回收请求、发送器、WebSocket 连接与 Trace。请求取消等待、发送排空和关闭握手各有 2 秒等待上限。不配合取消的协程会被记录并再次取消。客户端断线时只回收该连接的 RPC，已登记的业务 Run 继续由 Core 持有。

请求 Task 与业务 Task 的区别见 [socket_server.py](./src/kama_claude/core/transport/socket_server.py)、[sender.py](./src/kama_claude/core/transport/sender.py) 和 [session/manager.py](./src/kama_claude/core/session/manager.py)。客户端接收回调仍按顺序执行，须快速返回；需要等待 RPC 的工作应安排到独立 worker。

## 验证与边界

```text
uv run pytest tests -m "not integration" -q
uv run ruff check src tests scripts
uv run mypy src
uv run python scripts/gen_protocol_doc.py --check
```

这里的 `integration` 标记专指付费模型测试；非付费命令仍覆盖真实 WebSocket、Core 进程重启、MCP JSON/SSE 与 TUI。Embedding 真实离线验证需配置 `KAMA_TEST_E5_MODEL_PATH`。测试数量和实测结果以运行输出为准；机制测试不代表真实代码修复成功率或 Prompt Cache 收益。

真实 Docker 用例要求引擎运行且开发镜像已经构建，缺少前置条件会明确跳过。可单独运行 `uv run pytest tests/integration/test_docker_sandbox.py -q`；其中包含少量公开 Python/npm 依赖下载，不调用模型 API。

测试守护进程最多等待 15 秒启动；进程提前退出时立即失败，报告 PID、退出码和最多 8 KiB 的 stderr 尾部。失败和测试结束都会回收进程，避免只留下笼统的启动超时。

当前边界：主 Agent 支持检查点恢复，未知副作用仍需用户核实；不恢复外部进程或未完成子任务树。子 Agent 在同一 Core 中运行，独立上下文、共享工作区，受根 Run 数量限制，通过 `agent_result(run_ids, wait_s)` 批量有界等待并交回报告，共享整棵任务树的 Token 上限。`finish` 不进行业务自动验收。长会话存储成本和真实任务评估仍是后续改进点。

协议以 [WIRE_PROTOCOL.md](./WIRE_PROTOCOL.md) 为准。历史学习资料见 [项目面试题](./docs/interview/01-项目面试题与参考答案.md)、[模拟面试](./docs/interview/02-模拟面试与复习清单.md)、[相关八股](./docs/interview/03-相关八股与连续追问.md)；阅读时对照当前源码。dev 独立维护总览和面试资料，阶段学习文档保留在对应分支。
