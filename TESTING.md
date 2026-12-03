# 测试指南

项目使用 pytest，测试分为不依赖外部模型服务的单元/协议测试，以及需要真实 Git、Ollama 的集成测试。测试数量随功能变化，不在文档中固定维护。

## 常用命令

~~~bash
# 所有测试
uv run pytest

# 快速测试（排除集成测试）
uv run pytest -m "not integration"

# 集成测试
uv run pytest -m integration -v -rs

# 查看当前收集数量
uv run pytest --collect-only -q

# 覆盖率
uv run pytest --cov=commity --cov-report=term-missing --cov-report=html

# 代码风格、格式和类型检查
uv run ruff check .
uv run ruff format --check .
uv run mypy commity
~~~

## 重点回归范围

- Git Diff 读取失败必须返回错误，不能伪装成“没有暂存改动”。
- 提交前核对仓库根目录、分支引用、HEAD 和 Index Tree。
- Git Hook 使用临时 Index；Hook 改变提交树或提交信息时，验证并安全回滚。
- Repository Tools 读取 Index/HEAD 对象，不读取未暂存工作区内容。
- 凭据路径拦截、JSON/ENV/npm 等凭据检测和日志脱敏。
- Commit Message JSON 字段类型、Conventional Commits 格式和 Subject 长度。
- Provider 请求协议、API Key 传递、Token 预算及 Ollama num_ctx。
- 配置优先级、非法配置和 CLI 参数边界。

## 集成测试前置条件

Git 集成测试会创建临时仓库，不会修改当前项目仓库。

Ollama 集成测试需要本地服务和测试模型：

~~~bash
ollama serve
ollama pull gpt-oss:20b
uv run pytest -m integration -v -rs
~~~

Ollama 不可用或模型缺失时，相关测试会按 fixture 条件跳过。程序逻辑异常、协议错误和断言失败不应通过宽泛的 pytest.skip 隐藏。

## CI

GitHub Actions 在 Python 3.12 和 3.13 上运行完整 pytest 套件，并执行 mypy commity。Ruff 检查由独立工作流执行。

## 测试文件

- test_cli_workflow.py：CLI 工作流、Git 快照和 Hook 回归。
- test_repository_tools.py：仓库工具路径约束、Index 读取和敏感文件拦截。
- test_sensitive_data.py：凭据识别与脱敏。
- test_commit_message.py：结构化输出和 Conventional Commits 校验。
- test_config.py：配置优先级、Provider 和字段校验。
- test_token_counter.py：不同 Provider/模型的 Token 估算。
- tests/integration/：真实 Git、Ollama 和端到端流程。
