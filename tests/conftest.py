"""The test client calls itself `testserver`; let the terminal's host check know it."""

import os

os.environ.setdefault("LOCAL_TERMINAL_ALLOWED_HOSTS", "testserver")
