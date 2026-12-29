.PHONY: help
default: help

help: ## Display this help screen
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'
install: ## Install dependencies (needs uv: https://docs.astral.sh/uv/)
	uv sync
build: ## Build the library version
	uv build
serve: ## Run the web app on http://127.0.0.1:8005
	uv run python -m phobos.web --reload
test: ## Run the test suite
	uv run pytest --cov
lint: ## Apply the linter
	uv run ruff check --fix
format: ## Format the code
	uv run ruff format
check: ## Lint, format check and tests (no changes made)
	uv run ruff check && uv run ruff format --check && uv run pytest
