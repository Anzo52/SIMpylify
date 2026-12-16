# Agent Instructions

Instructions for Copilot, Codex, and other coding agents working on SIMpylify.

## Setup and validation

```sh
python3 -m venv .venv && . .venv/bin/activate
sh scripts/setup.sh            # pinned Osmocom pySim + test extras
simpylify --check-dependencies
python -m pytest
```

Debian/Ubuntu need `libpcsclite-dev swig` to build pyscard. Never install the
unrelated `pySim` package from PyPI.

## Non-negotiable rules

- Card access stays read-only: no PIN entry, authentication, writes, cloning,
  brute-force FID scanning, or access-control bypass.
- Never log or print card payloads, ICCIDs, labels, names, numbers, or SMS
  text. Exception text from decoders is sensitive.
- Never commit real card data. Tests use synthetic records and temporary
  files/databases. The default suite must not require hardware.
- Extractors return `(rows, errors)`, keep `COLUMNS`, and must not import
  persistence code.
- Preserve partial results and raw data; report failures explicitly.
- Do not weaken existing tests to fit a change.

## Process

- Follow `docs/CONTRIBUTING.md`, `docs/PR_POLICY.md`, `docs/ISSUE_POLICY.md`,
  and `docs/THREAT_MODEL.md`. Use the PR template.
- One focused issue per PR; check `docs/ROADMAP.md` and open issues first.
- Update README, `docs/`, and `CHANGELOG.md` with behavior changes.
- Do not merge PRs, create tags, publish releases, or upload to (Test)PyPI
  without explicit maintainer approval.
- Do not claim hardware validation, installation, or release readiness unless
  the checks were actually performed.
