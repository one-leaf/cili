# AGENTS.md

Rust crate / workspace 项目。下文中的示例名称和路径（如 `Config`、`ConfigError`、`some_test`）均为占位符，请替换为项目自己的实际名称与路径。

最后校验：2026-12-15（技术栈版本与命令）。

## 技术栈

- Rust 1.100（2024 edition），通过 `rust-toolchain.toml` 固定工具链。
- Cargo 1.100、cargo-nextest 0.9、Clippy、rustfmt。

## 项目结构

- `src/` — crate 源码（`main.rs`、`lib.rs` 或模块目录）。
- `tests/` — 集成测试。
- `Cargo.toml` / `Cargo.lock` — 包定义与依赖锁定。
- `rust-toolchain.toml` — 固定 Rust 工具链版本与组件。

## 初始化

```bash
rustup show             # 确认使用固定工具链
cargo fetch             # 下载依赖
```

## 常用命令

```bash
cargo run                        # 运行主程序
cargo build                      # 调试构建
cargo build --release            # 发布构建
cargo nextest run                # 运行全部测试（推荐）
cargo test                       # 标准测试运行器
cargo test some_test             # 运行单个测试
cargo clippy --all-targets -- -D warnings   # 代码检查（警告视为错误）
cargo fmt --all                  # 格式化
cargo fmt --all -- --check       # 仅检查格式
```

## 代码风格

- 代码必须保持 fmt 与 clippy 干净。
- 优先使用 `Result<T, E>` 搭配 `?`；测试与 `main` 之外不要用 `.unwrap()` / `.expect()`。
- 库的错误类型用 `thiserror` 定义枚举。

示例 — 返回 `Result` 的配置加载：

```rust
use std::fs;
use std::path::Path;

pub fn load(path: &Path) -> Result<Config, ConfigError> {
    let text = fs::read_to_string(path)?;
    let config = toml::from_str(&text)?;
    Ok(config)
}
```

## 测试

- 单元测试写在 `#[cfg(test)]` 模块内；集成测试放在 `tests/`。
- 验收标准：`cargo fmt --all -- --check`、`cargo clippy --all-targets -- -D warnings`、`cargo nextest run` 全部通过。
- 先写失败的测试，再让它通过（TDD）。

## Git 与 PR

1. 从 `main` 切分支：`git switch -c feat/<short-name>`。
2. 使用 Conventional Commits（`feat:`、`fix:`、`chore:`）。
3. 推送前：`cargo fmt --all -- --check && cargo clippy --all-targets -- -D warnings && cargo nextest run`。
4. PR 描述：一行摘要 + 实际执行过的测试命令。

## 边界

- 必须：在 crate 源码中修改代码，保持 fmt / clippy 干净；`unsafe` 保持最小并写明 `// SAFETY:` 注释；查看 `.env.example` 了解所需配置。
- 先询问：用 `cargo add` 新增 / 升级依赖，或升级固定的工具链版本。
- 禁止：用 `unsafe` 绕过借用检查器；只为过 CI 添加 `#[allow(...)]`；提交密钥或 `.env`。

## 更多

可选示例——只链接仓库中实际存在的文档：

- 架构说明：`docs/architecture.md`。