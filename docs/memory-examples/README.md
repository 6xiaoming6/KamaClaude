# 项目记忆文件示例

这是一套供阅读的样例，覆盖当前支持的四种主题类型。它不会被 Core 自动加载，也不会修改你的实际记忆。

所有文件的更新时间和来源都是演示值；`example-session / example-run` 不代表真实执行记录。主题内容用于展示适合记录的信息，不构成新的用户规则或执行授权。

## 目录

```text
memory/
├── MEMORY.md                  自动生成的精简索引
├── feedback_testing.md        feedback：反馈与纠正
├── project_decision.md        project：项目决策及其原因
├── reference_tracker.md       reference：后续可查阅的入口
└── user_learning_style.md     user：本项目相关的用户偏好
```

先看 [MEMORY.md](./memory/MEMORY.md)，再任选一个主题查看正文：

- [feedback_testing.md](./memory/feedback_testing.md)
- [project_decision.md](./memory/project_decision.md)
- [reference_tracker.md](./memory/reference_tracker.md)
- [user_learning_style.md](./memory/user_learning_style.md)

## 哪些内容会注入上下文

新 Run 默认读取 `MEMORY.md` 索引，不把四份主题正文全部放进提示。模型根据索引判断需要哪些详情，再调用：

```json
{
  "scope": "project",
  "key": "project_decision"
}
```

这是 `memory_read` 的参数。正文作为工具结果进入模型工作历史；`key` 不包含 `.md`。

例如维护这条主题时，模型可调用 `memory_write`：

```json
{
  "scope": "project",
  "key": "project_decision",
  "action": "upsert",
  "type": "project",
  "summary": "Docker 默认断网；用户批准后只开放当前 Run 容器的网络。",
  "content": "选择默认断网，以减少未经确认的外部访问；批准作用于整个 Run 容器，不是单条命令。新 Run、子 Run 和恢复运行需要重新申请。"
}
```

后端补充更新时间和真实 Session / Run 来源，并重新生成索引；模型不用自行编写这些元数据。

## 实际保存在哪里

```text
~/.kama/projects/<项目目录名>-<规范化项目根路径的哈希>/memory/
```

项目根优先识别 Git 仓库根，否则使用固定 workspace。这里的 `memory/` 仅模拟上述目录，不需要复制到项目根目录。

全局自动信息是另一个文件 `~/.kama/AGENTS.auto.md`。用户维护的全局和项目 `AGENTS.md` 也不属于这套主题文件，不应放进 `memory/`。

## 主题文件的格式

每份主题都按下面的固定格式保存，标题必须与文件名一致：

```markdown
# project_decision

- 摘要：一行简短概要
- 类型：project
- 更新时间：2026-11-21T10:00:00+08:00
- 来源：example-session / example-run

---

这里开始是 Markdown 正文，可以包含标题、列表和代码。
```

文件头字段、顺序和分隔线用于程序解析，不要随意更名。类型支持 `user`、`feedback`、`project`、`reference`；摘要最多 160 字符，工具单次写入正文最多 4,000 字符。

正文文件是权威数据；`MEMORY.md` 只保存类型、摘要和相对文件路径，由后端生成。正文中的标题不会被当成文件头。

读取实现可查看 [MemoryStore](../../src/kama_claude/core/memory/store.py)。
