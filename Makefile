# Needs: pip install -e "backend[test]" and the simulator deps; npm ci in frontend.
.RECIPEPREFIX = >
PY ?= python
.PHONY: test lint check install
test:
> cd backend && $(PY) -m pytest -q
> cd simulator && $(PY) -m pytest -q
> cd frontend && npm test
lint:
> $(PY) -m ruff check backend simulator evaluation --select E9,F63,F7,F82
> cd frontend && npm run typecheck

# Everything CI runs: lint, typecheck, tests, frontend build. `make install` first on a fresh clone.
check: lint test
> cd frontend && npm run build

install:
> $(PY) -m pip install -r requirements-dev.lock
> cd frontend && npm ci
