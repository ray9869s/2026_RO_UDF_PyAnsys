# campaign_v3 benchmark expansion (`bx1`)

The benchmark grid is 31 geometries x 5 target velocities (0.05, 0.10, 0.15,
0.20, 0.25 m/s) at 6 MPa: 155 keys. `campaign_v3` solved 95 of them. The 60
missing keys are the candidate table in `src/ro/benchmark_expansion.py`
(server audit of 2026-12-31). The default plan is the 36 non-sinusoidal keys
(pillar 16, ML 4, diamond 16). The 24 sinusoidal keys are planned only with
`--include-sin`. Retrying earlier FAIL/continuity-boundary leaves is a separate
plan and is not part of this queue.

The 95 benchmark results and the 87 post-defence validation results are not
touched. `bx1` writes only under `C:/ro_data_mfbo/bx1` (a direct child of the
source root). `campaign_v3`, `geometries_pmdb(_parity)` and every validation
root are read-only inputs.

## What a job runs

Each job is the original campaign_v3 solve command of its key
(`campaign_v3.solve_jobs`: `mesh_study_case.py`, `--convergence-profile
campaign_v3`, `--checkpoint-every 200`, `--max-iterations 2000`, the mesh
spec, the PMDB geometry root), with two changes only:

- `--require-mesh` instead of `--reuse-mesh`: the job never meshes and never
  makes CAD. The existing mesh is copied once into `bx1/models/meshes`
  (SHA-256 checked against the sealed hash) and hard-linked into the attempt.
- `--data-root bx1/jobs/<id>/aNN/d`, and `RO_VALIDATION_MEMBRANE=1` for the
  child: the one extraction also writes `validation_membrane.npz/.json`
  (face coordinates, area, concentration, flux, wall shear, live/dead/zero-cm
  masks, window cells), guarded by `membrane_leaf()` (bx1 is an approved
  membrane campaign with the same sealed-queue/running-attempt rules).

The 0.05/0.15/0.25 m/s solver settings inherit every value of `u0p2_p6M`
except velocity, run id and case name (`ADDITIONAL_P6M_VELOCITIES`), as for
the existing runs. D1225_a30 and the three `l1733` sinusoids use the `_ar250`
mesh (`--max-aspect-ratio 250`); all others the standard
`max035_min006_cpg5_bl4_peel2_y1h020_bms034`. `bms020`, `.prev`,
`.incomplete`, checkpoint and optimisation meshes are never used.

## Preflight (read-only) blocks on

- inventory: not exactly 95 existing keys over 31 geometries; a candidate with
  any leaf or a moved-aside leaf; a missing key outside the candidate table;
  a manifest whose identity, `u_target_ms` (run id) or 6 MPa differ.
  Complete, partial (final without bound reports, or `RUNNING`) and failed
  leaves are counted separately; `max_iter_reached` is a stop reason, not a
  quality class;
- validation roots: a validation solve (not a historical extract) at the same
  geometry, velocity, pressure, mesh and fresh initialisation (its receipt is
  verified when it has one);
- mesh: missing, linked, wrong identity, file SHA-256 not the manifest's, run
  record not SUCCESS, existing runs on another mesh hash; the PMDB and its
  parity record; `require_reusable_mesh` with the effective mesh spec;
- settings: the planned solve against every existing complete leaf of the same
  geometry and mesh (6 MPa, parabolic inlet, UDF name, analytic C_wall,
  checkpoint interval, mesh and spec hashes, Intel MPI, 50 processors, the
  campaign_v3 QoI stop, solver max iterations / residual / operating pressure
  / viscous model); the solver template may differ only in velocity and
  identity; two documented differences of 0.20 m/s leaves are accepted and
  recorded (see "Stage 1 findings");
- UDF: `udfs/260822_RO_UDF.c` must be `a744d829...dffe`; at every original
  `git_head` the UDF must be byte-identical, the critical literals of
  `run_config.py` / `batch_config.py` and the evaluation-window rows of the
  candidate geometries unchanged (other literal changes and changed solver /
  post-processing files are listed). Every reference leaf's case-local UDF
  must equal the solver's patch of the master (`patch_case_udf`, independent
  reproduction, not a hash of the master);
- paths: the longest predicted path (new leaf + every relative path of the
  existing leaves, a report staging directory, the export) above 259;
- disk: free space below the preferred 100 GiB, or below 80 GiB reserve +
  staged meshes + retained finals and reports + the largest transient solve
  (two pairs + 2 GiB) + one failed retry.

The template case (`templates/template_RO_setup.cas.h5`) is not in git and
no original run recorded its hash: it is recorded and verified on the trial
through Fluent's material readbacks, the recorded viscous state and
discretisation schemes, and the initialisation lines of the solver log.

## Run, trial, review

