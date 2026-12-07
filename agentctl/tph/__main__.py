"""agentctl/tph/__main__.py — `python3 -m agentctl.tph`.

The tph service's own entry point: `docker-compose.yml`'s `tph` service runs
exactly this command. A thin runner on purpose — every real decision is
`agentctl/tph/server.py`'s `main()`.
"""

import sys

from .server import main

if __name__ == "__main__":
    sys.exit(main())
