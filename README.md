# AutoDev

在本地 Git 项目中用一句话交代开发任务。AutoDev 让模型查找源码、规划修改、编辑文件，再由程序在 Docker 中执行固定的构建和测试命令。失败时，模型能看到具体诊断并尝试修复。最终留下补丁、测试输出和逐轮记录，供你审阅。

```bash
autodev run "修复平均值计算丢失小数的问题，保留已有测试"
autodev show --diff
```

内置工具链面向 **C++、CMake 和 CTest**。已有离线测试镜像的项目也可以使用 pytest 或自定义验收命令。模型服务采用 OpenAI-compatible Chat Completions 接口。

[快速体验](#快速体验) · [接入自己的项目](#接入自己的项目) · [审阅与继续](#审阅与继续) · [排查问题](#排查问题) · [架构与安全边界](ARCHITECTURE.md) · [可复现基准](benchmarks/README.md)

## 快速体验

准备 Python 3.12+、Git 和能运行 Linux 容器的**本地** Docker。先用 `docker info` 确认引擎已启动。编译器、CMake 和 CTest 都在镜像里。

已有 [uv](https://docs.astral.sh/uv/) 时，在任意目录运行两条命令即可从默认分支安装并体验。

```bash
uv tool install "git+https://github.com/boring0415/autodev.git" --python 3.12
autodev demo --build
```

如果 uv 提示工具目录不在 `PATH`，按它打印的命令更新当前终端。试用未合并的分支时，在上面引号内的 `.git` 后加 `@分支名`。

<details>
<summary>用 Python 自带的 venv 和 pip 安装</summary>

```bash
git clone https://github.com/boring0415/autodev.git
cd autodev
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
autodev demo --build
```

</details>

**演示不需要 API Key。** `--build` 使用安装包自带的 [Dockerfile](Dockerfile.sandbox.cpp) 构建 `autodev-cpp-sandbox:latest`，首次构建需要联网。以后直接运行 `autodev demo`。演示在独立 Git 仓库里使用 8 轮预设回复，实际执行文件修改、编译和测试。下面是一次运行的节选。

```text
baseline: exit 8 · 50% tests passed, 2 tests failed out of 4
[5/8] VERIFY  Verification exit 8 · 50% tests passed, 2 tests failed out of 4 · fractional: expected 1.5, got 1
[7/8] EXECUTE  Replace text in average.cpp
[8/8] VERIFY  Verification exit 0 · 100% tests passed, 0 tests failed out of 4
independent-verification: exit 0 · 100% tests passed, 0 tests failed out of 4
```

第一次修改在整数除法后才转为浮点数，仍然得到 `1`。第二次把累加初值改为 `0.0`，让除法保留小数。运行 `autodev show --diff` 查看那一行变化。另一个[多文件基准](benchmarks/cpp_duration_002)从编译错误开始，修复声明后再处理单位换算错误。

## 接入自己的项目

### 1. 设置模型

用服务商给出的地址和模型 ID 替换示例值。下面的 Bash 命令将非敏感设置保存到 `~/.autodev/config.json`，并在当前终端安全提示输入密钥。

```bash
autodev init --base-url https://model.example/v1 --model your-model
read -rs -p "LLM_API_KEY " LLM_API_KEY
printf '\n'
export LLM_API_KEY
```

- 基础地址会追加 `/chat/completions`，也接受包含该路径的完整地址。地址中不能放凭据、查询参数或片段。远程服务请用 HTTPS。
- `LLM_BASE_URL` 和 `LLM_MODEL` 优先于已保存的全局设置。密钥只从 `LLM_API_KEY` 读取。项目内的 `.env` 不会自动加载。[环境变量示例](.env.example)
- `autodev init --model-timeout 90` 可以调整模型读取超时，默认 60 秒。`doctor` 只核对本机设置，不会发起模型请求。`run` 和 `resume` 会请求所配置的服务，可能产生费用。
- 单独执行 `autodev init` 可查看配置提示，不会改写文件。`autodev doctor` 会尝试识别当前项目。未配置项目的工作树和构建问题仅作提示，指定 `--repo` 或保存项目设置后会严格检查。

### 2. 检查并运行

在目标 Git 项目根目录执行。`verify` 可单独使用，不需要配置模型。修复前测试失败时，可以带着这个故障开始任务。

```bash
autodev doctor --repo . --require-model
autodev verify
autodev run "修复空输入时的计算错误，增加回归测试"
```

**默认直接修改干净的工作树。** 有暂存、未暂存或未跟踪的改动时，使用 `autodev run --worktree "修复计算错误"`。它从当前 `HEAD` 建立独立副本，不带入你的本地改动。原工作树和索引保持原样。两种模式都不会自动暂存、提交、推送或回滚任务修改。

从子目录运行 `run`、`verify`、`init`、`doctor --repo .` 和 `history --repo .` 也能找到当前 Git 项目。给 `run`、`verify` 或 `init` 显式传递 `--repo` 时，请指定仓库根目录。原有的 `autodev run --repo ../my-project --task "修复计算错误"` 仍可用。默认最多 16 个模型回合，用 `--max-iterations 24` 可调整本次上限。

### 3. 按需配置验证

| 项目 | 如何选择 |
| --- | --- |
| CMake | 优先根目录的 `CMakeLists.txt`，也能识别唯一的嵌套工程。自动配置、构建并执行 CTest，零用例不能通过。 |
| 多个 CMake 工程 | 在 Git 根目录运行 `autodev init --cmake-dir "计时 core"`。路径相对仓库根目录。 |
| pytest | 识别根目录的 pytest 配置，包括 `pyproject.toml`、`tox.ini` 和 `setup.cfg` 里的 pytest 段。无 CMake 工程时，也识别根目录、`test/` 或 `tests/` 下的 `test_*.py` 和 `*_test.py`。需指定本地测试镜像。 |
| 其他项目 | 用 `autodev init --image my-tests:local --verify-command "make check"` 指定容器内的命令。请确保检查失败时命令返回非零值。 |

项目设置按 Git 根目录保存在本机，优先顺序为本次命令行参数、已保存的项目选项、自动识别与默认值。`autodev init --reset-project` 清除当前项目的选项，保留全局模型配置。镜像须能离线运行，并提供 `/bin/sh`、`mkdir` 和 `cp`。

AutoDev 会保护已识别的测试文件和配置，并核对 CTest 和 pytest 中原有的用例。可以要求它把回归测试写在新文件里。若要调整 `conftest.py` 或 pytest 用例发现规则，请先自行修改并提交，再运行任务。

<details>
<summary>给只依赖 Python 标准库和 pytest 的项目准备镜像</summary>

在 AutoDev 源码根目录执行一次。若项目需要其他依赖，请在构建自己的测试镜像时一并安装。验证容器没有网络。

```bash
docker build -f Dockerfile.sandbox.pytest -t autodev-pytest-sandbox:latest .
```

进入目标 Python 项目，保存镜像并运行测试。日后可直接使用 `autodev run "修复失败的用例"`。

```bash
autodev init --image autodev-pytest-sandbox:latest
autodev verify
```

</details>

## 审阅与继续

`autodev history` 列出最近 10 次任务。`show` 不带 ID 时查看跨项目的最近一次，`resume` 不带 ID 时选择当前项目的最近一次。也可以用完整 ID 或唯一的前缀，至少 4 位。下表的 `ID` 替换为实际值。

| 操作 | 命令 |
| --- | --- |
| 查看当前项目的任务 | `autodev history --repo .` |
| 查看进度、计划、耗时、调用次数和修改文件 | `autodev show ID` |
| 查看补丁和构建测试输出 | `autodev show ID --diff`、`autodev show ID --verification` |
| 导出补丁到新文件 | `autodev show ID --patch ../result.patch` |
| 用记录里的镜像和命令复验，含任务新建的文件 | `autodev verify --run ID` |
| 继续失败或中断的任务 | `autodev resume ID --max-iterations 12` |

隔离副本里的修改会保留。将补丁导出到原仓库外，在原仓库根目录用 `git apply --check ../result.patch` 检查。审阅通过、确认不会影响手头工作后，再自行执行 `git apply ../result.patch`。直接修改原工作树的任务无需再应用补丁。

用 `git worktree list` 查看隔离副本，`autodev show ID` 中的 `Repository` 给出对应路径。如需继续在副本里开发，先在该目录用 `git switch -c 分支名` 创建分支。确认成果已保留、工作树干净且不再需要继续或复验后，才可从原仓库用 `git worktree remove "副本路径"` 清理。不要强制删除含有改动的副本。

继续任务前会核对 Git 提交、索引、文件内容、权限和原镜像 ID。有冲突时会停止并保留现状。每次继续都生成关联的新记录和累计补丁。复验不会改写旧结论。脚本演示中断后直接重跑 `autodev demo`，不会切换到真实模型。

`run`、`resume`、`show` 和 `history` 支持 `--json`。任务通过返回 0，失败返回 1，参数错误返回 2。

## 排查问题

| 现象 | 建议 |
| --- | --- |
| 找不到 `autodev` | 重新激活安装用的虚拟环境，用 `python -m autodev --version` 核实解释器。 |
| Docker 无法连接或镜像不存在 | 启动 Docker Desktop 或 Docker Engine，运行 `docker info`。默认镜像用 `autodev demo --build` 构建，自定义镜像用 `docker image inspect IMAGE` 核对。 |
| 未找到测试命令或用例 | 确认构建文件已纳入 Git。CMake 工程检查 `enable_testing()` 和 `add_test`，多工程指定 `--cmake-dir`。 |
| pytest 验收缺少用例或统计 | 保留终端的简短测试报告。若项目启用了 `-qq`，可改为 `-q`。参数化用例应使用稳定的 ID。 |
| 缺密钥、401、404 或限流 | 检查当前 shell 的密钥、端点和模型 ID。限流或服务端暂时故障最多重试两次，仍失败时查看记录，服务恢复后再继续。 |
| 本地有改动或任务中断 | 先用 `git status --short` 和 `autodev show ID --diff` 核对。新任务可用 `--worktree`，已有任务用 `resume ID`。 |

### 安全与适用范围

- Linux 上的 CI 覆盖 Python 3.12–3.14，Docker 集成使用 3.12。Windows 用户可在同一 WSL 发行版里安装并连接本地 Linux 容器。macOS 可尝试 Docker Desktop，确认临时目录可挂载。原生 Windows、WSL 和 macOS 尚未完成同等集成验证。
- 模型会收到相关源码、搜索结果和部分命令输出。请使用可信检出、镜像和模型服务。常见敏感路径会被排除，普通源码中仍可能含秘密。请像保护源码一样保护 `~/.autodev/runs/` 中的记录。
- 容器使用只读输入、临时工作目录、非 root 用户和禁网配置。申请 1 CPU、512 MiB 内存、128 个 PID，实际限制依赖 Docker 和内核。`doctor` 提示 `cgroups: none` 时，请换用能执行这些限制的引擎。
- 单次系统验证限时 120 秒。单个可编辑 UTF-8 文件上限 128 KiB，源码快照上限 10,000 个文件、128 MiB。自动测试保护覆盖常见约定，无法证明所有业务语义或识别所有测试绕过方式。请审阅补丁，尤其是测试与构建脚本。

贡献代码、复现演示或查看各阶段数据流，请参阅 [架构与开发指南](ARCHITECTURE.md) 和 [基准说明](benchmarks/README.md)。
