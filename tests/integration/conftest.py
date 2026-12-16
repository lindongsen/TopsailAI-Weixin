'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-24
Purpose: Make the tool and listener modules importable from integration tests.
'''

import os
import sys

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

for relative in ("plugin_weixin", "listener"):
    absolute = os.path.join(PROJECT_DIR, relative)
    if absolute not in sys.path:
        sys.path.insert(0, absolute)
