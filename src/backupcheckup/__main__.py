"""Allow ``python -m backupcheckup``."""

import sys

from backupcheckup.cli import main

sys.exit(main())
