# AGENTS.md

TypeScript Node.js 服务 / 库。下文中的示例名称和路径（如 `src/foo.test.ts`、`db.items`、`infra/`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Node.js 26 LTS、TypeScript 6.0（严格模式）。
- 包管理器：**pnpm 12**（用 `pnpm`，不要用 `npm` / `yarn`）。
- 测试运行器：Vitest。代码检查 / 格式化：ESLint + Prettier。

## 初始化

```bash
pnpm install          # 安装依赖
cp .env.example .env  # 本地配置；不要把 .env 提交到仓库
```

## 常用命令

在仓库根目录执行。Agent 会直接运行这些命令，因此它们必须开箱可用。

```bash
pnpm dev              # 启动监听模式的开发服务器
pnpm build            # tsc -p tsconfig.json，输出到 dist/
pnpm test             # vitest run（运行全部测试一次）
pnpm test -- --watch  # vitest 监听模式
pnpm lint             # eslint . --max-warnings=0
pnpm format           # prettier --write .
pnpm typecheck        # tsc --noEmit
```

快速验证单个文件：`pnpm vitest run src/foo.test.ts`。

## 项目结构

- `src/` — 应用 / 库源码（`*.ts`）；入口 `src/index.ts`。
- `src/**/*.test.ts` — 与源码同目录的 Vitest 测试。
- `package.json`、`tsconfig.json` — 依赖、脚本与严格编译配置。
- `dist/` — `tsc` 构建产物（自动生成，不要手动修改）。
- `docs/` — 架构与 API 参考。

## 代码风格

- 严格 TypeScript：不使用 `any`，非空断言 `!` 除非有注释说明否则不用。
- 优先命名导出；每个文件一个公开概念。
- 在边界处用 Zod 校验外部输入，进入内部后信任类型。

示例 — 带类型与校验的处理器：

```ts
import { z } from "zod";

const Input = z.object({ id: z.string().uuid(), limit: z.number().int().max(100) });

export function listItems(raw: unknown) {
  const { id, limit } = Input.parse(raw); // 输入非法时抛错
  return db.items.findMany({ where: { ownerId: id }, take: limit });
}
```

## 测试

- 测试与被测代码同目录，命名为 `*.test.ts`。
- 验收标准：`pnpm typecheck`、`pnpm lint`、`pnpm test` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 提交保持小而聚焦；使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前运行 `pnpm lint && pnpm typecheck && pnpm test`。
4. 创建 PR 时附一行摘要与实际执行过的测试命令。

## 边界

- 必须：可以自由修改 `src/**` 及其同目录 `*.test.ts`。
- 必须：查看 `.env.example` 了解所需配置项。
- 必须：数据库 Schema 变更时新增迁移。
- 必须：修复 lint / 类型错误的根因，而不是压制它。
- 先询问：修改 `package.json` 依赖、CI 配置或 `infra/` 下的内容。
- 先询问：修改 `tsconfig.json` 编译选项或构建输出路径。
- 禁止：提交密钥、`.env` 或真实凭据。
- 禁止：修改已应用的迁移文件——应新增迁移。
- 禁止：用大范围 `// eslint-disable` 或 `// @ts-ignore` 让 CI 通过。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 架构与约定：`docs/architecture.md`。
- API 参考：`docs/api.md`。
