# Grocery Finder

[Русский](README.md) · **English**

A local catalog for comparing grocery prices and nutrition, including calories, protein, fat, and carbohydrates. Check discounts, save products to your wishlist, view store-specific price history, and build a shopping list.

| Task | What the service does |
| --- | --- |
| Compare groceries | Shows prices and nutrition from connected catalogs |
| Track a product | Maintains a wishlist, a background queue, and price history for individual stores |
| Plan a shopping trip | Builds a shopping list and exports the route as a PDF |
| Test an integration | Provides a web interface and a local HTTP MCP endpoint |

## Run locally

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m grocery.server
```

The server listens on `127.0.0.1:8847`. Check it with `curl -fsS http://127.0.0.1:8847/health`. The [web interface](http://127.0.0.1:8847) is available at that address and HTTP MCP at `/mcp/`. For stdio MCP, run `.venv/bin/python -m grocery.proxy` from the repository root.

For custom areas, create `.runtime/location.json` using [location.example.json](location.example.json) as a template, then restart the server. The examples use public landmarks. The bundled demo branch directory uses a rounded center. To use your own branch directory, create `.runtime/coverage-home-3km.json` with the fields in `grocery/coverage-home-3km.json`. Verified prices come from the local history and live catalogs.

## Background reads

HTTP adapters perform regular searches. Isolated browser adapters use store-specific configuration from `.runtime/background-<store>.json` and the configured Python and browser executables. They run headlessly. Store sessions, keys, and personal configuration in `.runtime`.

```sh
.venv/bin/python -m grocery.background_maintenance
```

The command processes one bounded batch and can be called from a local scheduler. The [queue page](http://127.0.0.1:8847/catalog-progress) shows paused jobs and checkpoint positions.

For PDF export, install `reportlab` and `Pillow`. Set `GROCERY_PDF_FONT_DIR` to a directory with Noto Sans Regular and Bold or DejaVu Sans. PDFs use Python from the current environment by default. Set `GROCERY_PDF_PYTHON` to use another interpreter.

## Checks and maintenance

```sh
.venv/bin/python -m pip install pytest pytest-asyncio
.venv/bin/python -m pytest -q tests/test_jobs.py tests/test_dixy_catalog.py tests/test_backlog_jobs.py tests/test_background_maintenance.py
```

The [backlog](BACKLOG.md) covers current status and readiness criteria. The [benchmark measurements](docs/benchmarks/measurements.json) record queue performance, wishlist operations, checkpoint writes, recovery, and latency for on-demand requests.

Create a local backup with `.venv/bin/python -m grocery.backup`. Use `--help` to list the arguments. To reproduce the benchmarks, create `docs/benchmarks/snapshot` with a copy of the test data and `docs/benchmarks/before/grocery` with the baseline version. Then run `.venv/bin/python docs/benchmarks/bench.py --source .`. Both directories are ignored by Git.

## Update a working copy on macOS

GitHub Actions installs dependencies and checks the queue, recovery, and HTTP pages on each push and pull request. In a working copy with `gh` configured, run `./run.command --update` from the project root.

The updater selects a passing commit on `main`, waits for the checks, and verifies the configured areas, marks, and queue registry after restart. If startup fails, it restores the previous commit. Addresses and local data stay in `.runtime`. Set local PDF preferences through `.runtime/pdf-python`, `.runtime/pdf-fonts`, or environment variables.
