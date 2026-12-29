# 可复现的 C++ 修复

这两组工程故意保留了缺陷。测试在临时 Git 仓库中复制源码，使用固定的模型回复驱动 AutoDev，文件操作、Docker、编译器与 CTest 均真实运行。结果可以说明特定流程是否正常，无法衡量真实模型的修复率。

在 AutoDev 仓库根目录安装测试依赖，启动本机 Docker 后执行以下命令。首次构建需要下载镜像与系统包。

```bash
python -m pip install -e ".[test]"
docker build -f Dockerfile.sandbox.cpp -t autodev-cpp-sandbox:latest .
python -m pytest -q tests/test_cpp_sandbox_integration.py -k 'repairs_after or duration_project'
```

| 工程 | 原始状态 | 第一轮候选 | 第二轮候选 |
| --- | --- | --- | --- |
| [cpp_bug_001](cpp_bug_001) | 计算平均值时发生整数除法，2/4 通过 | 在除法后转为浮点数，仍为 2/4 | 改用浮点累加，4/4 通过，新容器复测 4/4 |
| [cpp_duration_002](cpp_duration_002) | 头文件返回秒，实现返回毫秒，编译失败 | 修正声明，6/8 通过，秒和分钟换算仍出错 | 修正独立源文件中的换算常量，8/8 通过 |

第一组也可以直接运行 `autodev demo`，通过 `autodev show --diff` 查看补丁。第二组的集成测试将工程置于包含中文和空格的子目录，使用 `--worktree` 隔离已有本地文件。测试会检查模型收到的两次不同失败、原工作树的文件及导出补丁的 `git apply --check` 结果。

要自行尝试模型，可以复制任一工程到新的独立目录，初始化 Git 并提交原始文件，然后在该目录运行 `autodev verify` 查看初始故障。配置模型后执行 `autodev run "修复编译错误和时长换算，保留所有测试"` 会请求所配的模型服务，可能产生费用。

## 新增和保留回归测试

[项目集成测试](../tests/test_project_suites_integration.py) 另在临时目录创建 C++ 和 Python 工程，不需要模型密钥。在上面的 C++ 镜像和测试依赖就绪后执行以下命令。

```bash
docker build -f Dockerfile.sandbox.pytest -t autodev-pytest-sandbox:latest .
python -m pytest -q tests/test_project_suites_integration.py
```

- C++ 库可以编译，但起初没有注册用例。第一轮加入回归测试，确认错误实现会失败。第二轮修复减法函数，保留这条用例。
- C++ 折扣计算触发 `assert`，CTest 报告进程中止。AutoDev 拦截了向测试目标添加 `NDEBUG` 的操作。把折扣由加法改成减法后，原断言通过。
- Python 工程只有常规测试文件，没有 pytest 配置。起初 1 项失败、1 项通过。修复向上取整并新增边界用例后，3 项全部通过。
- 另一个 Python 工程根据支持的单位生成参数化用例。第一次修改移除了秒，替换后仍有 2 项通过，pytest 退出码为 0。AutoDev 检测到原有的 `test_factor[s]` 消失，拒绝验收。恢复该单位并修正换算常量后，两个原始用例都通过。
