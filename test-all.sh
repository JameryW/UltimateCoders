#!/usr/bin/env bash
set -euo pipefail

# Run all test suites: Rust + Python + TypeScript.
# Exits non-zero if any suite fails.
#
# Usage: ./test-all.sh [--rust-only | --python-only | --ts-only | --dashboard-only]
#   no flag  → run all suites

cd "$(dirname "$0")"

run_rust() {
	echo "=== Rust tests (cargo test --workspace) ==="
	cargo test --workspace
}

run_python() {
	echo "=== Python tests (pytest) ==="
	if [ -x .venv/bin/pytest ]; then
		.venv/bin/pytest tests/python/
	else
		echo "⚠ .venv/bin/pytest not found; falling back to system pytest"
		PYTHONPATH=python pytest tests/python/
	fi
}

run_ts() {
	echo "=== TypeScript tests (bun test) ==="
	( cd packages/uc-orchestrator && bun test )
}

run_dashboard() {
	echo "=== Dashboard tests + production build ==="
	if command -v pnpm >/dev/null 2>&1; then
		( cd dashboard && pnpm test && pnpm run build )
	else
		( cd dashboard && npm test && npm run build )
	fi
}

case "${1:-all}" in
	--rust-only)   run_rust ;;
	--python-only) run_python ;;
	--ts-only)     run_ts ;;
	--dashboard-only) run_dashboard ;;
	all)
		run_rust
		run_python
		run_ts
		run_dashboard
		echo "=== All suites done ==="
		;;
	*)
		echo "Usage: $0 [--rust-only | --python-only | --ts-only | --dashboard-only]" >&2
		exit 2
		;;
esac
