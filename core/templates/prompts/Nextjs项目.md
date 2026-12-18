# AGENTS.md

Next.js 应用（App Router）。下文中的示例名称和路径（如 `app/orders/page.tsx`、`db.order`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Next.js 16.5（App Router）、React 19.3、TypeScript 严格模式、Node.js 26 LTS。
- 包管理器：**pnpm 12**。测试：Vitest（单元）+ Playwright（端到端）。
- 代码检查 / 格式化：带 `eslint-config-next`（flat config）的 ESLint CLI + Prettier。

## 项目结构

- `app/` — App Router 路由、布局与路由处理器（默认服务端组件）。
- `components/` — 共享 React 组件；路由专属组件就近放在 `app/` 下。
- `lib/` — 服务端工具、数据访问与感知 `NEXT_PUBLIC_*` 的配置。
- `e2e/` — Playwright 测试；单元测试以 `*.test.tsx` 与源码同目录。
- `proxy.ts` — 请求代理（Next.js 16 将 `middleware.ts` 改名为 `proxy.ts`）。
- `next.config.ts`、`eslint.config.mjs`、`package.json` — 构建 / 检查配置与脚本。

## 初始化

```bash
pnpm install
cp .env.example .env.local   # Next 读取 .env.local；不要提交到仓库
```

## 常用命令

```bash
pnpm dev               # next dev（http://localhost:3000）
pnpm build             # next build（同时做类型检查）
pnpm start             # 启动生产构建
pnpm test              # vitest run
pnpm test:e2e          # playwright test
pnpm lint              # eslint .（Next.js 16 移除了 next lint）
pnpm typecheck         # tsc --noEmit
```

## 代码风格

- 默认使用**服务端组件**；只有需要状态、副作用或浏览器 API 时才添加 `"use client"`。
- 在服务端组件 / 路由处理器中获取数据；绝不把密钥暴露给客户端包体（只有 `NEXT_PUBLIC_*` 变量会进入浏览器）。
- 组件与所属路由段一起就近放在 `app/` 下。

示例 — 获取数据的服务端组件：

```tsx
// app/orders/page.tsx（默认是服务端组件）
export default async function OrdersPage() {
  const orders = await db.order.findMany({ take: 20 }); // 在服务端执行
  return <OrderList orders={orders} />;
}
```

## 测试

- 单元测试以 `*.test.tsx` 放在组件旁；端到端测试放在 `e2e/`。
- 验收标准：`pnpm lint`、`pnpm typecheck`、`pnpm test` 通过；涉及路由 / 流程的改动需运行 `pnpm test:e2e`。
- 先写失败的测试，再让它通过（TDD）。

## Next.js 的 AGENTS.md 托管区块

- `create-next-app`（16.2+）自带 `AGENTS.md`，`next dev`（16.5+）会维护 `nextjs-agent-rules` 注释标记之间的托管区块，指向 `node_modules/next/dist/docs/` 中与版本匹配的文档。
- 合并本模板时要保留该标记与其中的内容，项目规则写在标记之外（Next.js 只重写标记之间的部分）。
- 把该区块随代码一起提交；只有自己维护文档指针时，才在 `next.config.ts` 中设置 `agentRules: false`。
- Next.js 16.1 或更早版本，运行 `pnpm dlx @next/codemod@latest agents-md`。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前：`pnpm lint && pnpm typecheck && pnpm test`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：在 `app/**`、`components/**`、`lib/**` 中修改代码；浏览器安全的配置放在 `NEXT_PUBLIC_*` 变量里。
- 必须：查看 `.env.example`，新增配置项时在这里补上占位值。
- 必须：从源头修复 ESLint 或 `tsc` 报出的问题。
- 先询问：修改 `next.config.ts`、`proxy.ts`、认证或数据库 Schema。
- 先询问：新增依赖或升级大版本。
- 禁止：在 `"use client"` 组件中引用仅服务端可见的密钥。
- 禁止：为了发布而内联关闭 ESLint 规则。
- 禁止：提交密钥（`.env.local` 与真实密钥均不进 git）。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 路由与数据约定：`docs/architecture.md`。
