# Contributing

Shikiri is small on purpose: standard library only, no dependencies.

- Run tests before submitting:
  `python3 tests/test_shikiri.py && python3 tests/test_mcp.py && python3 tests/test_regressions.py && python3 tests/test_github.py`
- New mechanisms need a test that tries to break them, not just one
  that uses them. The defect-hunting role applies to this repo too.
- Honest trust boundaries over impressive claims: if a mechanism only
  works under assumptions, say so in the README.
