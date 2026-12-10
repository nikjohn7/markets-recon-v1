# Markets Recon

Markets Recon extracts investment views from source documents and ties each
view to evidence. The Python engine includes a fixed 396-leaf taxonomy,
deterministic scoring, evidence checks, reconciliation, and spreadsheet and
Word export. This repository is the V1 application source. The current
checkout provides the reviewed engine and stage-level terminal commands.
The full application and shared batch service are planned in the
[product plan](PRODUCT_PLAN.md).

## Install

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
.venv/bin/python scripts/check_installed_package.py
```

The tests use synthetic inputs and fake model runners. Some PDF and HTML tests
use PDF utilities or a Playwright browser when installed.

## Export from saved results

Set `JOB_DIR` to the private working directory outside the checkout that
contains the saved batch and firm pages.

```sh
.venv/bin/python -m marketsrecon.export --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/spreadsheets"
.venv/bin/python -m marketsrecon.summarize bind --pages "$JOB_DIR/firm-pages" --out "$JOB_DIR/binder.docx" --format-markdown
```

Export creates matching CSV and XLSX files for results and failures. The binder
combines existing firm pages in filename order and keeps clickable source
links. Use `--format-markdown` for nested bullets, subheadings, and inline code
spans. Both commands run offline.

## Process source documents

Prepare a source CSV with your own document paths. A Markdown source may have
a paired PDF.

```csv
firm,date,source,url,local_file,pdf_file
Example Capital,,Quarterly outlook,,inputs/outlook.md,inputs/outlook.pdf
```

Set `JOB_DIR` to a private working directory outside the checkout. Run extraction
with the approved model setup and keep `source_records.json` alongside
`output.csv`.

```sh
.venv/bin/python -m marketsrecon.run --sources inputs/sources.csv --run-id batch --out-root "$JOB_DIR"
.venv/bin/python -m marketsrecon.reconcile --outputs "$JOB_DIR/batch/output.csv" --out-dir "$JOB_DIR/batch/reconciled" --no-llm
```

The reconciliation command applies the deterministic rule to calls for the
same firm and leaf. The optional `--near-leaf` stage uses a model to review
related leaves. Use `--help` on each command to see its options.

Generate summaries from the same results file used for export.

```sh
.venv/bin/python -m marketsrecon.summarize digest --run "$JOB_DIR/batch" --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/digests"
.venv/bin/python -m marketsrecon.summarize firmpages --digests "$JOB_DIR/digests" --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/firm-pages"
```

Review flagged results and regenerate summaries after a material review change.

Extraction, model-assisted reconciliation, and summary generation need a
configured and authorized model runner. The current development adapter uses
external model CLIs. PDF OCR and saved HTML rendering also need their
respective system tools. Use the offline commands above to work from saved
machine results and firm pages.

- [Spreadsheet output guide](docs/OUTPUT_GUIDE.md)
- [Authoritative results contract](docs/RESULTS_CONTRACT.md)
- [Model-call records and provenance](docs/MODEL_RECORDING.md)

## Development

See [current state](STATE.md) and [Task 01, Shared resumable batch runner](tasks/01-resumable-batch-runner.md).
[AGENTS.md](AGENTS.md) is the shared guide for implementation and review.
