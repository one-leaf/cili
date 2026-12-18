# AGENTS.md

通用 Python 项目。下文中的示例名称和路径（如 `app`、`path/to/test_x.py::test_case`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Python 3.14。
- 依赖 / 运行器：**uv**（在项目虚拟环境中一律用 `uv`，不要直接裸用 `pip`）。
- 代码检查 + 格式化：Ruff。类型检查：mypy。测试：pytest。

## 项目结构

- `src/` — 应用包；可导入的代码放在这里。
- `tests/` — pytest 测试套件，目录结构与 `src/` 对应（`test_*.py`）。
- `pyproject.toml` — 项目元数据、依赖与工具配置（Ruff、mypy）。
- `uv.lock` — 锁定并解析好的依赖锁文件。
- `docs/` — 架构说明与运行手册。

## 初始化

```bash
uv sync                 # 创建 .venv 并按 uv.lock 安装依赖
cp .env.example .env    # 本地配置；不要把 .env 提交到仓库
```

## 常用命令

在仓库根目录通过 `uv run` 执行，确保使用项目虚拟环境。

```bash
uv run python -m app          # 运行应用
uv run pytest -q              # 运行全部测试（安静模式）
uv run pytest -v path/to/test_x.py::test_case   # 运行单个测试
uv run ruff check .           # 代码检查
uv run ruff format .          # 格式化
uv run mypy src               # 类型检查
```

## 代码风格

- 以 Ruff 为准，不要手工绕过格式化结果。
- 公共函数写完整类型注解；优先使用 dataclass 而不是松散的 dict。
- 抛具体的异常类型，禁止裸 `except:`。

示例 — 带类型、可防守的函数：

```python
from dataclasses import dataclass

@dataclass(frozen=True)
class Item:
    id: str
    qty: int

def total_qty(items: list[Item]) -> int:
    if any(i.qty < 0 for i in items):
        raise ValueError("qty must be non-negative")
    return sum(i.qty for i in items)
```

## 测试

- 测试放在 `tests/`，命名为 `test_*.py`。
- 验收标准：`uv run ruff check .`、`uv run mypy src`、`uv run pytest -q` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`），提交保持小而聚焦。
3. 推送前：`uv run ruff check . && uv run mypy src && uv run pytest -q`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：查看 `.env.example` 了解所需配置，`.env` 仅保留在本地。
- 必须：在 `src/**` 和 `tests/**` 中实现改动并补充测试。
- 必须：修复类型 / 检查错误的根因，而不是压制它。
- 先询问：修改 `pyproject.toml` 依赖或 CI 配置。
- 先询问：删除测试或降低覆盖率阈值。
- 禁止：提交密钥、`.env` 或凭据。
- 禁止：不检查现有工具函数就引入新的运行时依赖。
- 禁止：用大范围 `# type: ignore` 或 `# noqa` 掩盖错误。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 架构说明：`docs/architecture.md`。
- 运行手册：`docs/runbook.md`。
