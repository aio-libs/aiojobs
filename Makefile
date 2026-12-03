.PHONY: all
all: test

.develop: pyproject.toml uv.lock
	@uv sync
	@uv run pre-commit install
	@touch .develop

.PHONY: setup
setup: .develop

.PHONY: lint
lint:
	uv run pre-commit run --all-files
	uv run mypy


.PHONY: test
test: .develop
	@uv run pytest tests


.PHONY: cov
cov: .develop
	@PYTHONASYNCIODEBUG=1 uv run pytest --cov=aiojobs tests
	@uv run pytest --cov=aiojobs --cov-append --cov-report=html --cov-report=term tests
	@echo "open file://`pwd`/htmlcov/index.html"

.PHONY: doc
doc: .develop
	@uv run make -C docs html SPHINXOPTS="-W -E"
	@echo "open file://`pwd`/docs/_build/html/index.html"
