# AutoDev

AutoDev 接收一个本地 Git 仓库和一项开发任务，直接修改工作树，并在 Docker 中运行项目的构建和测试。交付物是可审阅的补丁、验证命令的退出码和逐轮执行记录。当前随项目提供的工具链是 C++ / CMake / CTest。

```mermaid
flowchart LR
    A[任务和仓库] --> B[检查工作区]
    B --> C[模型阅读、规划、编辑]
    C --> D[提交候选修改]
    D --> E[系统在 Docker 运行固定命令]
    E -->|失败输出| C
    E -->|通过| F[Diff、测试结果、执行记录]
    C -->|放弃或达到上限| G[失败阶段、原因、未完成的改动]
```

```bash
autodev run --repo ./my-project --task "修复平均值计算，保留小数并通过现有测试"
```

**可复现 Demo**　安装并构建镜像后，运行 `python scripts/demo_cpp_bug.py`。它在独立的 Git 仓库中运行 [cpp_bug_001](benchmarks/cpp_bug_001)。脚本提供预设模型回答，Agent 使用生产工具查找和读取实现、写入两次候选修改。四个 CTest 用例分别检查小数、负数、空输入和整数。每次运行都会保存原始 CTest 输出和补丁。[演示源码](scripts/demo_cpp_bug.py) · [集成测试](tests/test_cpp_sandbox_integration.py)

一次实测用了 8 个模型回合，只改动 `average.cpp` 中一行代码。原始基准 2/4 通过，第一次修改仍为 2/4，第二次修改达到 4/4，全新容器复测也为 4/4。

## 安装与配置

需要 Python 3.12+、Git 和可运行 Linux 容器的本地 Docker Engine。C++ 编译器、CMake 与 CTest 位于镜像中。Windows 用户如果使用 WSL 的 Docker Engine，请在同一个 WSL 发行版中执行以下命令。

```bash
git clone https://github.com/boring0415/autodev
cd autodev
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
docker build -f Dockerfile.sandbox.cpp -t autodev-cpp-sandbox:latest .
autodev doctor
```

`doctor` 检查 Git、Docker daemon、本地镜像以及模型配置是否齐全。脚本 Demo 和测试都可以在模型配置为空时运行。使用真实模型时，先复制并填写 [.env.example](.env.example)，然后在启动 AutoDev 的 shell 中导出变量。

```bash
cp .env.example .env
# 编辑 .env，填入服务端点、模型名和 API key
set -a
. ./.env
set +a
```

`LLM_BASE_URL` 是 OpenAI-compatible 服务的基础地址，例如以 `/v1` 结尾的地址。客户端会追加 `/chat/completions`。`LLM_MODEL` 填写服务实际提供的模型 ID。Python 进程从环境读取这三个值。

## 在自己的仓库运行

1. 选择干净的 Git 工作树根目录。已有暂存、未暂存、未跟踪改动时，AutoDev 会先列出路径并退出。希望保留当前开发现场时，可以用 `git worktree add --detach ../my-project-task HEAD` 创建一个独立工作树。
2. 对根目录有 `CMakeLists.txt` 的项目，直接执行上方的 `autodev run`。默认命令在容器的临时目录配置、编译并运行 CTest，发现零个测试也会失败。
3. 对其他项目，用 `--image` 指定已构建的 Linux 工具链镜像，并用 `--verify-command` 给出项目自己的验收条件。例如镜像已有 Python 依赖时，可使用下方命令。
4. 查看终端给出的计划、工具调用、验证结果和补丁。模型默认最多调用 16 次，可用 `--max-iterations` 调整。系统验证另行计数。

```bash
autodev run --repo ../my-python-project --task "修复空输入时的排序错误" \
  --image my-project-tests:local --verify-command "python -m pytest -q"
```

验证通过时进程返回 0。失败时，终端列出停止阶段、原因、改动文件和已有验证结果。已经写入的改动会留在工作树，供审阅或继续开发。运行不会自动提交、推送、暂存或回滚。每个正式运行的证据保存在终端打印的 `~/.autodev/runs/<id>/` 目录。

| 文件 | 内容 |
| --- | --- |
| `summary.txt` | 仓库、验证命令、结果、轮次和改动文件 |
| `final.diff` | 本次 Agent 写入造成的统一差异，包含新文件 |
| `run.jsonl` | 按时间记录的阶段、模型轮次、工具及验证事件 |
| `verification.txt` | 每次系统验证的退出码、超时状态及有长度上限的 stdout / stderr |

## 测试与演示

```bash
python -m pytest -q -m "not integration"
python -m pytest -q -m integration
python scripts/demo_cpp_bug.py
```

单元测试覆盖状态、模型响应、路径、工具参数、工作区保护和验证门。集成测试实际启动 Docker，编译并运行基准，另有从兼容 HTTP 端点贯穿 CLI 的成功与失败用例。本机缺少 Docker daemon 时集成测试会跳过。CI 在运行集成测试前要求 Docker 可用并构建镜像。

脚本 Demo 在 `.autodev/local-demo/` 下为每次运行新建目录。检查 `baseline.json`、`agent-state.json`、`independent-verification.json` 和 `final.diff`，可以对照原始失败、错误修改、修复后的通过结果和全新容器的复测。

**真实模型演示**　配置好模型后，可在一份单独准备的失败基准上运行同一个产品入口。该命令会使用配置的模型服务。

```bash
python scripts/demo_cpp_bug.py --prepare-only --directory .autodev/llm-demo
autodev run --repo .autodev/llm-demo/repo \
  --task "修复 calculate_average，使小数和负数的平均值正确。保留现有测试。"
```

## 架构、安全边界与限制

入口在 `autodev/cli.py`。在 `autodev/agent.py` 中可以沿一轮模型动作追踪到工具调用、固定命令验证和失败重试。模块图、数据结构及扩展入口见 [ARCHITECTURE.md](ARCHITECTURE.md)。

- **宿主文件。** 文件工具和容器的来源限于启动时 Git 跟踪的文件以及本轮新建的文件，并过滤 Git 元数据、常见凭据文件和链接。已有 UTF-8 文件先读后写，写入前检查原内容，重复内容会报错。请使用可信的本地 Git 检出，避免同时编辑目标文件。
- **容器。** 每次命令从只读源码快照复制出临时工作目录，临时构建物只在本次命令内有效。网络关闭，资源上限为 1 CPU、512 MiB 内存、128 个 PID。进程以 UID 65534 运行，丢弃 capabilities，启用 no-new-privileges。系统验证限时 120 秒。隔离依赖本机 Docker daemon、内核和用户选择的镜像。
- **模型与数据。** 文件内容、搜索结果和部分命令输出会发送到配置的模型服务。路径排除规则无法识别普通源码中硬编码的秘密。补丁和测试输出可能包含项目数据，请按源码的权限管理运行记录。
- **验证含义。** “通过”指指定命令在候选源码上返回 0。测试覆盖范围、测试自身的改动和任务语义仍需审阅。预装镜像针对小型 CMake 工程，自定义镜像须提供 `/bin/sh`、`mkdir`、`cp` 和项目的离线依赖。单个可编辑文本上限 128 KiB，单次源码快照上限 10,000 个文件、128 MiB。
- **Roadmap。** 下一步优先用多个真实仓库及真实模型测量修复成功率、耗时和失败原因，再决定是否增加更适合大文件的局部编辑工具。
