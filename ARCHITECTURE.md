# 从任务到验证结果

一个 `autodev run` 进程处理一个本地 Git 工作树、一项自然语言任务和一条固定验收命令。阅读入口是 [cli.py](autodev/cli.py) 的 `run`，主循环是 [agent.py](autodev/agent.py) 的 `Agent.run`。

| 位置 | 职责 |
| --- | --- |
| [cli.py](autodev/cli.py) | 解析选项、检查 Git 与本地镜像、选择验证命令、连接模型，最后写报告和补丁 |
| [agent.py](autodev/agent.py) · [state.py](autodev/state.py) | 解释每轮动作，在状态中保留计划、工具观察、改动和系统验证结果 |
| [providers](autodev/providers) | `LLMProvider.generate(messages)` 协议及 OpenAI-compatible HTTP 实现，负责鉴权、超时和响应解析 |
| [tools/registry.py](autodev/tools/registry.py) | `default_tools` 注册六个工具，返回统一的成功标记、输出、错误和修改路径 |
| [workspace.py](autodev/workspace.py) | 工具可见的文件范围、读取记录、冲突检查、原子写入和本次运行的 diff |
| [sandbox/docker_runner.py](autodev/sandbox/docker_runner.py) | 将可见源码提供给独立容器，执行命令，收集有界输出、退出码和超时标记 |
| [logging.py](autodev/logging.py) | 写每次运行独立的 JSONL 事件，供 CLI 之外的消费者按轮次追踪 |

## 一次运行

1. **预检。** CLI 确认路径为干净的 Git 工作树根目录。暂存、未暂存、未跟踪改动以及可能隐藏变更的索引标记都会中止运行。使用本地镜像 ID 固定本次工具链，记录目录放在目标工作树外。
2. **决策。** 每一轮只接受一个 JSON 对象。`plan` 更新计划，`tool` 调用一个注册工具，`finish` 提交候选结果或报告失败。Provider 只负责生成文本，不能直接访问工作区。模型看到任务、计划、近期工具观察及失败反馈。
3. **读写。** `list_files` 和 `search_code` 定位代码，`read_file` 保存读取时的内容，`edit_file` 用完整 UTF-8 内容更新或新建一个文件。已有文件的当前内容必须匹配读取记录，写入在同一目录内原子发布。`git_diff` 从本次修改前后的文本生成补丁。
4. **命令。** 模型可以用 `run_command` 在容器中试编译和诊断。工具参数为命令参数数组，可附超时秒数。需要连续使用构建产物时，在同一次容器调用中执行构建与测试。
5. **验收。** 当模型对有实际改动的任务提交 `finish/success`，Agent 才以系统身份运行预先选定的命令。只有命令成功执行、退出码为 0 且未超时，才进入 `FINISH`。失败返回 `REFLECT`，下一轮获得反馈；后续编辑会使之前的验证结果失效。最后一个模型回合仍可提交并完成系统验证。
6. **交付。** CLI 展示实际改动、系统验证状态和运行目录。模型放弃、达到轮次上限、服务故障或写入失败时，完成之前的修改留在工作树；执行日志与 diff 可用于定位中断位置。

`ANALYZE`、`PLAN`、`EXECUTE`、`VERIFY` 和 `REFLECT` 描述当前正在做的工作。系统根据实际动作设置阶段。终态只有 `FINISH` 和 `FAILED`。日常命令结果保存在 `last_command_result`；验证门只读取本次固定命令产生的 `test_result`。

## 边界与验证依据

- 文件工具在宿主运行，遵循同一个仓库可见性规则。源码目录中的敏感文件名、软链接、硬链接及嵌套仓库会被过滤。修改检查属于乐观并发控制，工作区适合单写者使用。
- 进程可以访问配置好的模型网络端点。容器中的构建和测试关闭网络，使用指定镜像已有的工具与依赖，容器命令不会获得宿主进程的模型环境变量。
- 默认 CMake 验证依次运行配置、构建与 CTest，零个测试视为失败。自定义验证命令的退出语义由用户选择。通过结果只覆盖这条命令及其测试用例，审阅补丁仍是开发者交付流程的一部分。
- [测试](tests) 分别覆盖工具和状态约束、真实 CLI 请求流程、资源隔离以及错误修复后的再次验证。[cpp_bug_001 演示](scripts/demo_cpp_bug.py) 使用预设模型回复驱动同一个 Agent，并把全新容器复测与原始失败结果一并保存。
