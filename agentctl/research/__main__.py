"""``python3 -m agentctl.research`` — the reader's service entry point.

The Compose service's ``command`` names this module, exactly as ``tph``'s names
``agentctl.tph``. It serves until the process is stopped, and it starts no
database connection and no model.
"""

import sys

from .server import main

if __name__ == "__main__":
    sys.exit(main())
