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
