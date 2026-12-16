# Contributing to SIMpylify

## Report or propose a change

- Search existing issues before opening one.
- Use the bug report template for reproducible defects and the feature request
  template for proposed functionality.
- Never attach real SIM exports, raw card data, ICCIDs, names, phone numbers,
  SMS content, or personal information. Redact or replace them with synthetic
  examples in every report and test.
- Security concerns should be reported privately to the repository owner rather
  than posted as a public issue.

## Development setup

SIMpylify requires Python 3.11 or newer. Use the pinned Osmocom pySim checkout
and installation steps documented in the README.

```sh
python3 -m venv .venv
. .venv/bin/activate
sh scripts/setup.sh
simpylify --check-dependencies
pytest
```

Do not overwrite an existing `../pysim` checkout or virtual environment with
uncommitted work. Verify and preserve local changes before switching revisions.

## Change requirements

- Keep card access read-only.
- Preserve sensitive-data handling: no payload-bearing logs or exceptions,
  owner-only (`0600`) exports where applicable, and clear limits for user
  supplied card IDs.
- Preserve default CSV spreadsheet-formula mitigation and reject incompatible,
  malformed, or unterminated existing exports rather than modifying them.
- Use the existing `(rows, errors)` extractor pattern and the tested synthetic
  transport fixtures for hardware-independent behavior.
- Add focused pytest coverage for behavioral changes and retain current CSV
  schemas unless a change is intentional and documented.
- Use ASCII in source files unless Unicode is already required by the behavior
  being implemented.
- Run the complete test suite before submitting:

```sh
pytest
```

## Pull requests

- Keep each pull request focused on one issue or feature.
- Include the issue number when applicable.
- Describe the behavior change, testing performed, and any hardware or pySim
  compatibility considerations.
- Do not include test artifacts containing real card data.
- Pull requests should pass the test workflow before review.
