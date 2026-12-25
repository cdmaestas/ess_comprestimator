import os

# backend.core.config reads this at import time, so it has to be set before any
# test module is imported. test_end_to_end.py switches it off per test.
os.environ.setdefault("MOCK_BINARY", "true")
