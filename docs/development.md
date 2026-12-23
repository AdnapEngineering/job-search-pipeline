# Development

[← README](../README.md)

[Files](files.md) says what each file does. [`AGENTS.md`](../AGENTS.md) has the rules for changing the code, for people and AI agents alike.

## Tests

```bash
uv sync                                       # includes ruff and mypy, pinned to the versions CI uses
uv run ruff check .
uv run mypy
uv run python -m unittest discover -s tests -b
```

GitHub Actions runs the same lint, type check and tests on Python 3.13 and 3.15 for every pull request and push to `main`, installing from `uv.lock` ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)). It fails when `pyproject.toml` changed without a matching lockfile, so run `uv lock` after editing dependencies and commit `uv.lock` with them; `uv lock --upgrade-package NAME` moves one dependency to its newest allowed version.

The tests load `tests/fixtures/search_config.json` (a made-up search) through `tests/_fixture_config.py` and write only to a temporary directory, so they pass whatever your own `config.json` says and never touch `data/`. `-b` hides what passing tests print; a failing test still shows its output.
