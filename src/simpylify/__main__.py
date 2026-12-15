"""Run the CLI with its return value as the process exit status."""

from .cli import main

raise SystemExit(main())
