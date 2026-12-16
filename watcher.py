"""Compatibility shim forwarding top-level `watcher` to `server.watcher`."""

from __future__ import annotations

import sys
import server.watcher as _impl

if __name__ == "__main__":
    raise SystemExit(_impl.main())

sys.modules[__name__] = _impl
