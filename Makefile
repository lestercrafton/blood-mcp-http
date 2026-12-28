export BLOOD_TOOLCHAIN_AUTO := 0
export BLOOD_OFFLINE := 1
export PYTHONDONTWRITEBYTECODE := 1

BLOOD ?= $(HOME)/.blood/bin/blood
PYTHON ?= python3

.PHONY: all check lint test test-prop build negative conformance test-bridge test-mcp bench recount bench-accepted recount-accepted wasm-check agensi-check clean

all: check lint test test-prop build negative conformance test-bridge test-mcp recount recount-accepted agensi-check wasm-check

check:
	$(BLOOD) --json check

lint:
	$(BLOOD) lint

test:
	$(BLOOD) test

test-prop:
	$(BLOOD) test --seeds 256 --engine vm
	$(BLOOD) test --seeds 256 --release

build:
	$(BLOOD) build cli.main --release --opt 3 -o cli/blood-mcp-http

negative:
	$(PYTHON) -I bench/verify_negative.py

conformance: build
	$(PYTHON) -I bench/conformance.py

test-bridge: build
	$(PYTHON) -I bench/test_http_bridge.py

test-mcp: build
	$(PYTHON) -I bench/test_mcp.py

bench: build
	$(PYTHON) -I bench/run_bench.py

recount:
	$(PYTHON) -I bench/recount.py

bench-accepted: build
	$(PYTHON) -I bench/run_accepted_benchmarks.py

recount-accepted:
	$(PYTHON) -I bench/recount_accepted.py

wasm-check:
	@if command -v wasm-ld >/dev/null 2>&1; then \
		echo "wasm-ld found; core/ currently has no @export FFI entrypoints"; \
	else \
		echo "wasm32 skipped: wasm-ld not installed locally"; \
	fi

agensi-check:
	$(PYTHON) -I agensi/blood-mcp-http-check/scripts/mcp_http_verify.py demo
	$(PYTHON) -I agensi/blood-mcp-http-check/scripts/mcp_http_verify.py example | $(PYTHON) -I agensi/blood-mcp-http-check/scripts/mcp_http_verify.py verify

clean:
	rm -f cli/blood-mcp-http core/blood-mcp-http *.wasm *.profdata
	find . -name '__pycache__' -type d -exec rm -rf {} +
	find . -name '*.pyc' -delete
