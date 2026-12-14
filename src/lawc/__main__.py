"""Run a law-collector process: `python -m lawc api|worker`."""

import sys

from lawc.roles import main

sys.exit(main())
