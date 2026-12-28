# Post-thesis validation campaign

The validation root is `C:/ro_data_mfbo/validation_20261216`. The historical v3, meshstudy and optimization roots are inputs. Source copies are ordinary verified copies. Hard links are used only for immutable CAD and mesh artifacts already inside the validation root. The runner retains the existing host-wide Fluent lock in addition to its Windows file lease.

## Work order and output

| Group | Job IDs | Execution |
|---|---|---|
| Q1 | 1–8 | Exact parametric CAD, standard v3 mesh, eight fresh solves at 0.20 m/s |
| Q2 | 9–14 | Six fresh solves. Intended pressure is metadata. Achieved pressure and interpolation use `pressure_drop_spacer_per_m` |
| Q3 | 15–19, 17A, 17B | Four fresh hybrid solves, two verified starting fields, travel Job 17 extraction only |
| Q4 | 20–24 | Five fresh solves. Polyhedra maximum core length 0.020 mm |
| Q5 | 25C, 26C, 25, 26, 27, 25B, 26B, 27B | Four independently built A/B meshes and eight fresh native solves. C pairs have the same mesh SHA-256 |
| R | R01–R49 expected | Current inventory is resolved and deduplicated by actual case/data SHA-256. R4 three HF sources are included |
| Q6 | 28–31 | HF-only seed 2, MFBO seed 2, HF-only seed 3, MFBO seed 3 |

Source identity, original acceptance and diagnostic acceptance are separate. R2 includes the thesis label, current derived class and recomputed monitor evidence when available. The final gate remains independent of feasibility. A successful diagnostic extraction does not upgrade a source gate. The CP modulus comes from the report worker and the validation tables express CP excess as modulus minus one.

Q5 uses HF-like levels coded `-1` and LF-like levels coded `+1`. A includes the evaluation window. Native extraction and acceptance precede validation diagnostics. Each C pair charges the same measured CAD and mesh cost in its standardized standalone total. Driver elapsed time and diagnostic extraction are separate. Contrasts are descriptive for one unreplicated geometry. The comparison uses jointly feasible designs ranked by installed-area flux.

The fixed historical target is `24.3895015837008 LMH`. The BO baseline is `eb5e8cba5a0f47f786409362a26487692735a0a7`. The schema pins `0.54` acquisition cost ratio, `1723.0332789999884 s` reference HF time, the original expected-cost stopping policy and nominal 11 h budget. The four search directories keep separate histories and native evaluations. Reopening an already recorded evaluation in the same interrupted search uses its committed receipt. The native algorithm is unchanged. The validation journal and initialization reporting are additive.

| Path relative to validation root | Contents |
|---|---|
| `validation.queue.json` | Sealed plan, revision, benchmark inventory and resolved historical source hashes |
| `validation.state.json` | Status, attempt directory, reason and result receipt per job |
| `validation.lock`, `lock_owner.json`, `STOP` | OS lease, process and boot identity, optional operator stop marker |
| `models/v3`, `models/q5` | Isolated CAD, meshes and generation records |
| `jobs/<id>/aNN` | Phase history, attempt log, settings, artifacts, original source evidence, publication receipt |
| `jobs/<id>/aNN/d/runs/…/post/reports` | Worker reports, source and timing sidecars, validation membrane NPZ and JSON |
| `bo/<id>` | Resolved experiment, native optimizer history, atomic validation journal, incumbent history and individual fresh evaluation receipts |
| `validation_summary.csv`, `validation_comparisons.json` | Atomic consolidated results, rankings, interpolation discrepancies, matched HF/v3 comparisons and factorial contrasts |

The face NPZ stores the sampled evaluation-window clip in report order. Face IDs are local row indices and sides are assigned by centroid z. Optional salt flux and shear stay unavailable when Fluent cannot supply that scalar. The metadata stores source-scale bulk inputs, plane integrals, cell assignments and per-cell shear aggregates. Historical originals stay present when verified temporary R final pairs are dropped.

## Isolated Q5 recovery for 25 and 26B

Keep the original queue at `c89319f1f6d94b3338a2c3d4250ed98b050694bd` and all its artifacts untouched. Wait for the production runner to exit and confirm the host is idle. Use a separately approved full checkout of `fix/validation-q5-mesh-recovery` at the approved SHA with the original verified template, Windows dependencies, Intel MPI and import paths rooted at the recovery checkout. Check the interpreter and the origins of `ro`, `ro.q5_recovery`, `ro.q5_transcript` and the worker scripts before preflight. The mesh and attempt directories need a local filesystem supporting hard links. Keep a connected interactive Windows session during the first supervised mesh.

Run the following read-only checks in that checkout after deployment approval.

```bash
python -B scripts/mfbo/validation_20261216.py plan --q5-recovery --detailed
python -B scripts/mfbo/validation_20261216.py preflight --q5-recovery --detailed
```

