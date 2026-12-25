## What does this change?

<!-- What it does and why. Link any related issue with "Fixes #123". -->

## How was this tested?

<!-- Docker or bare metal, which distribution or TrueNAS version, which fan
     chip (nct6775, it87, ...) and drives, and what you actually exercised
     (curve or auto mode, manual control, PWM test, spin-down, ...). -->

## Checklist

- [ ] I reread the whole diff line by line, and nothing elsewhere is left out of date by it
- [ ] `black`, `ruff`, `bandit`, `mypy` and the tests pass locally (CI also checks this)
- [ ] User-facing changes have an entry under `## [Unreleased]` in `CHANGELOG.md`
- [ ] New texts of the web UI are in every file of `hddfancontrol_webui/static/i18n/`
- [ ] Documentation added or updated if required
