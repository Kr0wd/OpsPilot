# Needs: pip install -e "backend[test]" and the simulator deps; npm ci in frontend.
.RECIPEPREFIX = >
PY ?= python
.PHONY: test lint
test:
> cd backend && $(PY) -m pytest -q
> cd simulator && $(PY) -m pytest -q
> cd frontend && npm test
lint:
> $(PY) -m ruff check backend simulator evaluation --select E9,F63,F7,F82
> cd frontend && npm run typecheck
