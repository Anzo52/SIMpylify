# Pull Request Policy

## Scope

Each pull request should address one focused issue or feature. Large changes
should be split into reviewable parts or discussed in an issue before extensive
implementation.

Describe the behavior change, tests performed, compatibility impact, and any
hardware or pySim-specific considerations.

## Requirements

- Preserve read-only card access.
- Keep card data and payload values out of logs, test fixtures, screenshots,
  commit messages, and exported test artifacts.
- Preserve existing CSV schemas unless an intentional schema change is
  documented and tested.
- Add or update focused pytest coverage for behavioral changes.
- Run the complete test suite and report hardware limitations accurately.
- Use the pull request template and link the related issue with `Closes #123`
  only when the pull request should close it.

## Review

Maintainers may request changes or additional tests before approval. Draft pull
requests should clearly mark incomplete work.

Pull requests must pass the test workflow before merge. Maintainers may require
manual hardware validation for reader-, card-, or pySim-specific changes.
