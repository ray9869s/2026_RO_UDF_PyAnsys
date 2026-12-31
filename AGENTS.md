# AGENTS.md

Handoff for the next agent (Claude Code, Codex, Cursor). This file is the
live campaign. The longer project guide — UDF immutability, path builders,
cross-platform tests, metrics — is `docs/AGENTS.md`. Read that before
changing shared helpers. This checkout cannot see the Windows data disks.
Do not invent transcript lines, hashes, or leaf contents.

Code is edited in WSL. Ansys Fluent 25.1 runs only on the Windows host
(Git Bash, repo `C:/pyfluent`, prompt host `DESKTOP-3EO9RAJ`). Sync is
`git push` from here and `git pull` there, and only when the host queue
is idle. One Fluent session at a time (`processor_count = 50`). A second
session fights the license and loads another multi-million-cell case.

## Repo layout

```
src/ro/                 paths, manifests, solver helpers, monitors
src/ro_2d_pilot/        2D pilot. It does not change the 3D campaign.
scripts/solver_code_260616.py
scripts/meshing_code_260616.py
scripts/batch_solver_sweep.py
scripts/batch_report_extract.py
scripts/campaign_v3.py
scripts/convergence_audit.py
scripts/mfbo/           mesh_study_case, job_queue, reextract, locate
configs/run_config.py
configs/mesh_spec_v3.json
udfs/260822_RO_UDF.c    production UDF. Dated files stay byte-identical.
tests/
docs/AGENTS.md
```

CLI scripts need the host or WSL venv (`pip install -e .`). Pytest uses
`pythonpath = ["src"]` and does not launch Fluent.

## Entry points

- `scripts/mfbo/mesh_study_case.py` — mesh, solve, and extract one case.
  Campaign jobs share `_study_argv` in `scripts/campaign_v3.py`: pmdb
  geometry, mesh spec, `--reuse-mesh`, `--checkpoint-every 200`,
  `--convergence-profile campaign_v3`. `--mesh-only` does not solve.
  `--continue-iterations` / `--continue-every` extend a finished final.
  `--max-iterations` overrides the cap. Live CP is off by default
  (infeasible in Fluent 25.1, see pitfalls); `--cp-live` opts back in,
  `--no-cp-live` is accepted as a no-op for old queues. `--max-aspect-ratio 250`
  selects a hard global ceiling and a distinct `_ar250` mesh leaf.
  `--require-mesh` never meshes (fails fast without the mesh leaf).
  `--init-from <run leaf>` is a fresh solve initialised from that leaf's
  PASS final on the same mesh (counter and UDF ramp restart).
- `scripts/campaign_v3_main_queue.py` — the 52-job main queue
  (2026-11-22 order, `_ar250` for the four contact geometries,
  `--require-mesh` solves, per-job timeouts); `--dry-run` /
  `--emit-queue`. See the 2026-11-22 current state.
- `scripts/campaign_v3_followup_queue.py` — the 2-job follow-up queue
  (`u0p2_p6M` `--init-from` the same mesh's `u0p1_p6M`: D2450_a30 on the
  standard mesh, D1225_a30 on `_ar250`); `--dry-run` / `--emit-queue`.
- `src/ro/bulk_cup.py` — benchmark `c_b` = window mixing cup from the
  x-normal boundary massavg (2026-11-22); net-flux cup and inlet-reference
  CP; recompute of old leaves from saved columns for `--compare` /
  `--seminar-csv`.
- `scripts/mfbo/diagnose_c_b_definitions.py` — one-off, by hand, not
  queued: massavg vs net-flux cup on every boundary plane plus a mid-cell
  plane per cell, on a copy of one leaf.
- `scripts/campaign_v3.py` — 31 geometries, p6M, on
  `C:/ro_data_mfbo/campaign_v3`. Velocity order is 0.2, then 0.1, then
  0.3 m/s, followed by 0.05, 0.15, 0.25 m/s. The additional run cases
  are `u0p05_p6M`, `u0p15_p6M`, `u0p25_p6M`; every setting other than
  inlet velocity and run identity is inherited from `u0p2_p6M`.
  `--emit-queue` writes JSON; without `--run-id` it now selects all
  six speeds (186 jobs). Repeat `--geo-id` to restrict geometries.
  `--max-iterations FAMILY=N` is repeatable, defaults to 2000 for
  every family (`diamond`, `empty`, `ml`, `pillar`, `sin`), and applies
  to solves. `--no-cp-live` (no-op) and `--cp-live` pass through to solves.
  `--max-aspect-ratio 250` selects sensitivity meshes for emission,
  mesh tables, comparisons, and seminar CSVs. `--compare` reads
  `campaign_reextract_v2`. It does not launch Fluent on import.
- `scripts/mfbo/benchmark_expansion.py` — the campaign_v3 benchmark
  expansion (`C:/ro_data_mfbo/bx1`): the 60 missing geometry x velocity keys
  (36 by default, the 24 sinusoidal ones only with `--include-sin`), each the
  original campaign_v3 solve command with `--require-mesh` on the original
  mesh. `plan` (WSL), read-only `preflight`, `prepare`, `run --only b01` (the
  single trial), `review-trial --approve`, then `run`. See
  `docs/BENCHMARK_EXPANSION_BX1.md`.
- `scripts/mfbo/job_queue.py` — one job at a time. Sidecars are
  `<queue>.state.json`, `<queue>.lock`, `<queue>.stop`,
  `<queue>.summary.log`, and `logs/<id>.log`. Exit 0 when nothing failed,
  2 when a job failed, 1 on preflight. A lock held by a live pid refuses
  another start. Every runner also holds the host lock
  (`ro.host_lock`, `RO_HOST_LOCK`, default `~/.pyfluent/fluent_host.lock`),
  so a second queue file refuses to start, and before each job a Fluent
  process still alive after a 120 s grace (`RO_ORPHAN_GRACE_S`) refuses
  the start (exit 1, job stays pending). If the process table cannot be
  read (PowerShell/CIM error, timeout), the runner and `pending_checks`
  stop with `Could not list Windows processes ...` (exit 1) instead of a
  traceback. Override only after checking Task Manager by hand:
  `RO_PROCESS_SCAN=skip` (prints a warning and skips the live-Fluent
  check for that run). `succeeded` means exit 0 only;
  the state record and summary line (`gate=`) carry the leaf's
  `convergence_quality` from `RO_JOB_RESULT`. A job may set `timeout_s`;
  `run --job-timeout-hours H` sets the default. A timed-out job's process
  tree is killed and the job fails with `JOB_TIMEOUT` in its log.
- `scripts/mfbo/reextract_runs.py` — re-extract a leaf outside production.
  Renames `post/reports` to `post/reports_prev_<UTC>/` and copies the run
  `manifest.json` into that archive.
  `--copy-from-production` copies the leaf, the mesh, and the geometry.
  It never points Fluent at `C:/ro_data`.
- `scripts/convergence_audit.py` — PASS leaves only. Stop iteration,
  continuity, nacl, and the last-20 / last-100 relative change of LMH,
  spacer pressure drop, and CP. Report files are the source of record.
- `scripts/mfbo/locate_mass_imbalance.py` — read-only diagnosis. Copies
  the leaf under `--data-root` and bins mass imbalance. Writes
  `mass_imbalance.md`, `top_cells.csv`, `histogram.csv`, `summary.json`.
- `scripts/host/pending_checks.sh` / `.cmd` — Windows-only sequential
  pending checks, individual logs and append-only PASS/FAIL summary.
  They never pull or launch long solves. `pending_checks.py --plan` is
  read-only and can be run in WSL.
