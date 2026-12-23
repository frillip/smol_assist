"""smol-assist reference Linux client.

A field client: it asks the service for the broadcast integers
(content=fields), builds the receiver's assistance frames itself with the
same encoder the server uses (smol_assist.ubx_mga), and writes them to the
receiver through gpsd or the device itself, paced by the receiver's MGA-ACK.

    smol-assist-inject     python -m smol_assist_client.inject
    smol-assist-client-watch  python -m smol_assist_client.watch
    smol-assist-validate   python -m smol_assist_client.validate

Standard library only: Python 3.11+ (tomllib), or 3.9+ with the tomli package.
"""

from __future__ import annotations

import sys
from pathlib import Path

CLIENT_VERSION = "0.1.0-dev"

try:                                                    # installed with the service package
    from smol_assist import ubx_mga  # noqa: F401
except ImportError:                                     # or run from a checkout of the repository
    _service = Path(__file__).resolve().parents[2] / "service"
    if (_service / "smol_assist" / "ubx_mga.py").is_file():
        sys.path.insert(0, str(_service))
    from smol_assist import ubx_mga  # noqa: F401,E402
