# MeetIQ Evaluation Harness

See [MeetIQ_Benchmark_Plan.md](./MeetIQ_Benchmark_Plan.md) for the full benchmark methodology and phase specifications.

## Directory Layout

- `env/` — Environment capture (`make_env.py`) and pre-flight verification (`preflight.py`)
- `data/` — Frozen datasets, audio inputs, and `datasets.lock`
- `harness/` — Benchmark, load, evaluation, and fault-injection scripts
  - `load/` — Load generation scripts (k6 / Locust)
  - `fault/` — Fault injection configs and stubs (labelled `STUB`)
- `runs/` — Raw run outputs (`<YYYY-MM-DD>_<phase>_<gitsha>/`), gitignored
- `report/` — Report generation scripts and templates
- `claims.csv` — Claim register mapping metric IDs to verified raw artifacts
