# AGENTS.md

FastAPI 服务。下文中的示例名称和路径（如 `app.main:app`、`tests/test_orders.py`、`get_db`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Python 3.14、FastAPI + Uvicorn、Pydantic v2。
- 依赖 / 运行器：**uv**。代码检查：Ruff。类型检查：mypy。测试：pytest。

## 初始化

```bash
uv sync                 # 创建 .venv 并安装依赖
cp .env.example .env    # 本地配置；不要把 .env 提交到仓库
```

## 常用命令

```bash
uv run uvicorn app.main:app --reload     # 开发服务器（http://localhost:8000）
uv run pytest -q                         # 运行全部测试
uv run pytest tests/test_orders.py -v    # 运行单个测试文件
uv run ruff check . && uv run ruff format .   # 检查 + 格式化
uv run mypy app                          # 类型检查
```

应用运行时，交互式文档位于 `/docs`。

## 项目结构

- `app/` — 应用包：`main.py`（ASGI 应用）、`routers/`、`models/`。
- `app/deps.py` — 共享的 `Depends` 提供者（数据库会话、客户端）。
- `tests/` — pytest 测试套件，与 `app/` 对应。
- `migrations/` — Alembic 迁移脚本。
- `pyproject.toml` — 依赖与工具配置（Ruff、mypy、pytest）。

## 代码风格

- 用 Pydantic 定义请求 / 响应模型，在边界处交给 FastAPI 校验。
- 共享资源（数据库会话、客户端）通过 `Depends` 注入，不用全局变量。
- 处理器统一使用 `async def`，并使用异步数据库驱动。

示例 — 带类型与校验的端点：

```python
from fastapi import APIRouter, Depends
from pydantic import BaseModel

router = APIRouter()

class OrderIn(BaseModel):
    sku: str
    qty: int

@router.post("/orders")
async def create_order(body: OrderIn, db=Depends(get_db)):
    return await db.create_order(body.sku, body.qty)
```

## 测试

- 测试放在 `tests/`；使用 `httpx.AsyncClient` 对 ASGI 应用发请求。
- 验收标准：`uv run ruff check .`、`uv run mypy app`、`uv run pytest -q` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前：`uv run ruff check . && uv run mypy app && uv run pytest -q`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：查看 `.env.example` 了解所需配置，密钥通过环境变量传入。
- 必须：在 `app/**` 中修改代码；Schema 变更需新增 Alembic 迁移。
- 必须：边界处用 Pydantic 模型校验输入；推送前运行测试套件。
- 先询问：修改依赖注入配置、`pyproject.toml` 依赖或 CI 配置。
- 先询问：修改已应用的迁移——优先新增迁移。
- 禁止：提交密钥、`.env` 或真实凭据。
- 禁止：关闭 Pydantic 校验或直接接收原始 `dict` 请求体。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 服务结构与依赖：`docs/architecture.md`。
