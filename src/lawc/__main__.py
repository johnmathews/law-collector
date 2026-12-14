"""Run a law-collector command: `python -m lawc api|worker|run|...` (the image's entry point)."""

import sys

from lawc.cli import main

sys.exit(main())