Expect exactly 25 and 26B, group `A+1B-1`, active cells 2–3 of 3 in the reporting window, and identical mesh settings. Preflight reads the original queue and state, requires six completed Q5 receipts and failed or blocked records for the two requested jobs. It checks the exact three-cell CAD under `validation_20261216/models/q5/A+1B-1/geometries/pillar/MFP_d0750_h0056_f0400_n3`. Only PMDB, metadata and measured CAD timing are copied. Missing or changed evidence blocks staging. Preflight reports disk readiness separately. The initial threshold defaults to 250 GiB with a 30 GiB runtime reserve. Use the same approved disk overrides at each step if changed.

Use the following commands individually only after separate execution approval. The default recovery root is `C:/ro_data_mfbo/validation_20261216_q5_recovery`. Preparation requires an unused root. Keep any external console log outside this root until preparation succeeds.

```bash
python -B scripts/mfbo/validation_20261216.py prepare --q5-recovery --detailed
python -B scripts/mfbo/validation_20261216.py run --q5-recovery --confirm-production
python -B scripts/mfbo/validation_20261216.py status --q5-recovery
python -B scripts/mfbo/validation_20261216.py combine-q5 --q5-recovery
```

Job 25 creates a single new volume mesh under `m/meshes/pillar`. The recovery worker starts one explicit stream, emits unique Scheme markers for this geometry, mesh and session, and waits for bounded surface and volume output before stopping the stream. A native `fluent-*.trn` fallback must be new, timestamp-compatible and uniquely bound to the current markers. The surface gate requires a full skewness table. Review `mesh_run_record.json` fields `q5_transcript` and `workflow_states`, the raw transcripts and the exact quality input `q5_quality.txt`. Check Windows for any remaining workflow write errors. Short stems `s` and `v` limit the derived workflow paths. The canonical final name links only to the gated volume mesh. `m/shared_mesh.json` binds the file and evidence hashes for both independent solves.

If interrupted, check the host, locks and receipts before adding `--resume` to the same recovery run command. A valid native solve can resume at diagnostic extraction. An incomplete mesh or an unbound native solve requires review. Preserve the entire recovery root. A new attempt in that root cannot repair an incomplete shared model. Never point this runner at the original production root.

The two-job summary is separate from `q5_combined.json`. The latter verifies six original and two recovery receipts and the four paired mesh identities. Its rows retain native acceptance, the v3 diagnostic, and per-job source provenance. Primary cost is `mesh_solve_extract_s` including the same measured mesh cost for each C pair. Secondary `standardized_total_s` includes measured CAD generation. Staging, extra diagnostic extraction and observed worker wall times remain separate. Review transcript wait times within measured meshing cost. Each reported effect is the sum of signed responses divided by four, using the product of the coded factors for interactions. A, B and C denote domain configuration (including the window), membrane layer count and stopping policy. HF-like levels are −1. A response missing any of the eight valid native observations has no effects. This unreplicated study gives descriptive effects for this geometry only.

## Isolated 17A/17B recovery

Only after the original production queue has finished and the host is idle, use a separately approved recovery checkout. Leave the original checkout, blocked attempts, queue, state and receipts in place. Supply the existing Windows dependencies and a hash-verified copy of the original `templates/template_RO_setup.cas.h5` in the recovery checkout. Point `PYFLUENT_PROJECT_ROOT` and the import path at that checkout.

Use a full Git clone of `fix/validation-init-udf` and check out the approved commit by SHA. A ZIP archive or a depth-one checkout can lack the historical solver revision required by `version_evidence()`. If the separate recovery clone is shallow, run `git fetch --unshallow origin` there after deployment approval. Leave the production checkout untouched.

Before recovery preflight, set `APPROVED_RECOVERY_SHA` to the approved full commit ID. Run this read-only check from the root of the separate recovery checkout in Windows Git Bash. Stop on any failure. Both initialization sources record the same historical commit.

```bash
(
  set -euo pipefail
  source_sha=8cdc3b701beebe9bd5f0c2dccc72484987e643a9
  head_sha=$(git rev-parse --verify HEAD)
  test "$head_sha" = "${APPROVED_RECOVERY_SHA:?Set the approved recovery SHA first}"
  test "$(git rev-parse --is-shallow-repository)" = false
  git cat-file -e "$source_sha^{commit}"
  git --no-optional-locks diff --exit-code --name-only "$source_sha" -- \
    configs/run_config.py configs/batch_config.py src/ro/solver_common.py udfs/260822_RO_UDF.c
  printf 'RECOVERY_HISTORY_OK head=%s source=%s\n' "$head_sha" "$source_sha"
)
```

`--init-recovery` selects only 17A and 17B and defaults to `C:/ro_data_mfbo/validation_20261216_init_recovery`. The read-only preflight checks the original CAD parity, mesh SHA-256 and settings, source case/data binding, source velocity and UDF bytes, and source material logs. `prepare` seals the two verified source pair hashes into a separate queue. Inspect the free-space outcome before approving a launch.

```bash
python -B scripts/mfbo/validation_20261216.py plan --init-recovery --detailed
python -B scripts/mfbo/validation_20261216.py preflight --init-recovery --detailed
# After recovery execution is approved:
python -B scripts/mfbo/validation_20261216.py prepare --init-recovery --detailed
python -B scripts/mfbo/validation_20261216.py run --init-recovery --confirm-production
python -B scripts/mfbo/validation_20261216.py status --init-recovery
```

