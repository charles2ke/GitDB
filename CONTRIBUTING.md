# Contributing

Use Python 3.11 or newer and install the development dependencies:

```bash
python -m pip install -e ".[dev]"
ruff check . && ruff format --check .
mypy
pytest -q
```

Tests mock GitHub HTTP calls. Add focused tests for behavior changes and update
the documentation and `CHANGELOG.md` when relevant. Open a pull request with a
description of the change and its verification. Report security issues
privately as described in [SECURITY.md](SECURITY.md).
