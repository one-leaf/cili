# AGENTS.md

Go 模块。下文中的示例名称和路径（如 `cmd/app`、`TestThing`、`./pkg/x`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Go 1.27（模块模式；模块路径在 `go.mod` 中）。
- 代码检查：golangci-lint。格式化：gofmt + goimports。测试：标准 `go test`。

## 项目结构

- `cmd/` — 程序入口（每个二进制一个子目录，如 `cmd/app`）。
- `internal/` — 私有应用包（不可被外部导入）。
- `pkg/` — 可复用的库包。
- `go.mod` / `go.sum` — 模块定义与依赖校验和。

## 初始化

```bash
go mod download         # 下载依赖
cp .env.example .env    # 本地配置；不要把 .env 提交到仓库
```

## 常用命令

```bash
go run ./cmd/app                 # 运行主程序
go build ./...                   # 构建全部包
go test ./...                    # 运行全部测试
go test -run TestThing ./pkg/x   # 运行单个测试
go test -race -cover ./...       # 竞态检测 + 覆盖率
golangci-lint run                # 代码检查
gofmt -l -w . && goimports -w .  # 格式化 + 修复 import
```

## 代码风格

- 代码必须通过 `gofmt`；CI 会拒绝未格式化的代码。
- 库代码返回错误而不是 panic；用 `fmt.Errorf("...: %w", err)` 包装错误。
- 接受接口，返回具体类型。

示例 — 地道的错误包装：

```go
func LoadConfig(path string) (*Config, error) {
    b, err := os.ReadFile(path)
    if err != nil {
        return nil, fmt.Errorf("read config %q: %w", path, err)
    }
    var c Config
    if err := json.Unmarshal(b, &c); err != nil {
        return nil, fmt.Errorf("parse config: %w", err)
    }
    return &c, nil
}
```

## 测试

- 表驱动测试写在 `*_test.go`，与代码同目录。
- 验收标准：`golangci-lint run` 与 `go test -race ./...` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前：`gofmt -l . && golangci-lint run && go test -race ./...`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：在 `cmd/`、`internal/`、`pkg/` 下修改包代码。
- 必须：查看 `.env.example` 了解所需配置；依赖变化后运行 `go mod tidy`。
- 必须：确需压制检查结果时，在 `//nolint` 后写清楚原因。
- 先询问：用 `go get` 新增依赖或手工编辑 `go.mod` / `go.sum`。
- 先询问：升级 `go.mod` 中的 Go 版本或运行 `go mod tidy -go=<newer>`。
- 禁止：提交密钥（`.env`、key、token）——它们应放在被 git 忽略的 `.env` 中。
- 禁止：使用没有原因的裸 `//nolint`。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 包结构与设计：`docs/architecture.md`。