Both jobs start from the standard v3 mesh and the original 6 MPa setup. The solver builds the target case from the template, verifies the NaCl index and the patched 0.20 m/s UDF before compilation, and reads only staged source data at 0.15 or 0.25 m/s. The compiled velocity probe, inlet hook after data load and first residual row are checked before accepting the result. Each attempt records source, master and target UDF hashes in `initialization.json`. Review the material readback, inlet and iteration evidence, native gate, CP-A/B/C, and face exports in the recovery root. The reporting velocity is the parabolic UDF's `U_TARGET`. The derived mean velocity is recorded separately.

## WSL verification and deployment preparation

Run in the approved WSL checkout. The third command prints all 87 planned records. The optional Stage 0 inspection log resolves identities actually printed in that log. Windows preparation resolves the remaining R sources.

```bash
git --no-optional-locks status --short --branch
scripts/run_full_pytest.sh
.venv/bin/python -B scripts/mfbo/validation_20261216.py plan --detailed
```

Publish the tested commit from WSL as part of the approved deployment. On the idle Windows host, fetch that revision and check it out explicitly. Check the tracked and untracked status before switching. Keep a dirty Windows checkout intact and resolve it separately. The existing Ansys runtime and `.venv` are used.

```bash
cd /c/PyFluent
git --no-optional-locks status --short --branch
git fetch origin feat/export-mfbo-leaves
git log -1 --oneline origin/feat/export-mfbo-leaves
# Compare the displayed revision with the approved WSL commit, then run:
if [ -z "$(git --no-optional-locks status --porcelain)" ]; then
  git switch --detach origin/feat/export-mfbo-leaves
fi
git rev-parse HEAD
source .venv/Scripts/activate
export PYTHONUTF8=1 PYTHONIOENCODING=utf-8 PYFLUENT_PROJECT_ROOT='C:/pyfluent'
unset PYFLUENT_RUN_CONFIG PYFLUENT_SKIP_VALIDATION RO_PROCESS_SCAN
```

## Windows read-only capacity and preflight

Run when the host is idle. The hash-duplicate option can read many large files. Reported sizes are logical file sizes and the content duplicate totals are reported separately from the directory totals.

```bash
python -B scripts/host/validation_storage.py --root C:/ro_data_mfbo --hash-duplicates
python -B scripts/mfbo/validation_20261216.py preflight
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider
```

The full-queue default is 250 GiB available when starting production and a separate 30 GiB runtime reserve. The current measured 159.5 GiB falls below the default. Stage allowances are additional to the reserve. After reviewing smoke outputs, `--preferred-free-gib` and `--reserve-gib` can be supplied explicitly. The default root is on C; a separately approved absolute destination named `validation_20261216` on another local drive is supported with `--root`.

## Operator-run smoke and queue registration

The following commands are for Stage 2 approval. They launch Windows applications for the smoke only. The v3 smoke writes its own run, expects residual iterations 1–20, two retained checkpoints at 10 and 20, and positive window flux. The historical HF smoke measures isolated extraction and verifies the A/B/C face export. The R2 smoke is a diagnostic check and may report specific pressure, flux or UDM data unavailable.

```bash
python -B scripts/mfbo/validation_20261216.py smoke --smoke-case v3
python -B scripts/mfbo/validation_20261216.py smoke --smoke-case r4
python -B scripts/mfbo/validation_20261216.py smoke --smoke-case r2
python -B scripts/mfbo/validation_20261216.py prepare --detailed
python -B scripts/mfbo/validation_20261216.py status
```

The live R roster is resolved by `prepare`, even if the counts differ from Stage 0. Queue preparation hashes the pairs, verifies R4 exact grid metadata and emits any unavailable sources as individual records. One process runs at a time. Keep the Windows Git Bash console open for Discovery. Avoid redirecting the entire production console through a pipe.

## Production launch, monitoring and recovery

Only after the smoke results and disk capacity are approved, start production in the host console.

```bash
python -B scripts/mfbo/validation_20261216.py run --confirm-production
```

In another console, view state or the current attempt log. The Python commands use the configured Windows Python.

```bash
python -B scripts/mfbo/validation_20261216.py status
python -B - <<'PY'
import json
from collections import deque
from pathlib import Path
root = Path("C:/ro_data_mfbo/validation_20261216")
state = json.loads((root / "validation.state.json").read_text(encoding="utf-8"))
for job in state["jobs"].values():
    if job["status"] == "running":
        directory = root / job["attempts"][-1]["directory"]
        print(job["id"], directory)
        log = directory / "attempt.log"
        if log.is_file():
            with log.open(encoding="utf-8", errors="replace") as stream:
                print("".join(deque(stream, maxlen=20)))
for job in state["jobs"].values():
    if job["status"] in {"failed", "blocked", "unavailable", "interrupted"}:
        print(job["id"], job["status"], job.get("reason"))
PY
```