- `scripts/campaign_v3_reextract.py --emit-queue <json>` — observes the
  campaign root and emits one full re-extract job for each `u0p2_p6M`
  final that is PASS or whose `post/reports` is stale (sidecar hash ≠
  manifest final hash: every continued leaf, and D2450_a60 with no gate).
  It prints `STALE`/`SKIP` lines and skips a leaf whose final pair or
  manifest hashes are missing. Each job hashes the final pair against the
  manifest before archiving `post/reports`; existing queues are refused.
  `--emit-queue <json> --snapshot S_a072_l3465:2000 --snapshot
  S_a072_l3465:2500` emits snapshot jobs instead: each extracts the saved
  `*_iter_<N>` pair into `post/reports_iter<N>_meanfirst/` and never
  touches `post/reports` or writes the run manifest (no gate, no
  `analytic_cwall` sync, no hang record, no wall-time stamp). Its own
  sidecar records `kind=snapshot`, `snapshot_iteration`, the snapshot
  `snapshot_case_sha256`/`snapshot_data_sha256`, file provenance and the
  leaf's final hashes at the time; its quality is `UNAVAILABLE` (the
  leaf's residual history runs past the snapshot).
  Job ids are short: `rx-<geo>` and `snap-<geo>-<N>` (a geometry with
  two leaves gets `-m<8 hex of mesh id>`); every queue writer checks ids
  against `job_queue`'s pattern (`ro.job_ids`, ≤ 80 chars) before
  writing. `--geo GEO_ID` (repeatable) limits the full jobs to those
  geometries and combines with `--snapshot` in one queue (without it,
  every PASS final is emitted again). `--extract-wall-cap-hours H` sets the per-attempt extract cap
  for the job (with `--emit-queue`, for every emitted job).
- `scripts/repair_final_from_iter.py --run-leaf <leaf> [--apply]` — for a
  leaf whose continue was stopped mid-chunk (manifest `RUNNING`, no
  final hashes; D2450_a60). Dry run by default. Hashes the final pair,
  finds the one saved `*_iter_<N>` pair with the same hashes (sizes
  first), takes `stop_reason` from `continue.chunks[N]` (or
  `--stop-reason`), and records the final hashes, `iterations_run=N`,
  that stop reason and `final_provenance=repaired_from_iter_<N>`
  (details in `final_repair`); the gate stays cleared, so the emitter
  then lists the leaf as `STALE`. Refuses with no match, more than one
  match, a `BROKEN` marker, or recorded hashes that differ from the files.
  The re-extract of a repaired leaf takes `continuity_final` from
  transcript row `N` (not the stopped chunk's tail; with no row `N` the
  gate is UNKNOWN, never PASS) and leaves the monitor-change columns blank.

Workers stay dated: `meshing_code_260616.py`, `solver_code_260616.py`.
Paths go through `ro.paths`. A leaf is
`runs/<family>/<geo_id>/<mesh_id>/<run_id>/`.

Reporting binds a row to its final: `campaign_v3` `leaf_metrics`,
`--compare` and `seminar_cases.csv` use `post/reports` only when its
`extract_source.json` hashes equal the manifest final hashes
(`ro.report_binding`); otherwise the metrics are blank and
`report_binding` says why. Exception, v2 baseline only: in `--compare`
a v2 leaf with no hash evidence at all (no final hash on the manifest
and none on the sidecar, or no sidecar) is reported with
`v2_report_binding=unverified`, and `--compare` prints the
bound/unverified/blank counts. Any hash present on both sides that
differs is checked first and blanks the row; partial evidence (hashes on
one side only), a `BROKEN` marker or missing reports also stay blank.
Unverified rows get no `cp_rel_change` unless `--include-unverified-v2`
(then `cp_rel_change_includes_unverified=True`). v2 CP
(`cpc_window_avg_area`) is the mean-first value when no v2 window face
is saturated: `cp_q999_window_flux` < 3 (`V2_SATURATION_Q999_MAX`; a
dead-zone face sits at the Y=1 ceiling, CP ≈ 28) and no recorded
`dead_zone_area_fraction_window` above 0. `v2_cp_status` names the rule
and values (`ok: no saturated faces (q999=… < 3), …`); otherwise `v2_cp`
is blank and the status says why (no q999, saturated faces, dead zone
present). `v2_cp_canon_minus_area_abs` is informational only: the canon
(per-face ratio, per-cell k_N) differs from the area mean by 2e-4–2.3e-3
on unsaturated rows, so the earlier 1e-4 canon rule (it blanked 11 of 31
u0p2 rows) is gone. v3 and `seminar_cases.csv` stay strict. Extracts write `post/<dir>.tmp_<id>`,
move the target sidecar aside (`extract_source.invalidated_<UTC>.json`)
and clear the manifest `convergence_quality` at start, and end in
`ro.atomic_reports.publish_extract`: hash the final pair, write the
staged sidecar with `report_generation=<id>`, swap the staged directory
in (the replaced one is kept as `<dir>_prev_<UTC>`; a failed swap puts it
back), and only then write the gate with
`convergence_quality_report_generation=<id>`. Any later exception clears
the gate again, as do a watchdog hang kill and a failed mean-first
validation in `campaign_v3_reextract.py`. A gate whose generation differs from the sidecar's, or
a cleared gate next to reports that carry a generation, does not bind
(the re-extract emitter then lists the leaf as `STALE`). `reextract_runs` invalidates the sidecar and the gate before
it renames `post/reports`. A failed extract leaves its staging directory
for inspection and no PASS. Staging dirs (`post/<dir>.tmp_<id>`) are
never read by reporting, the emitters, the binding check,
`validate_load_bearing_summary_csvs.py` or the inventory log scan.
`report_extract_timing.json` in a staging dir is rewritten after every
phase (`in_progress`, `active_phase`, `slowest_phase`), so a killed
extract shows where it was; the attempt log has `EXTRACT_PHASE` lines.
Prune staging dirs after inspection, with no queue running on that leaf:
`Get-ChildItem C:\ro_data_mfbo\campaign_v3\runs -Directory -Recurse -Filter "*.tmp_*" | Select FullName, LastWriteTime`
to list them, then `Remove-Item -Recurse -LiteralPath <dir>` for each
one you have read (never by wildcard while an extract runs: the live
attempt writes its own `reports.tmp_<UTC>_<pid>`).

## Data roots

| Root | What it holds | Writes |
| --- | --- | --- |
| `C:/ro_data` | Production geometries, meshes, runs, inventory. Campaign mesh `max085_min006_cpg5_bl4_peel2` (D0817_a60 uses `m_max` 0.060). | Never. Read, or copy out. |
| `C:/ro_data_mfbo/meshstudy` | Mesh studies (bulk size, y1, contact). | Study leaves only. |
| `C:/ro_data_mfbo/campaign_v3` | Benchmark v3. Mesh id `max035_min006_cpg5_bl4_peel2_y1h020_bms034`. Geometry from `C:/ro_data_mfbo/geometries_pmdb`. Spec `configs/mesh_spec_v3.json`. | This campaign. |
| `C:/ro_data_mfbo/campaign_reextract_v2` | Re-extracted production BL4 leaves. The v3 `--compare` baseline. | Re-extract copies only. |
| `C:/ro_data_mfbo/mfbo3d` | 3D HF/MFBO studies under `studies/`. | That study. |
| `C:/ro_data_mfbo/mass_imbalance` | Copies for `locate_mass_imbalance`. | The copy and its report. |

`geometries/` under a study root are copies. The production `.dsco` is
never moved. v3 meshing uses `--geometry-suffix .pmdb` and
`--geometry-root C:/ro_data_mfbo/geometries_pmdb`.

## Hard rules

