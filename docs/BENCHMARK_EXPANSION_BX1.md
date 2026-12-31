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
  identity;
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