Check current processes and the process and boot identity in `lock_owner.json` before recovery. The Windows validation lease releases automatically when its owning process exits. Recovery of the host-wide lock is allowed only for a recorded validation owner whose PID is no longer live. A live or ambiguous lock is refused. Existing campaign queue locks are independent.

```bash
powershell.exe -NoProfile -Command 'Get-CimInstance Win32_OperatingSystem | Select-Object LastBootUpTime; Get-CimInstance Win32_Process | Where-Object { $_.Name -match "python|fluent|fl2510|cortex|discovery|spaceclaim" } | Select-Object Name,ProcessId,CreationDate,CommandLine | Format-List'
python -B scripts/mfbo/validation_20261216.py status
python -B scripts/mfbo/validation_20261216.py run --confirm-production --resume
```

An interrupted v3 run with a valid checkpoint can resume its iterations. A verified final can resume extraction. A validation BO evaluation with a terminal receipt is replayed into the same search journal without rerunning CFD or charging twice. If an incomplete HF fallback, ambiguous native final, or missing timing prevents safe recovery, that job stays blocked. Inspect `phases.json`, `errors.log`, the native manifest and worker logs before retrying. Use `--resume --retry-job JOB_ID` to reuse the existing attempt after a terminal failure or `--resume --new-attempt JOB_ID` to start a separate attempt after review. The runner refuses a new v3/factorial solve when the prior attempt has a final. Interruption without a trustworthy final in an isolated BO evaluation can be repeated only with the explicit search job ID. Earlier attempts remain separate.

When the runner is idle, regenerate only validation tables using:

```bash
python -B scripts/mfbo/validation_20261216.py summarize
```

## Unattended recovery of the 16 unfinished jobs

`scripts/mfbo/validation_recovery.py` runs the five recovery stages in order. Each stage runs in its own child process (`validation_20261216.py <command> --<stage>-recovery`). The child inherits the console, which Discovery needs. The production root `C:/ro_data_mfbo/validation_20261216` and every historical source stay read-only.

| Order | Stage | Jobs | Stage root under `C:/ro_data_mfbo` | Work |
|---|---|---|---|---|
| 1 | Q1 | 2–8 | `vrec_20261216_q1` | Verified recovered CAD (or fresh Discovery CAD), fresh v3 mesh, fresh solve and extraction |
| 2 | Q3 | 17A, 17B | `validation_20261216_init_recovery` | Unchanged `--init-recovery`: fresh 0.20 m/s solves initialised from the 0.15 / 0.25 m/s finals |
| 3 | Q5 | 25, 26B | `validation_20261216_q5_recovery` | Unchanged `--q5-recovery`: one shared A+1/B−1 mesh and two native solves |
| 4 | R01 | R01 | `vrec_20261216_r01` | Extraction only from the hash-verified historical D0817_a30 `u0p2_p6M` final |
| 5 | Q6 | 28–31 | `vr6` | Four fresh searches with empty histories |

The orchestration root `validation_20261216_recovery` holds `recovery_plan.json`, `recovery_progress.json`, `orchestrator.lock` and, after `combine`, the merged summary. New stage-root names are no longer than the production root name. Their derived Fluent paths therefore stay within the lengths production already wrote. Preflight checks this against the longest existing production path (`PATH_BUDGET`). Each prediction is the recovery directory plus the longest path inside a production directory of the same kind. Per-subtree lengths (mesh workflow files; solve checkpoints and post/extraction) are listed under `subtrees`. A Q6 evaluation nests `bo/<id>/e/<token16>/a01` above the Q5-length mesh and leaf. Under `vrec_20261216_q6`, the first Windows preflight predicted 256 characters against a production longest of 254. The Q6 and smoke roots are therefore `vr6` and `vr6s`, 13 characters shorter. The budget itself is unchanged, and preflight also checks the smoke root (`Q6S:*`).

**Q6 root cause.** At `c89319f`, `guarded_run` inside `Worker.evaluator` referred to `j`, which is local to `search()`. The NameError fired before the first child launch. `_ensure_mesh` re-raises any non-`DriverFailed` exception, and `LiveEvaluator` recorded it as `execution_failed` with zero charged time. Each search then finished its initial plan in seconds and was marked completed. The fix uses `self.job["id"]`. Driver calls are now wrapped. Any exception other than a child-stage `DriverFailed` (and any `LiveEvaluator` reason formatted as `<Exception>: ...`) stops the search as `controller_error` (failed) or `infrastructure` (blocked). It never becomes a CFD result. The evaluation request records `phase=controller_error` and no receipt is written. A completed search also needs every journal row to match its receipt, the full initial plan, and at least one valid CFD observation with bound reports. Otherwise the job fails with `failure_class` set to `no_evaluation`, `controller_error`, `initialization_incomplete`, `no_cfd_observation` or `no_valid_cfd_observation`. `no_feasible_design` is a legitimate completion. A valid evaluation also needs fresh `mesh_mfbo_case.py` and `solve_mfbo_case.py` exits in its receipt. A child call that returns no exit code is a fault, not a CFD stage failure. Examples are an `OSError` while starting it or any exception around it. `_Worker._run` would otherwise report `DriverFailed(stage, None)`. `external_stage_execution.json` records the exception under `error`. Child environments drop operator overrides (`PYFLUENT_RUN_CONFIG`, `RO_PROCESS_SCAN`, ...). The MFBO algorithm, acquisition, the 0.54 cost ratio, the 1723.0332789999884 s HF reference, the 11 h expected-cost stop and the 24.3895015837008 LMH target are unchanged (`verify_bo_reference`).

