# 从自然语言任务到可审阅的补丁

一个 `autodev run` 进程处理一个 Git 工作树、一项任务和一条固定验收命令。开发时可以沿着 [CLI 入口](autodev/cli.py) 的 `run`、[主循环](autodev/agent.py) 的 `Agent.run` 和 [验证规则](autodev/verification.py) 的 `suite_problem` 追踪一次修复。

```mermaid
flowchart TD
    A[选择项目和本机配置] --> B[锁定目标工作树，检查 Git、模型与镜像]
    B --> C[确定验收命令，收集文件概览]
    C --> D[自动测试套件先运行基线]
    D --> E[向模型提供任务、计划、最近观察和失败诊断]
    E --> F{单个 JSON 动作}
    F -->|plan| G[更新计划]
    F -->|tool| H[受限读写或容器诊断]
    G --> E
    H --> E
    F -->|finish / success| I{有实际修改且可提交}
    I -->|否| E
    I -->|是| J[新容器执行固定验收命令]
    J --> K{进程与测试结果均满足要求}
    K -->|是| L[保存成功证据与补丁]
    K -->|否| E
    F -->|放弃或超出预算| M[保留未完成修改、原因和检查点]
```

## 谁做决策，谁负责执行

| 模块 | 关键职责 |
| --- | --- |
| [cli.py](autodev/cli.py)、[config.py](autodev/config.py)、[diagnostics.py](autodev/diagnostics.py) | 解析命令，读取用户主动保存的配置，检查 Git 和 Docker，确定镜像、命令、回合预算及工作目录。 |
| [repository.py](autodev/repository.py)、[workspace.py](autodev/workspace.py) | 读取真实 Git 状态，创建独立工作树，限定文件可见性，记录读取范围，检查并发修改并生成统一补丁。 |
| [agent.py](autodev/agent.py)、[state.py](autodev/state.py)、[feedback.py](autodev/feedback.py) | 驱动状态转换，检查动作，压缩观察，识别重复行为，区分模型诊断和系统验收。 |
| [providers](autodev/providers) | `LLMProvider.generate(messages)` 只返回文本。OpenAI-compatible 实现负责鉴权、传输重试、响应上限和服务端提供的用量。 |
| [tools/registry.py](autodev/tools/registry.py)、[sandbox/docker_runner.py](autodev/sandbox/docker_runner.py) | 注册七个工具，通过 `ToolResult` 返回结果。所有构建和测试命令都交给独立的 Docker 容器。 |
| [verification.py](autodev/verification.py) | 检查测试文件与注册规则，解析 CTest 或 pytest 结果，与原项目的基线比较。 |
| [records.py](autodev/records.py)、[storage.py](autodev/storage.py)、[review.py](autodev/review.py) | 工作树互斥、检查点和证据文件、任务查询、补丁导出。 |
| [json_io.py](autodev/json_io.py)、[logging.py](autodev/logging.py)、[privacy.py](autodev/privacy.py) | 校验 JSON，写入事件，过滤终端控制字符，处理已配置的模型密钥和子进程环境。 |

### 预检与工作树

- 当前目录可以是项目子目录。`doctor` 和 `history` 支持从子目录执行 `--repo .`。对 `run`、`init` 和 `verify` 显式指定 `--repo` 时需要指向 Git 根目录。默认编辑模式拒绝已有暂存、未暂存和未跟踪改动，也拒绝 `assume-unchanged` 或 `skip-worktree` 隐藏的索引状态。
- `--worktree` 从源项目的 `HEAD` 创建分离工作树，路径为 `~/.autodev/worktrees/<id>/`。使用源项目在本机保存的默认设置，执行时检查副本中的构建文件。原项目的本地修改不参与这次任务。独立工作树会保留，可用 `git worktree list` 查看。
- 配置位于 `~/.autodev/config.json`。项目选项以规范化的根路径索引。仓库内的配置不能指定模型服务或宿主命令。自动识别只读取文件名和 pytest 的声明式配置。CMake 配置、构建脚本和测试都在容器里执行。
- 在工作树上持有进程级文件锁。同一副本不能同时运行两个 AutoDev 写入会话。外部编辑器不受此锁约束，因此还会检查原内容、Git 状态和快照输入。

### 模型与工具

`ANALYZE`、`PLAN`、`EXECUTE`、`VERIFY`、`REFLECT` 表示当前阶段。系统根据实际动作切换阶段。`FINISH` 和 `FAILED` 是终态。运行记录另有 `running`、`verified`、`failed`、`interrupted`，便于区分正在执行、完成、失败与中断。