- Never write to `C:/ro_data` or `/mnt/c/ro_data`. Drivers and writers
  refuse that root through `ro.paths.refuse_production_root` (realpath,
  `..`, trailing dots, `\\?\` prefixes, junctions/samefile). Do not relax
  the refusal so a copy will load.
  The host shell sets `RO_DATA_ROOT=C:\ro_data`, so every default derived
  from it is refused too: manifest writes, the mesh run record and
  ledger, solver/meshing/extract worker start, the watchdog attempt log,
  solver-sweep and solver-rerun leaf writes and Fluent working
  directories, meshing scratch cleanup, the inventory/figure/diagnostic
  default outputs (`case_inventory`, `residual_measurement_report`,
  `make_summary_figures`, `batch_postprocess_all_cases`,
  `batch_solver_rerun`, `diagnose_*`, `probe_cff_surface_areaavg`), the 2D
  pilot root and pregenerated grid chunks. Pass an explicit
  `--output-dir` / `--out-dir` / `--output-json` outside `C:/ro_data`, or run
  diagnostics on a copy. The geometry probes now default to
  `C:/ro_data_mfbo/geom_smoke/`. Pytest drops `RO_DATA_ROOT` and blocks
  `launch_fluent` for every test (`tests/conftest.py`).
- Never `git pull` on the host while a queue is running from
  `C:/pyfluent`. The running process is the tree it started with.
  Pull only after that queue exits. Do not ask the operator to pull
  while main4 is running.
- No `job_queue.py run --resume` and no `--retry-failed` unless the
  operator asks. `--resume` retries failed jobs and appends `--resume`
  onto a `mesh_study_case` solve. A leaf whose final pair matches the
  manifest hashes then runs the extract only; a mismatch refuses. A fresh start is `job_queue.py run
  <queue.json>` with neither flag.
- Move a leaf aside instead of deleting it. Rename the directory to
  `<name>.prev_<UTC>`, UTC as `YYYYMMDDTHHMMSSZ`
  (`u0p2_p6M.prev_20261116T130000Z`). The same stamp is how
  `reextract_runs` keeps `post/reports_prev_<UTC>/`. Do not delete
  `*_iter_*` snapshots or `post/reports` to “clean” a leaf.
- Tests must pass before a commit:
  `scripts/run_full_pytest.sh`
  (`PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider`).
  WSL and the Windows host are separate runs. A WSL pass is not a
  Windows baseline. Then commit and push with a message that says why.
  The host does not see the fix until it pulls, and it pulls only when
  idle.
- On a non-trivial code change, say what you will change and wait.
  Small commits, one concern each. Ambiguous leaves: stop and ask.
- Do not overlap Fluent sessions.
- A continue never copies a differing `*_iter_<N>` snapshot over the
  final unless `continue_rewrite_identity.json` (written by the driver
  when a chunk ends at the iteration it started from) records that exact
  snapshot pair as the source and the current final as its zero-iteration
  rewrite. Otherwise it refuses; inspect the leaf. Case/data copies are
  staged as a pair (`*.copy_tmp_<UTC>_<pid>_<hex>`, previous files kept as
  `*.copy_bak_<...>` until the swap ends) and swapped in together or not
  at all. A copy that finds a leftover `*.copy_bak*` or only one file of
  the destination pair refuses (`did not finish`); restore the pair by hand.

Host shell, before any smoke or queue:

```bash
cd /c/pyfluent
source .venv/Scripts/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8
export PYFLUENT_PROJECT_ROOT='C:/pyfluent'
unset PYFLUENT_RUN_CONFIG PYFLUENT_SKIP_VALIDATION
```

A shell `RO_DATA_ROOT=C:/ro_data` is normal for production reads. Study
commands pass `--data-root` themselves. `locate_mass_imbalance` must
see `RO_DATA_ROOT` equal to the copy root (`C:/ro_data_mfbo/mass_imbalance`),
which the script sets around the copied manifest.

## Smoke first

Any change to solve, continue, or extract code needs a 20-iteration
host smoke before a long queue. Pytest does not start Fluent. The smoke
uses the real campaign_v3 mesh, UDF, and profile.

Move the real `u0p2_p6M` leaf aside first. `--case` is the base run id,
so the smoke writes that same leaf. Put the real leaf back when the
smoke is done, and only after the smoke leaf has been renamed away: in
Git Bash `mv A B` with an existing `B` moves `A` *into* `B` (how an
original once ended up inside a smoke leaf). Check `[ ! -e u0p2_p6M ]`
first or use `mv -T`. Confirm no `fluent.exe` / `fl2510.exe` is left
(`tasklist | findstr /i "fluent fl2510 cx"`) before renaming: an
orphaned Fluent holding files makes the rename fail. A cap of 20 sits inside the flux ramp (full at iteration
150, hold through 200): residual and QoI stopping stay off, and the
solve must not refuse to start. Expect residual rows 1–20,
`REF_empty_u0p2_p6M_checkpoint_000010` and `..._checkpoint_000020`
(`.cas.h5`/`.dat.h5`; names are `<geo>_<run>_checkpoint_<6 digits>`), and
a non-zero window flux in `post/reports`. The fresh smokes pass
`--keep-checkpoints`: a PASS gate otherwise deletes the checkpoint pairs
(`release_after_pass`) and the check above cannot be made. Zero residual
lines means iterate never ran. Do not start the long queue on that code.

`--init-from` smoke (after the main queue's `u0p1_p6M-D2450_a30` is
PASS; writes the real D2450_a30 `u0p2_p6M` leaf, moving the failed one
aside; the real follow-up job later moves the smoke leaf aside too).
Expect `init_from: ... final hashes verified`, `init_from: existing run
leaf moved aside to ...`, `init_from: staged source data (sha256
verified)`, `init_from: residual history and iteration counter reset`,
residual rows 1–20, `..._checkpoint_000010` / `..._checkpoint_000020`,
`init_from: first residual row is iteration 1`, and `init_from` in the
run manifest:

```text
python scripts/mfbo/mesh_study_case.py --data-root C:/ro_data_mfbo/campaign_v3 --geo-id D2450_a30 --case u0p2_p6M --m-max 0.035 --m-min 0.006 --m-cpg 5 --bl-layers 4 --membrane-bl-y1-um 2 --bulk-max-size 0.034 --peel-layers 2 --max-prism-aspect-ratio 250 --geometry-suffix .pmdb --geometry-root C:/ro_data_mfbo/geometries_pmdb --mesh-spec configs/mesh_spec_v3.json --require-mesh --checkpoint-every 10 --max-iterations 20 --convergence-profile campaign_v3 --keep-checkpoints --init-from C:/ro_data_mfbo/campaign_v3/runs/diamond/D2450_a30/max035_min006_cpg5_bl4_peel2_y1h020_bms034/u0p1_p6M
```

Fresh smoke (live CP off, the default after `430bf9b`). Expect also
`Mesh spec: accepted on effective parameters`, `Expression check result:
PASS` with the transcript window in `solver_log_<case>.txt`, and a
`FLUENT_LAUNCH pid=... cortex_pid=... fluent_host_pid=...` line:

```text
python scripts/mfbo/mesh_study_case.py --data-root C:/ro_data_mfbo/campaign_v3 --geo-id REF_empty --case u0p2_p6M --m-max 0.035 --m-min 0.006 --m-cpg 5 --bl-layers 4 --membrane-bl-y1-um 2 --bulk-max-size 0.034 --peel-layers 2 --max-prism-aspect-ratio 250 --geometry-suffix .pmdb --geometry-root C:/ro_data_mfbo/geometries_pmdb --mesh-spec configs/mesh_spec_v3.json --reuse-mesh --checkpoint-every 10 --max-iterations 20 --convergence-profile campaign_v3 --keep-checkpoints
```

The `--no-cp-live` control is now the same run. A deliberate failure
check is the same command with `--cp-live`: it must refuse before
`iterate` quoting the `cp_live_mean` table from the window, then log
`FLUENT_EXIT ... KILL_VERIFIED` (or the tree exited on its own) with no
Fluent left. Continue smoke, only on a
final that is the real 2000-iteration solution (D2450_a45 `u0p2_p6M`).
Expect new residual rows through iteration 2020, snapshots
`D2450_a45_u0p2_p6M_iter_002000` (the final saved at continue start),
`..._iter_002010` and `..._iter_002020` (case and data), and
`post/reports_iter2000`, `post/reports_iter2010`, `post/reports_iter2020`
(unpadded). Each chunk reads a continue checkpoint copied from the final
(`..._checkpoint_002000`, then `..._checkpoint_002010`); every chunk start
deletes the other checkpoints, so at most `..._checkpoint_002010` remains,
and only with `--keep-checkpoints` or a non-PASS gate. With
`--checkpoint-every 200` a 10-iteration chunk writes no in-chunk
checkpoint unless it stops early.

```text
python scripts/mfbo/mesh_study_case.py --data-root C:/ro_data_mfbo/campaign_v3 --geo-id D2450_a45 --case u0p2_p6M --m-max 0.035 --m-min 0.006 --m-cpg 5 --bl-layers 4 --membrane-bl-y1-um 2 --bulk-max-size 0.034 --peel-layers 2 --max-prism-aspect-ratio 250 --geometry-suffix .pmdb --geometry-root C:/ro_data_mfbo/geometries_pmdb --mesh-spec configs/mesh_spec_v3.json --reuse-mesh --checkpoint-every 200 --convergence-profile campaign_v3 --continue-iterations 20 --continue-every 10
```

## Known pitfalls

- Fluent expressions. A bare `udm-7` is the subtraction `udm - 7`.
  Fluent then prints `Setup contains invalid expression` and `iterate`
  returns with no residual line. Memory fields in an expression are
  `{udm-6}`, `{udm-7}`, `{udm-9}`. Fluent 25.1 named expressions cannot
  use UDM fields at all: at `3ba17ec` `cp_live_mean` listed `Valid : No`
  and the `cp_live` report failed with `name 'cp_live_mean' is not
  defined`. Solve-time live CP is therefore off by default (`--cp-live`
  keeps the code path for a later Fluent); `cp_window` is still written
  as a recorded diagnostic.
- `check_convergence` on a converged case. A finished leaf is already
  under the residual target. Leaving the check on makes `iterate`
  return immediately (`2000 -> 2000`). A continue keeps the residual
  check off and advances with `iterate(iter_count=step)` where `step`
  is the additional count. Fluent 25.1 `run_calculation` has no
  `number_of_iterations` attribute. Do not assign it, and do not write
  the settings child `iter_count` to the chunk step.
- CP949. The Korean Windows console emits bytes that are not UTF-8.
  A strict text pipe raises `UnicodeDecodeError` inside
  `_readerthread` and aborts extract. Decode with
  `ro.child_output` (`errors="replace"`). The host shell sets
  `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8`.
- `-mpi=intel`. This host has 112 logical CPUs. Fluent’s Microsoft MPI
  default aborts with `Failed to construct hwtree` (`0x8000ffff`).
  Every launch passes `-mpi=intel` (`configs/run_config.py`
  `fluent_mpi`, overridable with `RO_FLUENT_MPI`). An empty value omits
  the flag and brings the abort back.
- Hang watchdog. Solve idle 60 min, extract idle 30 min, mesh idle
  90 min (`*_hang_idle_minutes`), plus per-attempt wall caps of 48 h,
  6 h and 12 h (`*_wall_cap_hours`) that fire even while output flows
  (`HANG_REASON wall_cap`). Per job: env `RO_EXTRACT_WALL_CAP_HOURS`
  (`RO_SOLVE_…`, `RO_MESH_…`) in the queue job's `env`, or
  `campaign_v3_reextract.py --extract-wall-cap-hours`; the driver log
  prints `WALL_CAP stage=extract hours=… source=…`. D0817_a30 full
  extracts take 2.3–3.5 h (others 35–55 min). The hang is recorded on
  the leaf's manifest against the leaf's own data root, whatever
  `RO_DATA_ROOT` the driver has. A quiet attempt log, transcript, and `post/`
  tree kills the recorded PIDs, prints `HANG failure_class=hang`, and
  exits 75. stdout is read on its own thread, so a Fluent/MPI grandchild
  holding the pipe no longer blocks the stage. Hang and worker exit are
  checked before every line (a flooding grandchild cannot hold the
  stage past the 30 s drain), and the final copy of queued lines is
  bounded to 2 s. Every kill (watchdog or queue `JOB_TIMEOUT`) lists the
  process tree first and then logs `KILL_VERIFIED pids=...` or
  `KILL_INCOMPLETE survivors=...` after up to 30 s. `KILL_VERIFIED`
  needs a successful pre-kill tree listing and every listed pid gone; a
  survivor or a failed listing (before or after the kill,
  `tree_listing_error=` / `verify_listing_error=`) is `KILL_INCOMPLETE`.
  Each `taskkill /T /F` is bounded to 60 s (a timeout is logged, then the
  tree is still verified), and the worker wait after `kill()` to 5 s. A
  hang kill clears the manifest gate (`record_hang`), so a PASS published
  just before the kill does not survive it. An extract hang is retried
  once, and only when its attempt log has `KILL_VERIFIED` and no
  `KILL_INCOMPLETE` (a survivor would overlap the new session).
  Solve is not. Campaign meshing writes `mesh_attempt<N>.log`. A hang is
  not a reason to `--resume`; after an extract hang `--resume` would only
  re-extract. A console queue job (`console: true`,
  `RO_DISCOVERY_CONSOLE=1`) keeps its handles: meshing is then not piped,
  `mesh_attempt<N>.log` holds only a header (and HANG lines), and progress
  is the growth of `mesh_log_<mesh_id>.txt` and its after-surface
  continuation.
- Non-finite values (C1-01). NaN/inf in a gate input (LMH or mass-balance
  relative error, final continuity; number or text) is a gate FAIL
  flagged `non_finite`, never UNKNOWN or PASS; non-finite or non-positive
  gate limits are refused. A NaN/inf anywhere in a QoI stop window makes
  it not evaluable (no stop), and monitor-change windows with one are
  blank.
- Fail closed. `unknown_early_stop` (iterate returned below the cap with
  no stop marker) and `iteration_unknown` write only `failed_attempt_*`
  and exit non-zero. The setup-expression check reads Fluent's own
  output, because none of the scheme check forms exists in Fluent 25.1
  (`get-invalid-inputs-formated`, `get-invalid-inputs`, `expr-check`,
  `validate-named-expr-def`, `validate-expr-report-def`: all `eval:
  unbound variable`). Fluent prints `Setup contains invalid expression`
  plus an Expression / Error / UsedIn table after any settings change
  while an expression is invalid, and nothing when all are valid. The
  template case prints such tables for `lmh` (`name 'rho_avg' is not
  defined`) after `replace_mesh`: the stale template `rho_avg` report is
  deleted and `lmh` is redefined with a constant density in the
  transport-report rebuild; later tables no longer list `lmh`. So the
  solver writes `RO_EXPRESSION_WINDOW_BEGIN token=<id>` through scheme
  right after that rebuild and `RO_EXPRESSION_WINDOW_END token=<id>` at
  the check (after rewriting the expression reports unchanged to force
  a fresh table), and reads only the transcript text between them (both
  in the same `fluent-*.trn` or `solver_log_*.txt`, polled up to 60 s).
  A table in that window, or a named expression listing `Valid : No`,
  refuses (`Refusing to iterate`), also under `RO_EXPRESSION_CHECK=warn`.
  No END sentinel within 60 s is `unverified` and refuses; only that may
  be passed with `RO_EXPRESSION_CHECK=warn` (host diagnosis, never a
  queue). The window and verdict are appended to `solver_log_<case>.txt`
  (`EXPRESSION CHECK (raw output)`).
- Monitor-change columns. `monitor_change_last<N>_*` is the end-to-end
  relative change (phase-sensitive on an oscillating monitor),
  `monitor_trend_last<N>_*` the fitted slope over N iterations (the
  drift measure) and `monitor_amplitude_last<N>_*` the peak-to-peak
  residual about that line (the oscillation). The default window is
  N=500; extracts and solves write the N=100 set (kept) and the N=500
  set. A window is used only when it lies in the last attempt segment
  (strictly increasing iterations), all values are finite, it reaches
  back to L−N and holds ≥ max(3, ⌈0.8 N⌉) samples; otherwise the values
  are blank and `monitor_window_status_last<N>_*` says why. CP reads `cp_live` only, so `--no-cp-live` leaves (all
  of main3) have blank new CP columns. LMH/dP use the active-span
  monitors. The old maximum deviation is `*_legacy`. Recorded only; the
  2000-iteration cap and the gate are unchanged.
- Stop rule. campaign_v3 stops on residuals plus LMH and spacer dP over
  the post-ramp window (1e-4 over 100 samples), 2000-iteration cap. CP
  is not in the stop (`qoi_stop_include_cp=False`); `--cp-live` puts the
  live CP back in. main3/main4 leaves were solved with CP (`cp_window`)
  in the stop: a `--continue-iterations` or checkpoint `--resume` on an
  existing leaf (not the fresh fallback of a resume with no checkpoint)
  inherits the leaf's recorded `qoi_stop_include_cp` and
  prints `Stop rule inherited ...`, so one leaf never mixes rules; a leaf
  whose stop used `cp_live` refuses. Fresh solves use the new rule.
- Orphan cleanup. `FLUENT_LAUNCH` records `pid` (PyFluent's launcher
  handle, which on Windows can exit at once), `cortex_pid` and
  `fluent_host_pid`. After a failed attempt the parent stops the trees
  rooted at those pids, plus Fluent-image children of a recorded pid that
  already exited (Windows keeps the dead parent id) and a `fluent.exe`
  directly above cortex (a reused pid whose image is not Fluent is left
  alone and named), and logs `ORPHAN: ... KILL_VERIFIED` /
  `KILL_INCOMPLETE` from a process-table check. The solver and extract
  workers do the same after `exit()` (`FLUENT_EXIT`, 30 s grace first).
  At `3ba17ec` only the launcher pid was recorded and `fluent.exe` /
  `fl2510.exe` stayed alive. A session-crash retry is skipped when that
  cleanup is `KILL_INCOMPLETE`.
- Mesh spec on reuse. `--reuse-mesh` does not compare the whole-file
  `mesh_spec_sha256`: adding `geometries`, a velocity or a suffix rule to
  `configs/mesh_spec_v3.json` must not block every existing mesh. New
  mesh manifests record `mesh_spec_effective_sha256`, the fingerprint of
  the settings the spec resolves to for that geometry (family fields over
  defaults, plus its `membrane_face_size_mm`); reuse requires that to
  match. A manifest with only the whole-file hash (all 27 meshes from
  `7f4ad9b`) is reused when its recorded `max_size_mm`, `min_size_mm`,
  `cpg`, `peel`, `bulk_max_size_mm`, membrane y1 / offset method and
  `local_face_size` equal what the current spec resolves to; the driver
  prints `Mesh spec: accepted on effective parameters ...` and the solve
  records the mesh's whole-file hash. Any differing parameter refuses.
- Mesh id suffixes. `_fsNNN` is the membrane face size in millimetres
  (`0.025` → `_fs025`), inserted after `_peel`. Growth rate 1.2 is
  omitted; any other rate appends `gNNN` (`_fs020g115`). The campaign
  id with no face-size override is
  `max035_min006_cpg5_bl4_peel2_y1h020_bms034`. Adding `_fsNNN` is a
  new mesh leaf. `configs/mesh_spec_v3.json` `geometries` is `{}`
  until a host mesh test picks a size. A geometry entry
  `{"membrane_face_size_mm": ...}` becomes `local_face_size` on
  `wall_top_mem` and `wall_bottom_mem`.
- Hard global AR sensitivity. `--max-aspect-ratio 250` on either
  campaign driver appends `_ar250` after all sizing tokens:
  `max035_min006_cpg5_bl4_peel2_y1h020_bms034_ar250`. It cannot alias
  the standard mesh or an `_fsNNN` mesh. Combined finer-face / AR
  requests keep both tokens and are a fourth, separate mesh identity.
  This option replaces the prism-only override with the hard global
  check; it cannot combine with `--max-prism-aspect-ratio`. Quality
  parsing is required. Orthogonal quality, skewness, and skewed-face
  fraction keep their hard limits. The mesh manifest records
  `aspect_ratio_gate: "hard"`, `max_aspect_ratio_threshold: 250.0`,
  and measured `AR_max`. A missing, inconsistent, or exceeded ceiling
  refuses manifest acceptance or reuse. An AR above 250 still fails
  before the worker writes the final mesh.

## Current state (2026-11-22, every c_b definition stored; pulled at the ~11/29 pause)

Four c_b definitions are stored so the paper can choose (dossier §6.2
table). The benchmark column is unchanged (`cup_massavg`).
- `cup_net`: net-flux cup at the same boundary planes, salt Flow Rate
  over Mass Flow Rate. Optional reports: a failure blanks the `cup_net`
  columns with a reason and never aborts the extract.
- `midplane`.
- `inlet_c0`: the inlet-reference mean-first CP, live and all faces.

`--compare` writes `v*_cp_cup_net`, `v*_cp_inlet` (with statuses) and
`cp_*_definition` label columns. The seminar CSV writes
`cp_meanfirst_*_cupnet` and `cp_meanfirst_*_inlet`, plus labels. Old
leaves get `inlet_c0` from saved columns. `cup_net` stays blank until a
leaf is extracted with this code.

The report type strings `surface-flowrate` and `surface-massflowrate` are
not confirmed on the host. At the pause, run
`scripts/mfbo/diagnose_c_b_definitions.py --source <leaf>` on one leaf
first. It is copy-based, read-only, takes the host lock, and has no queue
option. It prints Fluent's allowed report types and adds a reduction
cross-check and mid-cell planes. Then run it on the other 3–4 leaves.

## Current state (2026-11-22, c_b = mixing cup, after `6bf273d`)

**Benchmark `c_b` is the window mixing cup (decided).** u0p05_p6M
P_p80_h15 solved (residual_converged at 301) but its extract aborted on
the mid-plane c_b guard: cells 7/8 mid-plane 598.163/598.407 vs x-normal
cup 601.537/602.203 mol/m3 (0.56 %/0.63 % > 0.5 %). The z-normal
mid-plane massavg is the centre-line value (close to inlet 597.8), not a
cup; at low velocity the concentrated near-membrane layers make the cup
higher. Now (`ro.bulk_cup`, dossier §6.2):
- `cp_meanfirst_live_window_avg` and `cp_meanfirst_window_avg` divide by
  `c_b_cup_window_mol_m3`. Per cell, it is the mean of the two boundary
  `..._massavg_mol_m3` cups. The window uses the mid-plane cell-area
  weighting. The live mask is `min(c_0, c_b_cup)`.
- The mid-plane value stays as a diagnostic. `c_b_window_mol_m3` keeps its
  name and definition (canon, cpc, q999, contour exports and the
  monitor check still use it), copied as `c_b_midplane_window_mol_m3`.
  The extract also writes `c_b_midplane_minus_cup_rel`,
  `c_b_midplane_cup_max_cell_abs_rel`, `c_b_cup_midplane_status`
  (`warn:` above 0.5 %), the `*_midplane` mean-first CPs,
  `cm_area_mean_window_live_meanfirst`,
  `cp_meanfirst_live_exclusion_threshold_mol_m3`, and per cell
  `pp_c_b_cup_cell_N_mol_m3` and `pp_midplane_area_cell_N_m2`.
- The guard no longer fails the extract. A missing boundary cup still
  does.
- `--compare` and `--seminar-csv` are cup-based for every leaf. An old
  leaf's cup CP is rebuilt from saved columns without Fluent:
  - v3 uses `cm_area_mean_window_live` and `cp_ref_area_live`.
  - v2 uses `cm_area_mean_window`, `cp_ref_area` and the boundary
    columns.
  - Cells come from the mesh manifest; v2 borrows v3's.
  - Cells are weighted equally, but only if that reproduces the saved
    `c_b_window_mol_m3` within 1e-6.
  - The saved CP must reproduce within 1e-6, and `min(c_0, c_b)` must be
    unchanged.
  - Otherwise the value is blank and `cp_cup_status` /
    `v*_cp_cup_status` says why.
- The mid-plane values sit beside them: `v*_cp_midplane`,
  `cp_rel_change_midplane`, and `cp_meanfirst_*_midplane` in the seminar
  CSV. The summary line counts `v3_cup_cp_blank=`.
- `campaign_v3_reextract.validate_meanfirst_summary` checks a cup-based
  extract against the cup.

Smoke for this change, which is also the real result: re-extract the
P_p80_h15 `u0p05_p6M` final with its main-queue argv plus `--resume`.
`mesh_study_case --resume` with a hash-matching final pair runs the
extract only.

**D1225_a30 `_ar250` `u0p2_p6M` diverged** (continuity 0.308,
lmh_rel_diff 0.868, mass balance 6.58). It is the second job of the
follow-up queue: `init-D1225_a30-u0p2`, `--init-from` its `u0p1_p6M` on
the same `_ar250` mesh (main-queue step 5). The job refuses until that
source is PASS.

## Current state (2026-11-22, host results at `4e0dfc2`)

**`_ar250` exception (decided).** D1225_a30, S_a072_l1733, S_a144_l1733
and S_a193_l1733 use the `_ar250` mesh
(`max035_min006_cpg5_bl4_peel2_y1h020_bms034_ar250`, hard global AR
ceiling 250) for every velocity; the other 27 geometries use the
standard v3 mesh. Evidence: finer membrane faces do not fix the contact
meshes. S_a193_l1733 max AR is 228.5 at 0.035 mm, 205.9 at 0.025 mm
(`_fs025`) and 223.7 at 0.020 mm (`_fs020`), ortho min about 0.050 in
all three; the worst cells come from the closing filament-membrane
wedge, not the surface size. The `_ar250` meshes PASS: D1225_a30
3,727,299 cells, AR 212.0, ortho 0.106; S_a193_l1733 8,115,516 cells,
AR 228.5, ortho 0.050. S_a072_l1733 and S_a144_l1733 `_ar250` meshes are
step 1 of the main queue. Do not use the `_fs025` / `_fs020` meshes for
campaign solves.

**Steady-state-limited (classification).** D2450_a30 and P_p100_h00.
`locate_mass_imbalance` on D2450_a30: imbalance spread over the channel
(73 %), near membrane 12 %, near contact 9 %, buffer 6 %; the top 1 % of
cells hold 23 %; it grows downstream. A transient check comes later.
They stay in the queues; read their gate with this in mind. P_p100_h00 `u0p2_p6M` is
reported as `continuity_boundary` (below); D2450_a30 `u0p2_p6M` is
re-solved with `--init-from`.

**Main queue.** `scripts/campaign_v3_main_queue.py` emits ONE queue
(52 jobs) in this order: (1) mesh-only `_ar250` for S_a072_l1733 and
S_a144_l1733; (2) `u0p05_p6M` P_p80_h15 (low-velocity convergence
check); (3) `u0p2_p6M` of the four `_ar250` geometries; (4) `u0p05`,
`u0p15`, `u0p25` of REF_empty, D2450_a45, M_c267, P_p80_h15 (its u0p05
is step 2), S_a144_l3465, velocity by velocity; (5) `u0p1_p6M` of all 31
(`_ar250` for the four). Solves: cap 2000 for every family, live CP off,
`--require-mesh` (new `mesh_study_case` flag: implies `--reuse-mesh`,
fails before any Fluent launch when the mesh leaf is missing, never
meshes). Every job has `timeout_s`: mesh-only 13 h (mesh wall cap + 1);
a solve `ceil(2 × estimate + 6 h extract cap + 1)`, clamped to 12–55 h,
55 h when the cell count is unknown. Estimates are linear in cells from
the D2450_a45 calibration (4.34 M cells, 6.5 h) plus 1.5 h extract; a
mesh-only job is 1.5 h; an `_ar250` mesh not made yet is estimated from
the standard mesh. These are planning numbers. `--dry-run` prints id,
geometry, run id, mesh id, cells, estimate, timeout and state (`mesh
ok`, `mesh from step 1`, `MESH MISSING`, `RUN LEAF EXISTS`) and writes
nothing; `--emit-queue PATH` refuses an existing path. A refused or
failed job does not stop `job_queue run`; check the dry-run warnings
first.

**P_p100_h00 `u0p2_p6M`: `continuity_boundary` (decided, not continued).**
FAIL only on continuity_final (1.2754e-4 > 1e-4); lmh_relative_difference
−2.7e-4 and mass balance −3.9e-4 pass; LMH/dP/cp_window flat over the
last 1000 iterations; continuity plateaued at 1.25–2.7e-4 over the last
200, so more iterations are not expected to cross 1e-4 (a continue would
also stop early on the flat QoI stop). It is reported, not re-solved:
`ro.convergence_quality.convergence_class` labels a FAIL
`continuity_boundary` when continuity_final is the only failure, flux
consistency and mass balance pass, 1e-4 ≤ continuity_final < 3e-4
(`CONTINUITY_BOUNDARY_MAX`) and |`monitor_trend_last500_lmh`|,
|`monitor_trend_last500_dp`| ≤ 1e-4 (both recorded). Classes: `pass`,
`continuity_boundary`, `fail`, `unknown`. The gate itself is unchanged.
`campaign_v3.py --compare` writes `v2_convergence_class` /
`v3_convergence_class` and counts `continuity_boundary=` in its summary
line; `--seminar-csv` writes `convergence_class`. A `continuity_boundary`
row keeps its gate, class and binding but its values are blank unless
`--include-continuity-boundary`. Other FAIL rows are unchanged.

**D2450_a30 follow-up (queue `campaign_v3_followup_queue.py`; now 2 jobs, with D1225_a30 above).**
`init-D2450_a30-u0p2`: D2450_a30 `u0p2_p6M` fails all three gates with
flat monitors and imbalance spread over the channel. It is re-solved
with `mesh_study_case --init-from <u0p1_p6M leaf>`: the source must be
on the same data root, geometry and mesh id, PASS, finished, with final
hashes equal to its manifest (`ro.init_from`); the existing leaf is moved
aside (`u0p2_p6M.prev_<UTC>`) only after that check. The worker sets the
run up exactly like a fresh solve (template, mesh, this run's velocity
and UDF), stages a hash-verified copy of the source data in the leaf
(`<geo>_<run>_init_from.dat.h5`, deleted after the final write), reads it
instead of hybrid init + species patch, then calls
`solution.monitor.residual.reset()` (Fluent 25.1: "delete the residual
history and reset iteration counter to unity") so `N_ITER` and the UDF
ramp restart. Fail-closed: the first checkpoint refuses if the counter
is not at the planned iteration, and the final is refused unless the
first residual row is iteration 1. The manifest records `init_from`
(leaf, run id, mesh id, final hashes, iterations, gate). The reset and
the read-data-onto-a-fresh-setup path have not run on the host yet: run
the 20-iteration smoke below first.

## Current state (2026-11-20, re-extract queue at `ae887ed`)

11/24 finals re-extracted PASS and bound. Fixed after it: short job ids
(the S_a072_l3465 snapshot ids were over 80 chars and refused),
`record_hang` against the leaf's own root (it failed with `Stale run
manifest path` on D0817_a30), extract cap 6 h with a per-job override
and per-phase timing, `repair_final_from_iter.py` for D2450_a60 (final ==
`*_iter_002500` by size and time; to be proven by hash), staging dirs
ignored. D0817_a30 has two `reports.tmp_*` dirs from the wall-cap kills.

## Current state (2026-11-19, after the `3ba17ec` host smoke)

The fresh REF_empty smoke at `3ba17ec` (warn mode) reused the mesh on
effective parameters, then refused before `iterate`: Fluent itself
listed `cp_live_mean` `Valid : No` (named expressions cannot read UDM
fields), and none of the scheme check forms exists. Fixed after it:
live CP off and the v3 stop on residuals + LMH + dP (`430bf9b`), the
transcript-window expression check (`c0a4080`), Fluent-pid tree cleanup
(`8aa63f4`), and smoke restore only after a successful archive
(`2997b41`). Host list for this revision: Windows pytest; the fresh
smoke in "Smoke first" (live CP off) must pass end to end; the same
smoke with `--cp-live` must refuse and leave no Fluent; the D2450_a45
continue smoke (inherits CP in its stop). The older lists below predate
this and mention the removed check forms.

## Current state (2026-11-18)

**Audit fixes pushed after `8ca0706` (not on the host until main4
exits and the operator pulls).** Atomic extract and report/final
binding, stale-aware re-extract emitter with `--snapshot`, move-aside
resume fallback and BROKEN marker on a failed smoke restore, canonical
production guard, host-wide Fluent lock with orphan check, fail-closed
`unknown_early_stop` and expression check, job-state gate and
extract-only `--resume`, watchdog wall caps / pipe handling / queue
timeouts / meshing guard, end-to-end monitor change, window dP/L
columns. These change solve, extract, meshing and queue code. Before any
long queue, on the host:

1. Windows pytest.
2. Superseded by the 2026-11-19 list above (fresh smoke with live CP
   off; `--cp-live` as a deliberate refusal).
3. One mesh-only smoke on a `.pmdb` geometry into a fresh study leaf
   (e.g. under `C:/ro_data_mfbo/meshstudy`) before the pending mesh-only
   steps: campaign meshing now runs with a piped stdout under the
   watchdog (`mesh_attempt1.log`), which no smoke with `--reuse-mesh`
   exercises.
4. The v2 binding check: count `campaign_reextract_v2` `u0p2_p6M`
   manifests with `final_data_sha256` and sidecars that match it. v2
   rows with no hash evidence are reported as `unverified` (the
   `--compare` summary line counts them) and left out of
   `cp_rel_change`; quote the count with any v2 comparison. Also count
   rows whose `v2_cp_status` does not start with `ok` (saturated faces
   or a recorded dead zone). Host
evidence behind them (operator-reported): every continued leaf's
`post/reports` is from iteration 2000 while the final is 2500/4020;
D2450_a60 has no gate (main3 stopped mid-continue); `.out` files are
clean but oscillate; `c_b` sits 0.01–0.2 % below the x-normal cups;
Pillar/ML/Empty have no dead zone; v2 is not re-extracted and compares
via `cpc_window_avg_area`. Expect the re-extract emitter to list the
continued leaves as `STALE`. Run the S_a072 snapshot jobs to measure the
mean-first change over 2000→2500.

**Codex-review fixes (2026-11-19, pushed after `593c553`; not on the
host).** Extract transaction and generation-bound gate, strict v2
binding with dead-zone evidence, snapshot-over-final refusal and pair
copies, fail-closed expression check, console meshing without a pipe,
bounded watchdog with verified kills, snapshot isolation, clear
process-scan errors, validated N=500 monitor windows, non-finite guard,
docs. Additional host checks before any long queue:

- (Done at `3ba17ec`; the scheme-form check is replaced by the
  transcript window, see "Fail closed".)
- Watch the attempt logs of any hang/timeout for `KILL_VERIFIED` /
  `KILL_INCOMPLETE`; the Windows path (CIM `ParentProcessId`, taskkill)
  is untested here.
- The S_a072 snapshot jobs now write a snapshot sidecar and report
  quality `UNAVAILABLE`; the run manifest must be byte-identical before
  and after them.
- `--compare` prints `v2_cp_not_ok=<n>`; the 1e-4 v2 dead-zone tolerance
  is not measured on v2.
- Console meshing (no pipe) only applies to `console: true` queue jobs,
  which `campaign_v3` does not emit; in that mode `FLUENT_LAUNCH` PIDs
  reach the HANG kill only if the meshing transcript prints them.

**Benchmark CP decision (approved 2026-11-18).** Use
`cp_meanfirst_live_window_avg` for campaign reporting, v3 comparisons,
and CP excess. Area-average cm and local cp over the same live
evaluation-window membrane faces, then divide once:
`(<cm>_live - <cp>_live) / (c_b_window - <cp>_live)`, where
`cp_f = B*cm_f/(Jw_f+B)` and live means `cp_f < min(c0, c_b_window)`.
Keep the existing `c_b_window_mol_m3` aggregation. Save `cp_ref_area_live`,
the live area and mask metadata. `cp_meanfirst_window_avg` includes all
window membrane faces and equals `cpc_window_avg_area`. Preserve every
existing CP definition/column; do not overwrite old per-face live canon.
The MFBO adapter and solver stop rule stay unchanged. Old summaries
without the new benchmark column remain blank in v3 comparisons.

Operator-reported evidence on S_a072_l3465, iterations 2000 -> 2500:
per-face live canon -1.37%, `cm_area_mean_window_live` -0.035%, LMH
+0.044%, dP 0.000%. This is supplied evidence, not a host measurement
made by WSL. See `docs/PAPER_METHODS_DOSSIER.md` for the full decision.

**main4 is running from `C:/pyfluent`**, as reported by the operator.
Its starting revision, flags, jobs, and results were not supplied.
Push these additions to GitHub only. The operator will pull on the
host after main4 exits. Do not modify the host checkout,
change a running queue, or overlap Fluent sessions.

The previous main3 handoff below is historical evidence, not a claim
about main4 or proof that its pending host checks have passed.

WSL validation for these additions: `scripts/run_full_pytest.sh`,
2364 passed, 1 skipped, 4 existing curvature warnings (2440 after the
audit fixes below). The host launcher's
read-only plan and Bash syntax were checked in WSL. Earlier CLI-only
checks emitted 93 new-velocity jobs and 2 AR-sensitivity jobs under `/tmp`;
those WSL queues are validation artifacts, not host queues. No Windows,
Fluent, or Task Scheduler success is claimed before the host runs them.

**Pending, after main4 exits and the operator pulls:**

Run `bash scripts/host/pending_checks.sh` from the prepared host checkout,
or launch `C:\pyfluent\scripts\host\pending_checks.cmd` as the interactive
Task Scheduler action (`schtasks /Create ... /IT`; start an already
configured task with `schtasks /Run /TN <task-name>`). The wrapper uses
`%ProgramFiles%\Git\bin\bash.exe`; override `GIT_BASH_EXE` if installed
elsewhere. Preview without launching Fluent:
`python scripts/host/pending_checks.py --plan`.

The launcher runs these checks in order, rechecking live Windows
processes and queue locks before each one:

- Fresh REF_empty `u0p2_p6M` smoke (live CP off): exactly residual
  iterations 1–20, nonempty checkpoint pairs 10/20 and positive window
  LMH. It requires a finished original beyond
  20 iterations, renames it to `.prev_<UTC>` before launch, keeps
  checkpoints, preserves the smoke as `.smoke.prev_<UTC>`, and restores
  the original in `finally` only after the smoke leaf was archived (a
  failed archive leaves the original at `.prev_<UTC>`, writes BROKEN
  markers and fails the step). A failed initial rename aborts the smoke
  before Fluent. A recovery JSON records both paths. After a forced
  process/machine termination, inspect that journal before another run.
- S_a193_l1733 mesh-only at 0.025 and 0.020 mm membrane face size,
  then D1225_a30 and S_a193_l1733 mesh-only with the hard global
  ceiling 250. Mesh leaves must be absent; existing leaves are refused
  and preserved. Each summary reports cells, max AR, minimum ortho and
  gate, including parsed mesh-log metrics on a gate failure. A finer
  candidate is offered only when its mesh passes and global AR <=150.
- D2450_a30 mass-imbalance locate on a fresh copy under
  `C:/ro_data_mfbo/mass_imbalance/pending_<UTC>`; prints cell/region bins.
- Timed full re-extract of the finished PASS P_p80_h15 `u0p2_p6M`
  final. Requires the new mean-first columns and mask, and records
  `extract_wall_time_s` from the fresh timing JSON plus elapsed time.
  Existing `post/reports` is archived; iteration reports are untouched.

Every step appends one PASS/FAIL line to
`C:/ro_data_mfbo/campaign_v3/queues/logs/pending_checks_summary.txt`.
Failures do not prevent later checks; an active queue/session prevents
any new Fluent launch. Per-step logs, recovery journal, and printed
follow-ups are under `queues/logs/pending_checks_<UTC>/`. Exit 0 means
all checks passed, 2 means an individual check failed, 1 is startup
refusal. A crash can require manual restoration from the recovery journal;
the script never deletes a leaf or kills unrelated sessions.

At the end it prints commands only. Choose one passing finer candidate
for the four failed geometries, then use its `CHOSEN_FACE_SIZE` for
the 0.10 m/s x31 queue. The helper adds explicit face-size overrides
without changing the canonical mesh spec/hash, so the test mesh can
be reused. AR250 solves remain standard sizing. Velocity follow-ups
are: bounded REF_empty 0.05 m/s smoke first (require PASS), 0.10 m/s
x31, then 0.05/0.15/0.25 m/s x five representatives: REF_empty,
D2450_a45, M_c267, P_p80_h15, S_a144_l3465. P_p100_h00 and M_c160 are
not the representatives. Printed solves carry no CP flag (live CP is
off by default). No long solve or queue is started.

Re-extract queue emission after the checks (final reports only):

```text
python scripts/campaign_v3_reextract.py --emit-queue C:/ro_data_mfbo/campaign_v3/queues/reextract_pass_finals.json
python scripts/mfbo/job_queue.py run C:/ro_data_mfbo/campaign_v3/queues/reextract_pass_finals.json
```

The observed count is printed; do not hardcode 25 or invent missing
leaves. This uses the full extract. A targeted partial-extract path
is deferred until its bulk validation/report merge is validated.
Use the timed P_p80_h15 result for scheduling, not an invented runtime.

1. Run the full Windows pytest suite separately. WSL/Actions results
   do not establish a Windows baseline. The solve-template and mesh
   gate additions need host validation; retain the 20-iteration smoke
   requirement above before any long solve queue. No host smoke was
   run from WSL. Reconcile the older pending checks below with main4's
   actual logs before rerunning any work.
2. New velocities. These commands only emit JSON and never launch
   Fluent. Run them from the prepared host shell above so queue `cwd`
   points at `C:/pyfluent`. All 31 geometries at the three new speeds
   (93 jobs; every family defaults to 2000):

```text
python scripts/campaign_v3.py --emit-queue C:/ro_data_mfbo/campaign_v3/queues/velocities_extra.json --run-id u0p05_p6M --run-id u0p15_p6M --run-id u0p25_p6M --no-cp-live
```

   A filtered example (6 jobs), with explicit per-family overrides:

```text
python scripts/campaign_v3.py --emit-queue C:/ro_data_mfbo/campaign_v3/queues/velocities_extra_filtered.json --run-id u0p05_p6M --run-id u0p15_p6M --run-id u0p25_p6M --geo-id REF_empty --geo-id P_p80_h15 --max-iterations empty=2000 --max-iterations pillar=2000 --no-cp-live
```

   Repeat `--max-iterations FAMILY=N` for measured family-specific
   caps; omitted families remain at 2000. These defaults are caps,
   not evidence of convergence at a new velocity. `--no-cp-live` is now
   a no-op (live CP is off by default); `--cp-live` would select live
   CP, which Fluent 25.1 cannot evaluate.
3. AR sensitivity: D1225_a30 and S_a193_l1733 at the standard v3
   sizing and `u0p2_p6M`. The operator reported AR about 212 and 228;
   the new manifest must record what the new mesh actually measures.
   Leave `configs/mesh_spec_v3.json` `geometries` as `{}` for this
   standard-sizing comparison. Do not substitute finer-face entries
   into this queue. Emit the two mesh-and-solve jobs:

```text
python scripts/campaign_v3.py --emit-queue C:/ro_data_mfbo/campaign_v3/queues/ar250_u0p2.json --run-id u0p2_p6M --geo-id D1225_a30 --geo-id S_a193_l1733 --max-aspect-ratio 250 --no-cp-live
```

   These jobs mesh if the `_ar250` leaf is absent, otherwise reuse
   only a matching successful mesh. They then solve/extract under
   `runs/<family>/<geo_id>/max035_min006_cpg5_bl4_peel2_y1h020_bms034_ar250/u0p2_p6M/`.
   Existing run leaves are still refused. For mesh inspection before
   solving, emit a separate two-job mesh-only queue:

```text
python scripts/campaign_v3.py --emit-queue C:/ro_data_mfbo/campaign_v3/queues/ar250_meshes.json --mesh-only --geo-id D1225_a30 --geo-id S_a193_l1733 --max-aspect-ratio 250
python scripts/campaign_v3.py --mesh-table --max-aspect-ratio 250
```

   The table is read after those mesh jobs have finished. Success
   requires a written mesh, manifest gate `hard`, recorded ceiling
   250, measured `AR_max <= 250`, and orthogonal quality at least
   0.05. Compare the same geometries' extracted QoIs at `u0p2_p6M`
   with their separately identified finer-membrane meshes. Do not
   claim an AR sensitivity result until both solves/extracts exist.

Queue execution remains one job at a time, only after host validation
and main4 exits: `python scripts/mfbo/job_queue.py run <queue.json>`.
Do not add `--resume` or `--retry-failed`. Emit only the desired queue;
the examples above are alternatives, not instructions to enqueue every
example together.

## Previous handoff (2026-11-16; historical)

At that handoff, origin `main` was `65d6dcd`. The host queue was started from `ae98e7c`
and must keep running that tree.

**main3 was running**, with `--no-cp-live`, one Fluent at a time:

- Fresh `u0p2_p6M` solves: `empty/REF_empty`, `pillar/P_p100_h00`.
  Their earlier finals were the initialized field (no residual lines,
  `stop_reason` `iteration_unknown`, Jw = 0). The leaves were moved
  aside before this start.
- Thirteen continues, `--continue-iterations 2000 --continue-every 500`,
  same mesh id: `D0817_a30`, `D0817_a45`, `D0817_a60`, `D1225_a45`,
  `D1225_a60`, `D2450_a45`, `D2450_a60`, `M_c160`, `S_a072_l3465`,
  `S_a144_l3465`, `S_a144_l6930`, `S_a193_l3465`, `S_a193_l6930`.
  Families `diamond`, `ml`, `sin`. Pillars other than the `P_p100_h00`
  re-solve were already steady at 2000 and are not in this continue.

The 24 campaign PASS leaves that finished before `fafd064` are real
solves. Do not re-solve them because of the expression bug.

`294496e` braces the UDM fields, installs `cp_live_mean`, and refuses
to iterate when Fluent reports an invalid expression. It also drops
the `number_of_iterations` assignment. `65d6dcd` adds the per-geometry
face size and reads a mass-imbalance copy with
`RO_DATA_ROOT` set to `C:/ro_data_mfbo/mass_imbalance`. Neither commit
is in the running host tree. Pull them only after main3 exits.

**Previously pending after main3 (current completion is unverified):**

1. `cp_live` smoke. The `--no-cp-live` fresh smoke (REF_empty, 20/20)
   and the continue smoke (D2450_a45, iterations 2001–2020) already
   passed on `ae98e7c`. Still required: the fresh command in
   “Smoke first” with `cp_live` left on, after moving the finished
   `u0p2_p6M` leaf aside and putting it back afterwards. If Fluent
   rejects the expression, the solve stops before `iterate` and the
   table is in the transcript. Do not queue a `cp_live` solve on that
   result.
2. Plan B meshes. Four meshes report prism `status: no-prism` (one
   poly zone, class bulk), so the 250 prism ceiling never applies and
   they fail the bulk aspect-ratio limit of 150: `D1225_a30` (AR in
   185–228), `S_a072_l1733`, `S_a144_l1733`, `S_a193_l1733` (worst, AR
   228). Mesh-only the worst geometry at membrane face size 0.025 mm
   and 0.020 mm. Global `m_max` stays 0.035. Cell count, AR, and ortho
   are in the mesh log and manifest. Solve-time estimate is
   `cell_count / 4.34e6 * 6.5` hours. The operator picks the size that
   brings AR under 150. Until then, `geometries` in the spec stays
   `{}`. Then put that entry on all four geo ids.

```text
python scripts/mfbo/mesh_study_case.py --data-root C:/ro_data_mfbo/campaign_v3 --geo-id S_a193_l1733 --case u0p2_p6M --m-max 0.035 --m-min 0.006 --m-cpg 5 --bl-layers 4 --membrane-bl-y1-um 2 --bulk-max-size 0.034 --peel-layers 2 --max-prism-aspect-ratio 250 --geometry-suffix .pmdb --geometry-root C:/ro_data_mfbo/geometries_pmdb --mesh-spec configs/mesh_spec_v3.json --local-face-size "{\"labels\":[\"wall_top_mem\",\"wall_bottom_mem\"],\"size_mm\":0.025,\"growth_rate\":1.2}" --mesh-only
```

   Repeat with `"size_mm":0.020`. Mesh ids:
   `max035_min006_cpg5_bl4_peel2_fs025_y1h020_bms034` and
   `..._fs020_y1h020_bms034`.

3. D2450_a30 locate. The v3 leaf failed mass balance (continuity about
   1.3e-2, LMH and dP monitors flat) while the production mesh passed.
   The stale-path refusal is fixed in `65d6dcd` and has not been
   re-run on the host. This reads a copy. It does not write the
   campaign tree.

```text
python scripts/mfbo/locate_mass_imbalance.py --source C:/ro_data_mfbo/campaign_v3/runs/diamond/D2450_a30/max035_min006_cpg5_bl4_peel2_y1h020_bms034/u0p2_p6M --data-root C:/ro_data_mfbo/mass_imbalance
```

4. v3 at 0.1 and 0.3 m/s, with a per-family `max_iterations`. Wait for
   the thirteen continue extracts. Pillars stay at 2000 for both
   speeds. Diamond, sinusoidal, and `M_c160` wait until a continue
   snapshot shows LMH, spacer pressure drop, and live CP each changing
   by less than 1e-4 over 100 iterations. If a cap has to be chosen
   before that trajectory exists: `M_c160` was only 1.6e-4 at 2000, so
   3000 is enough to see the crossing; diamond and sinusoidal use 4000
   at 0.1 m/s and 3000 at 0.3 m/s. Replace those numbers with the
   iteration the continue extracts actually settle. 0.1 m/s is the
   slower feed, so the same drift takes more iterations. Do not invent
   a linear scale from 0.2 m/s. Do not emit that queue until the
   operator asks.
