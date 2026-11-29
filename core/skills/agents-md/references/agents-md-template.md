# {Project Name}

{One-line project description}

## Project Structure & Module Organization

{List 5-15 key directories with descriptions. Example:}
- `src/` - Main source code
  - `src/api/` - API handlers and routes
  - `src/models/` - Data models and schemas
  - `src/utils/` - Shared utilities
- `tests/` - Test files
- `docs/` - Documentation
- `scripts/` - Build and utility scripts

## Build, Test, and Development Commands

- `{install_cmd}`: Install dependencies
- `{build_cmd}`: Build the project
- `{test_cmd}`: Run all tests
- `{test_cmd} path/to/file`: Run specific test file
- `{lint_cmd}`: Run linter and fix issues
- `{format_cmd}`: Format code
- `{dev_cmd}`: Start development server

## Coding Style & Naming Conventions

{Describe conventions observed in the codebase. Examples:}
- Use `{naming_style}` for {variables/functions/classes}
- Import order: stdlib → third-party → local
- {Other project-specific conventions}

## Testing Guidelines

- Place tests in `{test_location}`
- Name test files as `{test_naming_pattern}`
- Use `{assertion_style}` for assertions
- {Other testing conventions}

## Commit & Pull Request Guidelines

{If commit conventions are observed:}
- Commit format: `{commit_format}` (e.g., `feat:`, `fix:`, `docs:`)
- PR title should match the primary change
- {Other conventions}

## Architecture Decisions

{Key architectural patterns and constraints. Examples:}
- API uses {REST/GraphQL/gRPC} with {auth pattern}
- State managed via {Redux/Zustand/Context}
- Database queries use {ORM/raw SQL/query builder}
- Error handling follows {pattern}
