# Code Review Quick Checklist

Quick reference checklist for a lightweight review. For the full review process, use `references/phases.md`.

## Pre-Review (2 min)

- [ ] Read PR description and linked issue
- [ ] Check PR size (under 400 lines is ideal; over 400–500 ask to split)
- [ ] Verify CI/CD status (tests passing?)
- [ ] Understand the business requirement

## Architecture & Design (5 min)

- [ ] Solution fits the problem
- [ ] Consistent with existing patterns
- [ ] No simpler approach exists
- [ ] Will it scale?
- [ ] Changes in the right location

## Logic & Correctness (10 min)

- [ ] Edge cases handled
- [ ] Null/undefined checks present
- [ ] Off-by-one errors checked
- [ ] Race conditions considered
- [ ] Error handling complete
- [ ] Correct data types used

## Security (5 min)

- [ ] No hardcoded secrets
- [ ] Input validated/sanitized
- [ ] SQL injection prevented
- [ ] XSS prevented
- [ ] Authorization checks present
- [ ] Sensitive data protected

## Performance (3 min)

- [ ] No N+1 queries
- [ ] Expensive operations optimized
- [ ] Large lists paginated
- [ ] No memory leaks
- [ ] Caching considered where appropriate

## Testing (5 min)

- [ ] Tests exist for new code
- [ ] Edge cases tested
- [ ] Error cases tested
- [ ] Tests are readable
- [ ] Tests are deterministic

## Code Quality (3 min)

- [ ] Clear variable/function names
- [ ] No code duplication
- [ ] Functions do one thing
- [ ] Complex code commented
- [ ] No magic numbers

## Documentation (2 min)

- [ ] Public APIs documented
- [ ] README updated if needed
- [ ] Breaking changes noted
- [ ] Complex logic explained

## Time Budget

This checklist is for a **lightweight quick review**. For comprehensive reviews covering architecture and performance analysis, use the full ten-phase process in `references/phases.md`; actual review time depends on the change.

| PR Size | Quick Review |
|---------|--------------|
| < 100 lines | 10–15 min |
| 100–400 lines | 20–40 min |
| > 400 lines | Ask to split |

## Red Flags

Watch for these patterns:

- `// TODO` in production code
- `console.log` left in code
- Commented-out code
- `any` type in TypeScript
- Empty catch blocks
- `unwrap()` in Rust production code
- Magic numbers/strings
- Copy-pasted code blocks
- Missing null checks
- Hardcoded URLs/credentials