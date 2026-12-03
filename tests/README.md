# 测试文档

项目使用 pytest。测试数量由当前代码和可选集成环境决定，请通过 pytest 收集命令查看实时数量，不在文档中维护固定统计值。

## 运行测试

~~~bash
# 全部测试
uv run pytest

# 单元/协议测试
uv run pytest -m "not integration"

# 集成测试
uv run pytest -m integration -v -rs

# 收集测试数量
uv run pytest --collect-only -q

# 覆盖率报告
uv run pytest --cov=commity --cov-report=term-missing --cov-report=html
~~~

## 测试范围

| 模块 | 主要验证内容 |
| --- | --- |
| CLI 工作流 | 用户确认、重新生成、取消、退出码、仓库快照 |
| Git 提交 | Hook 临时 Index、Tree/Parent/Message 校验、安全回滚 |
| Repository Tools | 路径约束、Index/HEAD 读取、文件大小和二进制限制 |
| 凭据保护 | 敏感路径、常见 Token、JSON/ENV/npm 凭据和错误脱敏 |
| Commit Message | JSON 类型、Conventional Commits、Subject 和 Body |
| 配置 | 命令行/环境变量/配置文件优先级、Provider 和字段验证 |
| LLM Provider | 请求协议、API Key 传递、错误处理和重试 |
| Token 预算 | Provider/模型估算、上下文预算和截断 |
| 集成流程 | 真实 Git、Ollama 请求和端到端生成 |

## 集成测试

Git 集成测试使用临时仓库，不需要操作当前项目的 Git 数据。

Ollama 集成测试需要本地服务和测试模型：

~~~bash
ollama serve
ollama pull gpt-oss:20b
uv run pytest -m integration -v -rs
~~~

服务或模型不可用时，相关测试会按 fixture 条件跳过。程序逻辑异常、请求协议错误和断言失败应当报告为失败，而不是统一转成跳过。

## 提交前检查

~~~bash
uv run ruff check .
uv run ruff format --check .
uv run mypy commity
uv run pytest
~~~

CI 在 Python 3.12、3.13 上执行完整测试，并运行 mypy；Ruff 由独立 GitHub Actions 工作流执行。
