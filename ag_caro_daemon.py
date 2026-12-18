#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ag_caro_daemon.py — chạy native_caro_bot với engine AlphaGomoku (rule 8 = CARO6)."""
import os
import sys

os.environ.setdefault("GVH_ENGINE", "alphagomoku")
os.environ.setdefault("AG_RULE", "8")

import native_caro_daemon  # noqa: E402


if __name__ == "__main__":
    sys.exit(native_caro_daemon.main())
