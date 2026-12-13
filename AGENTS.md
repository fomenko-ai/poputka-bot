# Project Coding Rules

These rules apply to AI-assisted code changes in this repository.

1. Before making changes that affect more than two modules or files, propose an architectural option first and wait for user approval.
2. Change tests only after the user has approved the changes in the main project code.
3. If information is insufficient, questions arise, or implementation or architecture admits multiple interpretations, stop and ask the user for clarification before proceeding.
4. Write and maintain documentation in `README.md` and `docs/` in Russian.

## Agent Work Records

1. Before changing project files, create a task record from `.agent-work/template.md` in
   `.agent-work/active/` and fill in its goal, acceptance criteria, constraints, plan, and next
   action.
2. Keep the active record current at significant checkpoints and before handing work off or ending
   an unfinished session.
3. When the task is complete, update the verification and result, then move the record to
   `.agent-work/completed/` as described in `.agent-work/README.md`.
4. Do not include secrets, raw logs, or private reasoning in agent work records.

## Architecture Decisions

1. Create a decision record in `docs/decisions/` only for a significant, long-lived architectural
   choice with meaningful alternatives or consequences.
2. Use `docs/decisions/template.md`; do not create decision records for routine implementation
   details.
3. Keep accepted decision records in Git. Mark replaced records as `superseded` and link to the
   replacement instead of deleting them.
4. Update regular project documentation after accepting a decision so it continues to describe
   the current behavior; a decision record explains why the choice was made.

### Python and Tooling

1. Support Python 3.14.
2. Use Ruff as the only formatter, linter, and import sorter.
3. Use ty for static type checking; do not add mypy.

## Required Verification

After changing files, run the narrowest relevant check first. Before handing off a completed
change, run the full quality gate:

```bash
./scripts/ci.sh
```

Do not run the commands contained in `scripts/ci.sh` separately unless diagnosing a failure. The
script already runs `uv sync --locked`, all pre-commit hooks, Ruff, ShellCheck, ty, unit and
integration tests, and verifies that hooks leave no unstaged changes.

## Commit Message Rules

Follow the existing linear commit history style:

1. Use an English Conventional Commit subject: `<type>: <imperative summary>`.
2. Prefer the existing types: `feat`, `fix`, `refactor`, and `chore`.
3. Keep the subject short, lowercase after the type, and without a trailing period.
4. Do not add a scope unless it materially clarifies a broad or ambiguous change.
5. Base the message on the staged diff (`git diff --cached`), not on unrelated working-tree changes.
6. For broad commits, name the dominant user-visible change in the subject and put supporting refactors, docs, or tests in the body only when needed.