`run` re-inspects the evidence and refuses any change since `prepare`. Before
the trial is approved only `run --only b01` (P_p80_h00, 0.05 m/s) is
accepted, and the runner stops after it. `review-trial` re-hashes the
receipt and prints the checks, metrics, measured ΔP/L and the 25 kPa/m
bracket of that geometry; `review-trial --approve` refuses unless every
check passed and the gate is PASS. The trial's receipt is reused by the
main run (never solved again).

Every finished key is verified and the receipt records each check:
identity, velocity, pressure, mesh SHA-256, a fresh solve (no `init_from`),
the solve's git head, the case-local UDF bytes, the run manifest against the
plan and against every existing leaf of the geometry (window fields, stop
reports, ramp, viscous state, discretisation), material readbacks,
initialisation, the window layout (evaluation cells from the recorded spacer
cells and lead exclusion, never a one-cell inlet buffer; crop limits; the
boundaries against the existing leaves), and inlet mass flow scaling with
velocity (2 %). A failed check stops the queue. A completed solve below the
gate is `quality_hold`: kept apart in the summary, not retried.

## Failures and resume

| Event | Result |
| --- | --- |
| explicit license failure, no new final | blocked `infrastructure`; queue stops; evidence in `infrastructure_failure.json`; nothing recorded |
| license failure next to a new final pair | blocked `infrastructure_ambiguous` |
| non-zero exit without Fluent output | blocked `infrastructure_ambiguous` |
| Fluent ran and failed | `failed` (`cfd_stage`); queue continues; `--resume --retry-job <id>` |
| unproven, surviving or unlisted Fluent/MPI process | blocked; nothing is killed by name |
| disk below reserve + stage need | blocked `disk` |
| receipt artifact changed | blocked `receipt` |
| `STOP` file | stops before the next job |

`--resume` reuses an attempt only when it holds a receipt, a final pair (then
only the extraction runs, after the pair and its manifest are verified) or a
solver checkpoint of the same mesh and velocity; otherwise the key starts in
a new attempt and the old one stays as evidence.

## Stage 0 findings (2026-12-31) and how bx1 treats them

- **Case UDF per velocity.** The solver patches two macros of the master
  (`ro.udf_patch.patch_case_udf`): `SALT_YI_INDEX` (0, NaCl) and `U_TARGET`
  (`format(velocity, ".10g")`), writing LF line ends. The master already holds
  `U_TARGET 0.2`, so every 0.20 m/s case UDF is byte-identical to the master
  (`a744d829…`) and each other velocity has exactly one digest (0.05 `69668a50…`,
  0.10 `e140193e…`, 0.15 `4b8798b7…`, 0.25 `7e60347d…`). Preflight hashes the
  case UDF of every complete existing leaf, requires one digest per velocity
  equal to the independent patch, and seals the table; each new key's case UDF
  must equal both the independent patch and the existing digest at its velocity.
- **Initialisation.** A fresh solve prints `Hybrid initialization completed.`
  (solver_code_260616, since 2026-08-22); `init_from`, checkpoint resume and
  continue print their own lines instead. A continue restarts the attempt-log
  numbering, so the newest `*_solver_attempt1.log` of a continued leaf lacks
  the fresh line: a missing line on an existing leaf says nothing about how it
  started. Existing leaves (including the two `u0p2` leaves initialised from
  `u0p1`) are references for settings and layout and their initialisation is
  recorded as provenance only. The new solve must show the fresh line, no
  `init_from` (manifest or log), no continuation, and a checkpoint resume only
  when the runner started one. Nothing is ever copied in as an initial field.
- **Evaluation window.** The table rows were decided on the production meshes
  (`max085`, `max060` for D0817_a60). Off `C:/ro_data` the row is inherited by
  geometry (`window_source = geo_row_production_mesh`), so a table mesh id
  different from the run mesh is expected. Preflight compares every existing
  leaf's recorded window (lead cells, excluded and window lengths, table date
  and mesh, source) with the geometry's row; the new run is compared with the
  existing leaves field by field and its crop is rebuilt from the recorded
  spacer cells (never a one-cell inlet buffer).
- **Fields older revisions did not write.** A field missing on a leaf is
  listed, never filled with a current default. `mesh_spec_sha256` and
  `mesh_spec_effective_sha256` are reconstructed from the run's `mesh_sha256`
  (the sealed mesh; for the effective hash see "Stage 1 findings") and the
  reconstruction is recorded. Any other planned value must be recorded and equal on at least one
  existing leaf of the geometry; otherwise preflight blocks with that reason.
- **Acceptance.** The raw manifest gate and today's reconstruction
  (`convergence_class`) are reported side by side and never overwrite each
  other; `max_iter_reached` is a stop reason. New keys use the gate their own
  extraction writes.
