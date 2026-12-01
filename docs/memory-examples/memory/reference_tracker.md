# reference_tracker

- 摘要：联网审批的阅读入口：Bash 参数、权限判断、Docker 执行器及测试。
- 类型：reference
- 更新时间：2026-11-21T10:00:00+08:00
- 来源：example-session / example-run

---

## 建议阅读顺序

以下路径均相对于 KamaClaude 仓库根目录：

1. `src/kama_claude/core/tools/builtin/bash.py`：查看联网申请参数和工具自身的保护。
2. `src/kama_claude/core/tools/invocation.py`：查看命令审批、联网审批和保存执行意图的顺序。
3. `src/kama_claude/core/permissions/manager.py`：查看独立审批等待及允许的回答。
4. `src/kama_claude/core/execution/docker.py`：查看默认断网、原容器网络切换和回收。
5. `tests/unit/test_docker_network.py`：查看拒绝、取消、保存失败和恢复重新审批的验证。
6. `tests/integration/test_docker_sandbox.py`：查看真实容器验证。

设计说明在 `docs/Docker-Run-Sandbox.md`。这份主题仅提供查阅入口，不复制源码，也不保证未来路径永久不变；使用前应确认文件仍存在。
