"""Compatibility shim forwarding top-level `screener` to `server.screener`."""

from __future__ import annotations

import sys
import server.screener as _impl

sys.modules[__name__] = _impl