每回合只接受一个 JSON 对象，允许单个 Markdown JSON 代码块。回复中的重复键、混合动作和非法数值会被拒绝。模型需要将动作作为消息文本返回，原生工具调用、被截断的消息、失败状态或无法识别的 `finish_reason` 都不能触发编辑。支持省略结束原因、标准的 `stop` 及 `end_turn`、`eos_token` 等常见结束标记。调用示例均以 Git 根目录为起点。

```json
{"action":"tool","tool":"search_code","arguments":{"path":"src","pattern":"*.cpp","query":"duration"}}
```

- `list_files` 和 `search_code` 支持目录限定和文件名通配符。文件很多时优先显示与任务有关的路径、构建文件和目录概览。搜索按字面值匹配，最多返回 100 处。优先搜索项目代码，再查常见文档和依赖目录。结果过长时交替展示各文件的匹配行，可按路径缩小范围。
- `read_file` 接受从 1 开始、包含两端的 `start_line` 和 `end_line`，最多显示 12,000 字符的完整行。`replace_text` 要求原文唯一匹配且位于当前已读范围。`edit_file` 用于完整读取过的文件或新文件。修改已有文件前检查原文，尽量保留原换行符和权限。
- `git_diff` 根据本次运行前后的内容生成补丁，含新文件。`run_command` 接收参数数组和 1–120 秒的超时，默认 30 秒。每次都有新容器，依赖同一批产物的命令应在同一次调用中执行。
- 最近六次工具观察与当前任务、计划、已修改文件和验证状态一同传给模型。文件改动后会移除旧内容、过期搜索片段和先前补丁，保留其他文件的匹配结果。等价的重复读取、循环提交失败版本、反复出现的同一工具错误会触发反馈或提前结束。
- 连接失败及 HTTP 408、429、500、502、503、504 最多重试两次。`Retry-After` 超过 10 秒时交还控制权，读取超时不会自动重发可能已计费的请求。模型回合、HTTP 请求、重试和验证次数分别统计。只累加服务端报告的 token 数，不估算金额。进行中或强制终止的任务展示最近一次检查点，可能未计入正在等待响应的请求。

### 独立验收

1. 从本地镜像名称解析出固定 ID。自动识别的 CTest 或 pytest 在编辑前先运行一次。原项目编译失败时，用后续首次实际运行的套件补充比较依据。
2. `finish/success` 要求存在实际改动。模型自己的 `run_command` 只产生诊断信息。系统重新取源码快照，在新容器中运行预先选定的命令。最后一个模型回合也可以提交验收。
3. 通过要求工具返回可信结果、没有超时、退出码为 0，且通过相应的套件检查。自动 CMake 验证依次执行 `cmake -S … -B /tmp/autodev-build`、`cmake --build /tmp/autodev-build` 和 `ctest --test-dir /tmp/autodev-build --output-on-failure --no-tests=error`。CTest 校验总数、逐项结果和原有用例名称，跳过或替换原先实际执行的测试会被拒绝。长输出会单独收集最多 10,000 个用例、512 KiB 名称，清单不完整时拒绝通过。
4. 自动 pytest 命令为 `python -m pytest --color=no -rfEp`。系统在截断日志前，从简短报告中收集通过和失败的用例标识，沿用 CTest 的存储上限。原先执行过的用例必须逐项通过，总数还要符合汇总。参数化测试需要稳定的标识。缺少统计或清单不完整时，系统不会判为通过。
5. 失败后返回 `REFLECT`。新增编辑使上次结果失效。相同失败版本在本轮内会被识别。若验证超时或退出码为 125（常见于 Docker 创建失败），模型可以明确提交同一份修改再检查一次。连续两次遇到这类故障就停止，保留修改供审阅。普通编译或测试失败仍需修改后才能重新验收。

显式 `--verify-command` 与内置根目录 CMake 或 pytest 命令完全一致时保留相应检查。旧命令 `python -m pytest --color=no` 仅比较汇总数量。其他自定义命令由用户定义退出语义。

既有测试文件、测试注册、目标源文件及 `set_tests_properties` 和 `set_property(TEST …)` 中的输出断言受保护。断言中止的 CTest 用例也必须在修复后通过。系统会拦截直接在 C/C++ 源码和 CMake 中新增的常见 `NDEBUG` 定义。

可以增加单独的回归测试和构建目标。新增测试应通过非零退出码表示失败，避免使用能跳过用例或覆盖退出状态的规则。这些检查依赖常见路径、命名和源码特征，无法完整解释动态生成的 CMake 代码。请审阅补丁，尤其要留意构建类型和编译选项对断言的影响。

