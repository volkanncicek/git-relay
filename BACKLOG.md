# Backlog

## Next

- [ ] **Bring the repo to the repo standard (`repo-standard` skill).** Measured on 2026-11-29 against its 2026-11-29 entry: every action in `ci.yml` and `release.yml` is pinned by tag, not SHA, and no checkout sets `persist-credentials: false`; there is no `.pre-commit-config.yaml` (so no gitleaks, actionlint or markdownlint) and no zizmor job; Dependabot's cooldown and groups are unchecked. Settings: wiki and projects on, private vulnerability reporting off, CodeQL off; the rulesets exist. Next: load the skill, show the plan, apply it one concern per commit, then delete this item and name the skill's Changes date in the commit message.
- [ ] **Move `.python-version` from 3.11 to 3.15.** Python 3.15 is the current release and uv's global pin on this machine is 3.15. A dry run on 2026-11-05 (`uv pip compile pyproject.toml --python-version 3.15 --python-platform x86_64-pc-windows-msvc --only-binary :all:`) resolved every dependency from wheels. Next: `uv python pin 3.15`, `uv lock`, run the tests; leave `requires-python` as it is unless the code starts using 3.15 features.
