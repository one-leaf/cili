# AGENTS.md

基于 Vite 构建的 React 单页应用。下文中的示例名称和路径（如 `ItemList`、`src/api/`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- React 19.3 + TypeScript 严格模式，Vite 8 打包。运行时：Node.js 26 LTS。
- 包管理器：**pnpm 12**。测试：Vitest + Testing Library。
- 代码检查 / 格式化：ESLint + Prettier。

## 项目结构

- `src/` — 组件、hooks 以及 `src/api/` 中带类型的 API 客户端。
- `src/main.tsx` / `index.html` — Vite 入口与 HTML 外壳。
- `*.test.tsx` — 与被测代码同目录的测试。
- `vite.config.ts`、`tsconfig.json` — 构建与类型配置。
- `.env.example` — 带 `VITE_` 前缀的客户端环境变量模板。

## 初始化

```bash
pnpm install
cp .env.example .env   # Vite 只暴露 VITE_* 变量；不要把 .env 提交到仓库
```

## 常用命令

```bash
pnpm dev               # vite 开发服务器（http://localhost:5173）
pnpm build             # tsc -b && vite build -> dist/
pnpm preview           # 本地预览生产构建
pnpm test              # vitest run
pnpm test -- --watch   # vitest 监听模式
pnpm lint              # eslint . --max-warnings=0
pnpm typecheck         # tsc --noEmit
```

## 代码风格

- 一律使用函数组件 + hooks；不允许类组件。
- 保持组件纯净；副作用放在 `useEffect` 或事件处理器中。
- 只有 `VITE_` 前缀的环境变量会进入客户端，因此绝不要把密钥放进打包产物能读到的变量里。

示例 — 小而可测的组件：

```tsx
type Props = { items: string[] };

export function ItemList({ items }: Props) {
  if (items.length === 0) return <p>Empty list</p>;
  return <ul>{items.map((i) => <li key={i}>{i}</li>)}</ul>;
}
```

## 测试

- 测试与代码同目录，命名为 `*.test.tsx`；查询元素优先用 role / 文本，而不是 test ID。
- 验收标准：`pnpm lint`、`pnpm typecheck`、`pnpm test` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前：`pnpm lint && pnpm typecheck && pnpm test`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：代码写在 `src/**` 下，通过 `src/api/` 中带类型的 API 客户端调用后端。
- 必须：密钥保留在服务端；从源头修复 lint 问题。
- 必须：推送前运行 `pnpm lint && pnpm typecheck && pnpm test`。
- 先询问：新增运行时依赖或修改 `vite.config.ts`、`tsconfig.json` 等构建配置。
- 禁止：把 API 密钥放进 `VITE_*` 变量，或为了通过 CI 而内联关闭 ESLint。
- 禁止：提交密钥（包括 `.env`）。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 组件与状态约定：`docs/architecture.md`。