新增 pytest 配置也可能改变旧用例的发现范围。Agent 不能新建或改写 `conftest.py` 和 pytest 专用配置文件，也不能改变 `pyproject.toml` 的 `[tool.pytest]`、`tox.ini` 的 `[pytest]` 或 `setup.cfg` 的 `[tool:pytest]` 段。共享配置文件里的其他项目元数据仍可修改。

### 容器与数据边界

文件工具在宿主执行，只向模型和容器开放启动时受 Git 跟踪的可见文件及任务新增文件。排除 Git 元数据、常见凭据路径、链接、嵌套仓库和部分构建缓存。单个 UTF-8 文本读写限制 128 KiB。写入在同目录用临时文件发布，新增文件不能覆盖并发创建的目标。

快照最多 10,000 个普通文件、128 MiB。Docker 只读挂载快照，复制到 `/tmp/work` 后以 UID/GID 65534 执行，根文件系统只读，`/tmp` 为 384 MiB 的 tmpfs。容器禁网，丢弃所有 capabilities，开启 `no-new-privileges`，指定 1 CPU、512 MiB 和 128 个 PID。每个输出流约保留 32 KiB，长日志会尽量保留中间的关键诊断。

创建容器最多等待 60 秒，命令超时从启动时单独计时。在创建中按一次 Ctrl+C 后会等待创建请求结束，再清理本次容器，避免后台完成创建时留下孤立容器。引擎超时或进程被强制终止时，仍应通过 `docker ps -a` 检查残留。

宿主进程会访问所配置的模型端点，Git 和 Docker 子进程不继承 `LLM_API_KEY`。自动过滤无法发现每一种硬编码凭据。使用可信的本地检出、镜像与 Docker 引擎，确认 cgroup 资源限制有效，避免与外部进程并发改写同一项目。

## 记录与恢复

每个正式任务在 `~/.autodev/runs/<id>/` 保留以下材料。`show --json` 提供面向脚本的摘要，不需要直接解析内部检查点。

| 文件 | 用途 |
| --- | --- |
| `run.json` | 阶段、计划、基线、验证结果、Git 提交、镜像 ID、文件摘要和父任务。正式任务不保存完整提示词或全部文件读取内容。 |
| `run.jsonl` | 带时间、阶段和回合的事件摘要。 |
| `summary.txt` | 任务结束时的可读报告。 |
| `verification.txt` | 已完成的基线及系统验收输出，尚无结果时可能不存在。 |
| `final.diff` | Agent 的累计修改。展示和导出时与检查点中的摘要比对。导出先写入同目录临时文件，完整写入后再通过硬链接创建新文件，保留已有目标。 |

检查点在模型请求、文件编辑和验证等关键位置更新。进程异常退出后，读取记录时会核对锁和任务 ID。`resume` 启动新会话，要求相同 HEAD、工作区状态、文件内容、模式与原镜像。它从 Git 对象核对原始内容，保留现有文件，重新阅读后才能继续编辑。外部修改、无法重建的过滤器转换或镜像缺失都会中止恢复。摘要用于检查一致性，不提供对本机恶意篡改的认证。

## 开发与测试

在源码根目录使用 Python 3.12+ 的虚拟环境。单元测试不需要 Docker 或模型密钥。集成测试要先建好本地镜像。

```bash
python -m pip install -e ".[test]"
python -m pytest -q -m "not integration"
docker build -f Dockerfile.sandbox.cpp -t autodev-cpp-sandbox:latest .
docker build -f Dockerfile.sandbox.pytest -t autodev-pytest-sandbox:latest .
python -m pytest -q -m integration
```

[CI](.github/workflows/ci.yml) 在仓库外测试安装包，在 Linux 运行 Docker 隔离、回环 HTTP、C++ 和 Python 修复及中断恢复。缺少 Docker 时本地集成测试可以跳过，CI 要求引擎和两个镜像可用。无 cgroup 支持的引擎可能无法通过资源限制断言。

[预设回复演示](autodev/demo.py) 与 [多文件基准](benchmarks/README.md) 使用生产工具和真实容器。旧入口 `python scripts/demo_cpp_bug.py` 保留 `--directory`、`--prepare-only` 和 `--resume`。要测试实际模型，可运行 `autodev demo --prepare ../average-demo` 后按提示调用 `run`。该步骤会使用已配置的服务并可能产生费用。
