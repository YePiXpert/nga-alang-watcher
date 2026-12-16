#!/usr/bin/env python3
"""Compatibility shim forwarding top-level `web_ui` to `server.web_ui`."""

from __future__ import annotations

import sys
import server.web_ui as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