**R01 root cause.** The post-reboot resume re-staged the source into the same attempt. Extraction had already rebuilt `libudf/win64/3ddp_host/.sconsign.dblite`, so the strict copy comparison refused. A finished staging (`source.json` present) is now not copied again. Only its final pair is re-hashed against the source.

**Q1 CAD.** Preflight inspects `<q1-cad-root>/geometries/pillar/<geo>` (default: the production `models/v3`). `--q1-cad-root` selects another root inside `C:/ro_data_mfbo`. A design is `reuse` only when its PMDB hash, the exact decimal inputs (`pillar_cad._meta_inputs` of the queue's dimension strings), the derived layout, registry and face counts all match. The face counts follow the generator's contract (`pillar_cad._classify_and_name`). Every base label has at least one face, and `wall_spacer_hole` is always present. It is positive with a bore and an explicit `0` for a solid pillar (Jobs 2, 6, 7). A refusal names each differing field. A design with no CAD is `generate`. Any other state is `mismatch` and blocks preparation. Reused CAD is copied with its hashes and checked again at the destination. Its provenance is stored in the result.

### Read-only checks on Windows

```bash
cd /c/pyfluent
python -B scripts/mfbo/validation_recovery.py plan
python -B scripts/mfbo/validation_recovery.py preflight
for flag in --q1-recovery --init-recovery --q5-recovery --r01-recovery --q6-recovery; do
  python -B scripts/mfbo/validation_20261216.py preflight $flag --detailed --reserve-gib 80 --preferred-free-gib 100
done
```

`preflight` checks the production queue fingerprint and that its revision is `c89319f`. It requires that no production job is still running or pending, and that none of the 16 jobs except Q6 has a completed receipt. It reports the superseded Q6 evidence, the path budget, measured estimates and the disk check. It then runs each stage's own preflight. Use `--q1-cad-root` when the recovered Q1 CAD is outside the production `models/v3`.

### Windows pytest

Several recovery tests write synthetic trees as deep as the real ones. The deepest is 224 characters below `tmp_path` (the extraction-only end-to-end test: a Q5 recovery leaf's extract attempt log). The default Windows `tmp_path` (`C:\Users\<user>\AppData\Local\Temp\pytest-of-<user>\pytest-N\<test>`, about 95 characters) then exceeds MAX_PATH (WinError 3). Those tests fail up front and name the cause. Run the suite with a short basetemp that does not exist yet; pytest deletes an existing `--basetemp` directory.

```bash
mkdir -p /c/pt && BT=C:/pt/$(date -u +%m%d%H%M%S) && [ ! -e "$BT" ] && python -m pytest -q -p no:cacheprovider --basetemp="$BT"
```

### Minimal Q6 driver smoke

```bash
python -B scripts/mfbo/validation_recovery.py smoke-q6 --smoke-fidelity LF
```

One LF evaluation of Job 29's first initial design runs in `vr6s`. It goes through `guarded_run`, `mesh_mfbo_case.py` and `solve_mfbo_case.py`, then writes the receipt and the common v3 diagnostic. Expect `Q6_SMOKE` with `status=valid`, two stages with `returncode` 0 and a bound `leaf`. The searches never read this root. Move it aside before any second smoke.

### Prepare, run, monitor, combine

```bash
python -B scripts/mfbo/validation_recovery.py prepare
python -B scripts/mfbo/validation_recovery.py run --confirm-production
python -B scripts/mfbo/validation_recovery.py status
python -B scripts/mfbo/validation_recovery.py combine
```

`prepare` prepares each stage queue in order, then writes the sealed plan `recovery_plan.json`. The plan holds the git revision, production fingerprint, a size/mtime snapshot of the 16 production job trees and Q6 BO trees, path budget, disk check and estimates. `roster` is the ordered list of the 16 recovered job ids. `production_roster_status` is each job's production record (status, attempt, reason, result). A field recorded twice is refused. The plan is read back and checked as `run` will check it before `RECOVERY_PREPARED` is printed. Re-running `prepare` skips stages already prepared at the same revision. A stage queue from another revision is refused; see below. `run` skips completed stages. Failed or blocked jobs are recorded and the next stage continues. The orchestrator stops if a stage leaves pending, running or interrupted jobs, records a `disk` or `infrastructure` failure, or exits 1. A `STOP` file in the orchestration root has the same effect. Add `--resume` only after checking the host, as for a single stage. A stage job left `running` (crash) or `interrupted` (Ctrl+C) is not continued without `--resume`. `status` shows `pending` for a prepared stage that has not started and `not_prepared` when it has no queue. `combine` refuses if the production snapshot changed. It runs `combine-q5` when both Q5 jobs completed and merges the 71 production records with the 16 recovered ones into `validation_summary.csv`, `validation_comparisons.json` and `recovery_provenance.json`. The production Q6 records are listed as superseded and never used.

### Preparation that stopped before the sealed plan

At `bc8fc8b`, `prepare` wrote all five stage queues and then failed while building the plan (`TypeError: dict() got multiple values for keyword argument 'roster'`). No plan was written, so `run` cannot start. Under a later revision those queues are refused as being from another revision. Their `git_head` is never edited and the check is never relaxed. Instead, move unstarted queues aside:

```bash
python -B scripts/mfbo/validation_recovery.py status            # all 16: pending
python -B scripts/mfbo/validation_recovery.py audit-prepared    # read-only; exit 0 only when retirable
python -B scripts/mfbo/validation_recovery.py retire-prepared --confirm-retire
python -B scripts/mfbo/validation_recovery.py prepare
```

`audit-prepared` accepts a stage root only if it is a plain directory holding exactly `validation.queue.json`. That queue's fingerprint must verify and its campaign and job ids must match the stage. A run would have added `validation.state.json`, the locks, `lock_owner.json` and `jobs`/`bo`/`models`/`m`. The orchestration root may hold only `orchestrator.lock`. A `recovery_plan.json` or `recovery_progress.json` there makes the audit fail.

`retire-prepared` repeats the audit under the orchestrator lock. It renames only the stage roots from another revision into a new `C:/ro_data_mfbo/vr_retired_<UTC>/` and writes `retirement.json` (audit, moves, queue SHA-256). Nothing is deleted or edited. The production root, the smoke roots (`vr6s`, `vr6l`, `vr6h`) and the orchestration root stay where they are.

`tests/test_validation_recovery_e2e.py` drives `main()` on one synthetic workspace through plan, preflight, prepare, the reloaded plan, run, status, an interruption in Q5 and in a Q6 search, refusal without `--resume`, resume and combine. Only the Windows host, Discovery and Fluent are replaced. It also covers the audit and retirement of a partial preparation from another revision.

## Extraction-only recovery (`vrx`)

**Root cause.** At `f0f17cf` the report worker allowed the validation membrane export (`RO_VALIDATION_MEMBRANE=1`: CP-A/B/C and per-face fields) only below a directory named exactly `validation_20261216`, and then called `workspace()` with that production name as its default campaign. Every recovery stage that asks for the export solved (Q1 2–8, Q3 17A/17B), solved natively (Q5 25/26B) or restaged (R01), and its extraction then stopped before Fluent with `ValueError: Validation membrane export requires an isolated validation leaf.` The job is recorded `failed` (`RuntimeError: extract exited 1`) and the solved leaf stays as it was. Q6 is not affected: its BO children run native extraction, and `child_env` removes `RO_VALIDATION_MEMBRANE`.

**Guard.** `ro.validation_campaign.membrane_leaf` replaces the name test. An export is written only when all of these hold:

- The leaf lies under exactly one campaign root listed in `MEMBRANE_CAMPAIGNS`: production, `vrec_20261216_q1`, `validation_20261216_init_recovery`, `validation_20261216_q5_recovery`, `vrec_20261216_r01` and `vrx`. Historical data, the Q6 roots, the orchestration root and nested campaign names are refused.
- That root passes `workspace(root, campaign=root.name)`. `workspace()` no longer has a default campaign and refuses unknown names.
- The root holds a sealed queue whose fingerprint verifies. The queue's `campaign_id` is the root name and its `source_root` is the root's parent, so an approved name elsewhere is refused.
- The leaf is `jobs/<id>/aNN/d/runs/<family>/<geo>/<mesh>/<run>`.
- The job is in the queue with the same leaf identity. Its state entry is `running` in that attempt, and `RO_DATA_ROOT` is that attempt's `d`.
- For a job with sealed hashes, the leaf manifest names the same final pair.
- No path component from the root to the leaf is a symlink, junction or reparse point. The requested `case_path` is the canonical leaf, with no `..`.
- The final pair and every output directory stay inside the leaf.

The report worker prints `VALIDATION_LEAF` with the identity it accepted.

**Campaign.** `vrx` (`C:/ro_data_mfbo/vrx`) re-extracts saved finals. It never generates CAD, meshes or solves: `Worker.phase` allows only `copy_source` and `extract` for this kind, and `Worker.launch` refuses every script. The source roots are read-only.

`prepare` runs only after every recovery stage that feeds an extraction is finished, meaning no job is pending, running or interrupted. The Q6 stage only needs its sealed queue: its searches never feed an extraction, and its seed-3 jobs are replaced in `vr7` (below). A job whose recovery completed is left out, so it is never extracted twice. A Q1, Q3 or Q5 job is queued for extraction when all of the following hold:

- Its state is `failed`.
- `phases.json` shows a completed solve phase followed by a failed extraction phase and nothing after it.
- The leaf's last extract attempt log contains the guard message.
- `source_pair` verifies the final pair by SHA-256.
- The manifest is finished: `stop_reason` set and iterations > 0, at 0.20 m/s and 6 MPa, with the validated UDF and a mesh hash. Its revision equals the stage queue's.
- The case-local UDF equals the validated master patched for that velocity.
- The attempt mesh manifest matches.

Each stage adds its own requirements:

- **Q1:** the resolved settings, the canonical `models/v3` mesh and the sealed CAD decision with its PMDB/meta hashes.
- **Q3:** `initialization.json` must pass the same check as `verify_initialized_target`. That is the 0.15/0.25 m/s source hashes, the target UDF and the mesh.
- **Q5:** `native.json` must name this pair and the shared mesh in `m/shared_mesh.json`, and the native reports must still match their hashes.

Any other job is queued as `unavailable` with the reason. Examples are a failure for another reason, a hash mismatch or missing evidence.

R01 is extracted from the sealed `campaign_v3` final, as the production queue records it.

**Run.** `run` compares the evidence again; a changed job or stage stops the run. Each job then:

1. copies the pair into its own attempt, with SHA-256 checked at both ends;
2. copies its evidence files into `src/`;
3. runs the report worker with the same diagnostics and native extraction window as the original stage, and the same acceptance;
4. removes the copied pair once the receipt verifies (`copied_final_cleanup`).

The working copy's `libudf` may be rebuilt by extraction. A resumed attempt does not copy it again; the final pair is re-hashed instead.

Each receipt records the following:

- `extraction_recovery`: source campaign, attempt, solver revision, recovery status, failure cause, extractor revision and copy/extraction wall time.
- `historical_solver_s` and `recovery_extraction_s`.
- For Q5, the native `solver_s`/`extraction_s` and `diagnostic_extraction_s`, together with factors, stopping bundle, shared mesh and CAD timing.

Interruption and `--resume` work as in every other queue.

```bash
python -B scripts/mfbo/validation_20261216.py plan --extract-recovery
python -B scripts/mfbo/validation_20261216.py preflight --extract-recovery --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py prepare --extract-recovery --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py run --extract-recovery --confirm-production --only 2 --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py run --extract-recovery --confirm-production --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py status --extract-recovery
python -B scripts/mfbo/validation_20261216.py combine-final --extract-recovery
```

`EXTRACT_PREFLIGHT` lists each job's decision and reason, path budget, disk estimate and time estimate. The disk estimate is the largest copied pair, held only during its job. The time estimate is the measured extraction time of the same geometry when one exists. Sources are production receipts, or the source manifest for R01 (the `campaign_v3` D0817_a30 extraction). Otherwise it is the mean of the group's production analogs.

`--only 2` runs Job 2 by itself as the first real extraction; the other jobs stay `pending`. The next `run` verifies Job 2's receipt and does not extract it again. There is no separate smoke: the first job is a production job. `--only` is accepted only with `--extract-recovery`.

**Combine.** `combine-final` checks that production still matches the sealed recovery plan, and that the plan and the stage queues are those `vrx` was prepared from. It takes each of the 87 jobs from exactly one place, in this order:

1. `vrx`, for its 12 jobs;
2. `vr7`, for the seed-3 searches 30 and 31;
3. the recovery stage that owns the job (`vr6` keeps 28 and 29);
4. production.

`combine-final` refuses until `vr7` is prepared and finished, and until the seed-2 receipts and summaries still match what `vr7` sealed. The result is 71 production records, 12 extraction-only records, 2 seed-2 searches and 2 seed-3 searches.

It writes `validation_summary.csv`, `validation_comparisons.json` and `final_provenance.json`, plus `q5_combined.json` when 25 and 26B completed, and all of them go into `vrx` only. Each job records:

- the original campaign and status;
- the solver campaign, revision, attempt and status;
- the extraction campaign, extractor revision, attempt and status;
- the source final hashes;
- the numerical gates;
- the receipt and its SHA-256.

`tests/test_validation_isolation.py` runs the real report worker entry up to its Fluent launch for every approved leaf and every refusal. It also runs the `f0f17cf` worker against each recovery leaf to reproduce the refusal. `tests/f0f17cf_recovery_driver.py` runs the recovery in a `git clone --shared` checkout of `f0f17cf`, so the stage metadata is written by the running revision's own code. The run manifests and case UDFs come from the real solver functions; only Fluent, Discovery and the host are replaced. `tests/test_extraction_recovery_e2e.py` extracts all 12 jobs from that tree (Job 2 first, alone) and combines 87 records. It also runs the recovery with the `f0f17cf` guard in process, then `vrx` through prepare, interruption, refusal without `--resume`, resume, a SHA mismatch found while copying, and `combine-final`.

## License outage of 2026-12-26 and the seed-3 recovery (`vr7`)

**Incident.** The workstation's Ethernet failed on 2026-12-26 and was restored on 2026-12-28. Between 15:31:04 and 16:52:57 every Fluent launch of the seed-3 searches (Jobs 30, 31 in `vr6`) printed `Connected License Server List: <Shared_Web_License_Server>` and then `Unexpected license problem; exiting.` Job 30 recorded 28 evaluations and Job 31 recorded 32, every one `execution_failed`, with no final pair. Both ended `failed` (`no_cfd_observation`). 60 `cx2510.exe` processes were left behind. The seed-2 searches (28, 29) had finished before the outage, with no license-affected evaluation.

**Why it cascaded.** The mesher child exited non-zero. The adapter recorded the design as `execution_failed`; with no Fluent output in the mesh directory it labelled it `infrastructure`. `LiveEvaluator` escalates `infrastructure` to the native backoff only for a CAD leaf (`/geometries/`), so the row was absorbed as a design observation and the optimizer proposed the next candidate. `tests/f0f17cf_recovery_driver.py` reproduces this with the `f0f17cf` code: the outage injected into Jobs 30 and 31 gives exactly 28 and 32 failed observations. The orphans were not seen: the live-Fluent check (`ro.host_lock.FLUENT_PROCESS_RE`) did not match `cx2510.exe`, and a launch that fails before PyFluent has a session prints no `FLUENT_LAUNCH` line to clean up from.

**Detection.** `ro.infrastructure_failure` reads a failed stage's own output: its driver log and the transcript-like files written in its attempt since it started. Only explicit failure messages count: `Unexpected license problem`, `FlexNet Licensing error`, license checkout failures, no license available, license server unreachable and license lost. A transcript that only names the license server is normal. A signature next to a finished artifact of that stage (a mesh file for the mesher, the final pair for the solve, which also runs the native extraction) is ambiguous. A stage that left no Fluent output and no signature (the adapter's `infrastructure` label) is ambiguous too.

**Response in the BO searches** (`Worker.evaluator`; the native optimizer is unchanged, and `verify_bo_reference` still passes):

| Outcome | Recorded as a design observation | Retried | Queue |
|---|---|---|---|
| CFD failure: geometry, mesh, solver, numerical | yes, as before | no | continues |
| Controller exception | no (`ControllerError`) | no | continues |
| Confirmed license failure | no | yes: the native backoff (300, 600, 1200 s, capped at 7200 s), at most `RO_INFRA_MAX_FAILURES` consecutive failures (default 3, 1..10) | stops after the limit |
| Ambiguous | no | no | stops |
| Process of unproven ownership, or a survivor | no | no | stops |

A confirmed failure writes `infrastructure_failure.json` (signature lines, transcript hashes, stage, controller time, process cleanup) in its attempt. It adds an entry to `bo/<id>/infrastructure_incidents.json` with the consumed time, which is excluded from the budget. The design is not absorbed, so the acquisition model never sees it and nothing is charged; the native wait is in `infrastructure.json`. At the limit, the search raises `InfrastructureBlocked`, writes `pending_candidate.json` and the queue stops (`blocked`, `infrastructure`). `--resume` continues from the journal; the first evaluation must be that candidate, or the search blocks. The receipt's `bo.infrastructure` reports incidents, consumed time, native wait and `charged_to_budget_s = 0`.

**Processes.** `ro.process_ownership.AttemptProcesses` observes each stage child while it runs (every second for 3 minutes, then every 30 s). It records descendants by `(pid, creation time)`, so lineage survives a launcher that exits. After the child exits it stops what the attempt left behind and verifies they are gone. A process is the attempt's when it is new since the attempt started and either descends from the child or names the attempt's data root in its command line. A reused PID has another creation time and is never killed. A new Fluent-family process without that evidence, a survivor or an unreadable process table blocks the queue. Nothing is killed by executable name. `cx<version>.exe` now also counts as a live Fluent process before every stage.

**Seed-3 recovery.** `vr6` is kept as it is. `--seed3-recovery` prepares `C:/ro_data_mfbo/vr7` with only Jobs 30 (HF-only BO, seed 3) and 31 (MFBO, seed 3): the original seed-3 initial designs, the unchanged protocol and the fixed target 24.3895015837008 LMH. `prepare` seals:

- the verified seed-2 receipts, history and summary hashes and their facts (evaluations, valid HF/LF, best feasible HF, cumulative HF-eq);
- the seed-3 incident (evaluation directories, license-affected, final pairs), marked excluded from scientific comparison;
- the resolved initial designs, pregenerated CAD and the path budget (`vr7` is as long as `vr6`).

`run` compares the seed-2 evidence again.

```bash
python -B scripts/mfbo/validation_20261216.py plan --seed3-recovery
python -B scripts/mfbo/validation_20261216.py preflight --seed3-recovery --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py prepare --seed3-recovery --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py run --seed3-recovery --confirm-production --reserve-gib 80 --preferred-free-gib 100
python -B scripts/mfbo/validation_20261216.py status --seed3-recovery
```

After an infrastructure stop, check the license service with a real Fluent session, then rerun with `--resume`.

Tests: `tests/test_validation_infrastructure.py` covers classification, the evaluator per stage, the bounded stop and resume (same trajectory and charged budget as without the outage), process ownership with PID reuse, and seed-2/seed-3 evidence. `tests/test_extraction_recovery_e2e.py` reproduces the outage with `f0f17cf`, runs `vrx`, then `vr7` through an outage, a stop after three launches of one candidate, `--resume`, and `combine-final` with 87 unique records.