- **Consecutive failures.** Three consecutive execution failures (same or
  different causes, compared by a signature without geometry, run, time, PID,
  hex or paths) block the queue; the streak is kept in the state file across
  restarts and `--resume`, and only a finished, verified solve (pass or
  quality hold) resets it. License failures and processes of unproven
  ownership still block at the first occurrence.
- **Template and meshes.** The template case (`0800c697…`, not in git) is
  copied into the new checkout from `C:/PyFluent/templates` by Stage 1 after a
  SHA-256 check, sealed by `prepare` and checked again before every launch.
  The staged mesh in `bx1/models` is a copy of the campaign_v3 file (never a
  link), made read-only, and hard-linked into each attempt; the hash and the
  read-only state are verified after every key.

## Stage 1 findings (2026-12-31, revision `cafe2bb`) and how bx1 treats them

The first server preflight reported 106 mismatches in three groups. None is a
difference in geometry, mesh, UDF, physics or discretisation.

- **Effective mesh-spec hash (70).** Three hashes are kept apart:
  `mesh_sha256` is the mesh file, `mesh_spec_sha256` the bytes of the whole
  spec file, `mesh_spec_effective_sha256` the settings that file resolves to
  for one geometry. The solver records the mesh manifest's effective hash,
  else the requested one; the plan took the mesh manifest's only, which is
  absent on meshes older than `3c7cf47`. The planned value is now computed
  from the resolved settings (`effective_spec_evidence`), must equal the mesh
  manifest's hash when there is one, and otherwise needs every recorded mesh
  parameter to equal those settings. No run manifest supplies it. The hash is
  the same for the standard and `_ar250` meshes (the aspect ceiling is not a
  spec field); mesh id, threshold and file hash tell those apart.
- **CP in the stop (30).** The campaign_v3 stop at `7f4ad9b`..`ae98e7c` always
  held the CP monitor next to LMH and spacer dP. `430bf9b` (2026-11-19) took
  it out; the leaves at the other speeds come from later revisions.
- **Iteration cap 2500 (6).** D1225_a45, D1225_a60 and D2450_a60 at 0.20 m/s.
  The first continue code (`571b3c2`) wrote each chunk's target (2000 + 500)
  into `solver_settings.max_iterations`. `2728bc0` moved targets to the
  `continue` record but restores whatever cap it finds. The cap of the
  original solve stays on the first archived attempt
  (`solver_settings_attempts`). The cap is not `iterations_run`, and neither
  is the acceptance gate.

The history is read from git; that each leaf's manifest agrees with it is
checked on the server by preflight, which blocks when it does not.

| Class | Fields | Rule |
| --- | --- | --- |
| identical | pressure, inlet, UDF, analytic C_wall, mesh and spec hashes, residual target, operating pressure, viscous model and state, schemes, ramp, stop criterion and window, CP monitor and scope, evaluation window | any recorded difference blocks |
| execution policy | `qoi_stop_include_cp` with `qoi_stop_reports`; `max_iterations` | only the two rules below, only on `u0p2_p6M` |

- `cp_window_in_stop_before_430bf9b`: the leaf records CP in the stop, its
  reports are LMH, dP and `cp_window` (never `cp_live`), and the code at its
  `git_head` always put CP there, or the leaf was continued by code that
  inherits the recorded rule.
- `continue_target_recorded_as_cap_before_2728bc0`: the cap is a chunk target
  of the leaf's own `continue` record and its first archived attempt has the
  planned cap.

`compare_reference` is the only comparison with an existing leaf. Preflight,
prepare, the check before `run` and the check of a finished key all use it;
accepted variations are printed (`VARIATION`), sealed in the queue
(`historical_variations`), and each receipt must reproduce the sealed ones.
The variations never apply to the new run: `new_run_problems` requires its
own plan (CP out of the stop, cap 2000) on a finished key, before an
extraction-only recovery and before a checkpoint resume.

Preflight also covers what used to be checked only after a solve: the planned
policy must be the one every existing leaf at that velocity records (`POLICY`
lines list all 95 leaves by velocity), the stop reports and CP monitor are
compared, the existing leaves of a geometry must agree on viscous state,
schemes, window layout, material readbacks and inlet flow per velocity, and
the trial needs a leaf with material readbacks.

A checkpoint resume restarts the attempt-log numbering and overwrites the log
with the fresh-initialisation line. The attempt's own `stage_NN_fresh.log`
carries the same output and now counts as evidence.

**Comparability.** The stop rule decides when iterations end; the CP monitor
is a report definition, and reported CP is extracted from the final fields.
All stop conditions must hold together, so CP in the stop can only make a
solve run as long or longer. A leaf that ended at its cap was not ended by
either rule. For a new solve that ends before the cap, read its `cp_window`
history and the gate before comparing its CP with 0.20 m/s
(`monitor_trend_last*_cp` reads `cp_live` only and stays blank). A continued
leaf differs in convergence depth, not in the model; its `iterations_run` is on
the `VARIATION` line.
