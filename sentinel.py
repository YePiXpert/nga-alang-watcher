"""Compatibility shim forwarding top-level `sentinel` to `server.sentinel`."""

from __future__ import annotations

import sys
import server.sentinel as _impl

sys.modules[__name__] = _impl
