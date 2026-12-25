# Backlog

## Next

- [ ] **State a disclosure timeline in `SECURITY.md`.** It links to private reporting but does not say when a reporter may disclose. Measured on 2026-12-25; `python ~/.claude/skills/repo-standard/audit.py git-relay` re-measures it. Next: add keyexec's sentence after the one about the fix: "The advisory is published with the fix; if no fix has shipped 90 days after your report, you are free to disclose it yourself."
- [ ] **Declare ty with a lower bound instead of a minor pin.** Dependabot rewrites a `~=` requirement into a range (keyexec's PR 16 turned `ty~=1.2.0` into `ty>=1.2,<1.5`), so the pin does not hold, and `uv.lock` already fixes the version. Next: change `ty~=1.5.0` to `ty>=1.5` in `pyproject.toml`, rewrite the comment above it, which explains the pin, so it only says why ty runs beside pyright, and run `uv lock`.
