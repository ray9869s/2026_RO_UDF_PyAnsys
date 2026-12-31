"""Read-only planning and source identity for the post-thesis campaign."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import stat
import uuid
from collections import Counter
from decimal import Decimal
from pathlib import Path, PureWindowsPath

from ro.bulk_cup import C_B_BENCHMARK_DEFINITION, CP_REPRODUCTION_ABS_TOL
from ro.convergence_quality import convergence_class
from ro.geometry_registry import format_mfbo_pillar_geo_id
from ro.mfbo_fidelity import parse_fidelity_level
from ro.report_binding import report_binding_status
from ro.solver_common import make_base_case_name, sha256_file

CAMPAIGN = "validation_20261216"
INIT_RECOVERY_CAMPAIGN = "validation_20261216_init_recovery"
Q5_RECOVERY_CAMPAIGN = "validation_20261216_q5_recovery"
# The recovery orchestration root holds plans, progress and combined summaries only.
RECOVERY_CAMPAIGN = "validation_20261216_recovery"
# Stage roots that run Fluent stay no longer than the production root name, so
# derived Fluent paths never exceed lengths the production campaign produced.
Q1_RECOVERY_CAMPAIGN = "vrec_20261216_q1"
R01_RECOVERY_CAMPAIGN = "vrec_20261216_r01"
# BO evaluations nest bo/<id>/e/<token16>/a01 above the Q5-length mesh and leaf
# paths, so the Q6 roots are short: the Windows preflight measured 256 characters
# under "vrec_20261216_q6" against a production longest path of 254.
Q6_RECOVERY_CAMPAIGN = "vr6"
# One throwaway evaluation through the real BO driver path. Never read by the searches.
Q6_SMOKE_CAMPAIGN = "vr6s"
# Extraction-only follow-up of the recovery: no CAD, mesh or solve; one diagnostic
# extraction per verified final pair, in an isolated working copy.
EXTRACT_RECOVERY_CAMPAIGN = "vrx"
# Fresh seed-3 searches (Jobs 30, 31) after the 2026-12-26 license outage. As short as
# vr6, so every BO path has exactly the length the Q6 recovery already produced.
SEED3_RECOVERY_CAMPAIGN = "vr7"
# The campaign_v3 benchmark expansion: fresh solves of the missing geometry x velocity
# keys on the original benchmark meshes (ro.benchmark_expansion). Its own short root.
BENCHMARK_EXPANSION_CAMPAIGN = "bx1"
NEW_RECOVERY_CAMPAIGNS = (Q1_RECOVERY_CAMPAIGN, R01_RECOVERY_CAMPAIGN, Q6_RECOVERY_CAMPAIGN, RECOVERY_CAMPAIGN,
                          Q6_SMOKE_CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN, SEED3_RECOVERY_CAMPAIGN,
                          BENCHMARK_EXPANSION_CAMPAIGN)
ALL_CAMPAIGNS = (CAMPAIGN, INIT_RECOVERY_CAMPAIGN, Q5_RECOVERY_CAMPAIGN, *NEW_RECOVERY_CAMPAIGNS)
# Campaigns whose leaves may receive the validation membrane export (CP-A/B/C and
# per-face fields). The Q6 roots run native extraction only; the orchestration
# root holds no leaves. Anything else, including historical data, is refused.
MEMBRANE_CAMPAIGNS = (CAMPAIGN, INIT_RECOVERY_CAMPAIGN, Q5_RECOVERY_CAMPAIGN, Q1_RECOVERY_CAMPAIGN,
                      R01_RECOVERY_CAMPAIGN, EXTRACT_RECOVERY_CAMPAIGN, BENCHMARK_EXPANSION_CAMPAIGN)
HISTORICAL_PARTS = {"ro_data", "campaign_v3", "mfbo3d", "meshstudy", "campaign_reextract_v2"}
STANDARD = "max035_min006_cpg5_bl4_peel2_y1h020_bms034"
FINE = STANDARD.removesuffix("034") + "020"
HF_MESH = "max085_min006_cpg5_bl12s4_peel2"
BASE = "u0p2_p6M"
PRESSURE = 6_000_000
PRIMARY_DP = "pressure_drop_spacer_per_m"
TARGET = Decimal("24.3895015837008")
HF_SECONDS = 1723.0332789999884
BO_REFERENCE = "eb5e8cba5a0f47f786409362a26487692735a0a7"
TRAVEL_HEAD = "8cdc3b701beebe9bd5f0c2dccc72484987e643a9"
UDF = "260822_RO_UDF.c"
UDF_SHA = "a744d829a08b5ea4778979d72a8d50df7f3cd65bf779ced231a9042779b6dffe"
INIT_SOURCE_VELOCITIES = {"17A": 0.15, "17B": 0.25}
CUP_020 = {"D1225_a30", "D2450_a30", "D2450_a45", "S_a144_l1733", "S_a193_l1733"}
AR250 = {"D1225_a30", "S_a072_l1733", "S_a144_l1733", "S_a193_l1733"}
PILLAR_DESIGNS = (
    ("0.750", "0.05625"), ("0.750", "0"), ("0.750", "0.07500"),
    ("0.725", "0.05625"), ("0.775", "0.05625"), ("0.725", "0"),
    ("0.775", "0"), ("0.775", "0.09375"),
)
FINAL_FIELDS = ("final_case_sha256", "final_data_sha256")
SUMMARY = Path("post/reports/summary_metrics_wide.csv")


class Blocked(RuntimeError):
    """An operator or infrastructure dependency may be resolved later."""


class DiskBlocked(Blocked):
    """Disk pressure stops the whole queue, including later independent jobs."""


class InfrastructureBlocked(Blocked):
    """A confirmed or ambiguous infrastructure failure. The whole queue stops; resume after host checks."""

    def __init__(self, message, failure_class="infrastructure"):
        super().__init__(message)
        self.failure_class = failure_class


class Unavailable(RuntimeError):
    """The requested historical source is unavailable."""


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def read_object(path):
    path = Path(path)
    if not path.is_file():
        return {}
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return result


def read_wide(leaf):
    path = Path(leaf) / SUMMARY
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 1:
        raise ValueError(f"Expected one summary row: {path}")
    return rows[0]


def atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp_{uuid.uuid4().hex[:8]}")
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def queue_fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def workspace(path, *, campaign):
    """The canonical root of one named campaign. There is no default campaign."""
    if campaign not in ALL_CAMPAIGNS:
        raise ValueError(f"Unknown validation campaign: {campaign!r}")
    requested = Path(path).expanduser()
    resolved = requested.resolve()
    if not requested.is_absolute() or requested.name != campaign or resolved != requested:
        raise ValueError(f"Use an absolute, canonical, unlinked {campaign} directory: {path}")
    if HISTORICAL_PARTS.intersection(part.casefold() for part in resolved.parts):
        raise ValueError(f"Validation root overlaps historical data: {resolved}")
    if campaign == INIT_RECOVERY_CAMPAIGN and any(p.name.casefold() == CAMPAIGN for p in resolved.parents):
        raise ValueError(f"Initialization recovery root overlaps the production campaign: {resolved}")
    if campaign == Q5_RECOVERY_CAMPAIGN and any(
        p.name.casefold() in (CAMPAIGN, INIT_RECOVERY_CAMPAIGN, Q5_RECOVERY_CAMPAIGN) for p in resolved.parents
    ):
        raise ValueError(f"Q5 recovery root overlaps another validation campaign: {resolved}")
    if campaign in NEW_RECOVERY_CAMPAIGNS and any(
        p.name.casefold() in {name.casefold() for name in ALL_CAMPAIGNS} for p in resolved.parents
    ):
        raise ValueError(f"Recovery root overlaps another validation campaign: {resolved}")
    return resolved


def initialization_source_id(job_id):
    run = make_base_case_name(INIT_SOURCE_VELOCITIES[job_id], PRESSURE)
    return f"campaign_v3/runs/diamond/D2450_a45/{STANDARD}/{run}"


def contained(root, path):
    """Keep both the lexical path and its resolved target within the validation root."""
    path = Path(path)
    if not path.is_relative_to(root) or path.resolve() != path or ".." in path.parts:
        raise ValueError(f"Unsafe validation output: {path}")
    return path


FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def unlinked(root, path):
    """No component from ``root`` down to ``path`` is a symlink, junction or other reparse point."""
    current = Path(root)
    for part in (Path(path).relative_to(root).parts if Path(path) != Path(root) else ()):
        current = current / part
        info = os.lstat(current)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked or reparse-point path in a validation leaf: {current}")
    info = os.lstat(root)
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Linked or reparse-point validation root: {root}")
    return Path(path)


def leaf_identity(job):
    """(family, geo, mesh, run) a queue job may write, or None for a search."""
    if job.get("kind") == "bo":
        return None
    if job.get("kind") in ("historical_extract", "travel_reference"):
        return tuple(str(job.get("source_id") or "").split("/")[-4:]) if job.get("source_id") else None
    family = job.get("family") or ("pillar" if job.get("group") == "Q5" else None)
    return family, job.get("geo"), job.get("mesh"), job.get("run")


def sealed_queue(root):
    """A queue file whose fingerprint, campaign and source root identify ``root``."""
    queue = read_object(root / "validation.queue.json")
    given = queue.pop("fingerprint", None)
    if not given or queue_fingerprint(queue) != given:
        raise ValueError(f"Validation membrane export needs a sealed queue: {root}")
    if queue.get("campaign_id") != root.name or Path(queue.get("source_root", "")) != root.parent:
        raise ValueError(f"Queue campaign or source root does not identify {root}")
    return dict(queue, fingerprint=given)


def membrane_leaf(case_path, *, requested, data_root, outputs=()):
    """Where a validation membrane export may be written. Raises ValueError otherwise.

    The leaf must be ``<root>/jobs/<id>/aNN/d/runs/<family>/<geo>/<mesh>/<run>``
    (or ``smoke/<id>/aNN/...``) under exactly one approved campaign root that is a
    direct child of the source root its sealed queue records. The job must be in that
    queue with the same leaf identity, its attempt must be the one the runner marked
    running, ``RO_DATA_ROOT`` must be that attempt's ``d`` and no path component may
    be a link or reparse point. Every output stays inside the leaf.
    """
    if requested is None or data_root is None:
        raise ValueError("Validation membrane export requires an explicit case_path and RO_DATA_ROOT.")
    leaf = Path(case_path)
    if (not leaf.is_absolute() or ".." in Path(requested).parts or Path(requested) != leaf
            or leaf.resolve() != leaf):
        raise ValueError(f"Validation membrane export requires a canonical, unlinked leaf: {requested}")
    names = {name.casefold() for name in ALL_CAMPAIGNS}
    owners = [p for p in leaf.parents if p.name.casefold() in names]
    if len(owners) != 1 or owners[0].name not in MEMBRANE_CAMPAIGNS:
        raise ValueError("Validation membrane export requires an isolated validation leaf "
                         f"of one of {MEMBRANE_CAMPAIGNS}: {leaf}")
    root = workspace(owners[0], campaign=owners[0].name)
    rel = leaf.relative_to(root).parts
    if (len(rel) != 9 or rel[0] not in ("jobs", "smoke") or not re.fullmatch(r"a\d{2}", rel[2])
            or rel[3:5] != ("d", "runs")):
        raise ValueError(f"Unexpected validation leaf layout: {leaf}")
    data = root.joinpath(*rel[:4])
    if Path(data_root) != data:
        raise ValueError(f"RO_DATA_ROOT {data_root} is not the leaf's attempt data root {data}")
    unlinked(root, leaf)
    queue = sealed_queue(root)
    jid, attempt = rel[1], rel[2]
    if rel[0] == "jobs":
        job = next((j for j in queue["jobs"] if j["id"] == jid), None)
        state = read_object(root / "validation.state.json")
        if state.get("fingerprint") != queue["fingerprint"]:
            raise ValueError(f"Queue and state of {root} differ")
    else:
        state = read_object(root / f"{jid}.state.json")
        job = {"id": jid} if jid.startswith("smoke-") else None
        if job is not None:
            job = None if not state.get("fingerprint") else {**job, "kind": "smoke"}
    entry = state.get("jobs", {}).get(jid, {})
    directory = "/".join(rel[:3])
    if (job is None or entry.get("status") != "running" or entry.get("attempt") != attempt
            or not any(a.get("directory") == directory for a in entry.get("attempts", []))):
        raise ValueError(f"No running validation job owns this leaf: {leaf}")
    if job.get("kind") != "smoke" and leaf_identity(job) != tuple(rel[5:]):
        raise ValueError(f"Leaf identity differs from queue job {jid}: {leaf}")
    sealed = job.get("hashes") or (job.get("source") or {}).get("final_sha256")
    if sealed is not None:
        manifest = read_object(leaf / "manifest.json")
        if [manifest.get(k) for k in FINAL_FIELDS] != list(sealed):
            raise ValueError(f"Leaf manifest names another final pair than queue job {jid}: {leaf}")
    for path in outputs:
        contained(leaf, Path(path))
    return dict(campaign=root.name, root=str(root), job_id=jid, attempt=attempt, kind=job.get("kind"),
                queue_fingerprint=queue["fingerprint"])


def historical_path(root, path):
    path = Path(path)
    if not path.is_relative_to(root) or path.resolve() != path or ".." in path.parts:
        raise ValueError(f"Unexpected historical source path: {path}")
    return path


def source_pair(leaf, *, verify=True):
    leaf = Path(leaf)
    family, geo, mesh, run = leaf.parts[-4:]
    m = read_object(leaf / "manifest.json")
    identity = dict(family=family, geo_id=geo, mesh_id=mesh, run_id=run)
    if any(m.get(k) != v for k, v in identity.items()) or (leaf / "BROKEN").exists():
        raise Unavailable(f"Missing/conflicting manifest identity or BROKEN marker: {leaf}")
    files = tuple(leaf / f"{geo}_{run}_final.{ext}.h5" for ext in ("cas", "dat"))
    expected = tuple(m.get(k) for k in FINAL_FIELDS)
    if not all(isinstance(h, str) and re.fullmatch(r"[a-f0-9]{64}", h) for h in expected):
        raise Unavailable(f"Missing case/data hashes: {leaf}")
    if not all(p.is_file() and p.stat().st_size > 0 and p.resolve() == p for p in files):
        raise Unavailable(f"Missing/empty/linked case or data: {leaf}")
    if verify and tuple(map(sha256_file, files)) != expected:
        raise Unavailable(f"Final case/data SHA-256 mismatch: {leaf}")
    return m, files, expected


def stored_cp(w):
    """Identify the saved benchmark statistic from its own original report."""
    cp = number(w.get("cp_meanfirst_live_window_avg"))
    cup = number(w.get("c_b_cup_window_mol_m3"))
    mid = number(w.get("c_b_window_mol_m3"))
    cm = number(w.get("cm_area_mean_window_live_meanfirst"))
    if cm is None:
        cm = number(w.get("cm_area_mean_window_live"))
    perm = number(w.get("cp_ref_area_live"))

    def matches(bulk):
        return (None not in (cp, cm, perm, bulk) and bulk > perm
                and abs(cp - (cm - perm) / (bulk - perm)) <= CP_REPRODUCTION_ABS_TOL)

    label = (w.get("c_b_benchmark_definition") or "").strip()
    if cp is None:
        return "missing", None
    if label == C_B_BENCHMARK_DEFINITION and matches(cup):
        return "cup_massavg", cp
    if matches(mid) and (label == "midplane" or (not label and not matches(cup))):
        return "midplane", cp
    return "unresolved", cp


def acceptance(m, *, historical=None):
    keys = ("convergence_quality", "convergence_quality_failures", "continuity_final",
            "lmh_relative_difference", "mass_balance_relative_error",
            "monitor_trend_last500_lmh", "monitor_trend_last500_dp")
    return {
        "raw": {key: str(m[key]) if isinstance(m.get(key), float) and not math.isfinite(m[key])
                else m.get(key) for key in keys},
        "current_class": convergence_class(m),
        "reconstructed_continuity_boundary": convergence_class(m) == "continuity_boundary",
        "historical_class": historical,
        "historical_class_source": "Thesis Chapter 4 Table 4.2" if historical else None,
    }


def r2_acceptance(leaf, manifest):
    from ro.monitor_change import monitor_changes

    original = acceptance(manifest, historical="continuity_boundary")
    trends = monitor_changes(leaf, n=500)
    fields = ("monitor_trend_last500_lmh", "monitor_trend_last500_dp")
    values = {key: trends.get(key) for key in fields}
    original["monitor_files_reconstruction"] = {
        "trends": values,
        "class": convergence_class({**manifest, **values}) if all(v is not None for v in values.values()) else None,
        "source": "source monitor files, last usable 500-iteration window",
    }
    return original


def original_grid_input(raw, canonical):
    """Allow exactly the original 17-point grid's float spelling (at most one ULP)."""
    try:
        actual, wanted = float(raw), float(Decimal(canonical))
    except (ValueError, TypeError, ArithmeticError):
        return False
    index = Decimal(canonical) * 16 / Decimal("0.30")
    if index != index.to_integral_value() or not 0 <= index <= 16:
        return False
    grid_value = float(index) * (0.30 / 16)
    return (actual in (wanted, grid_value) and abs(actual - wanted) <= math.ulp(wanted))


def benchmark_inventory(source_root):
    root = source_root / "campaign_v3"
    observed = []
    for leaf in sorted((root / "runs").glob("*/*/*/*")):
        family, geo, mesh, run = leaf.parts[-4:]
        if (not leaf.is_dir() or mesh not in {STANDARD, STANDARD + "_ar250"}
                or re.fullmatch(r"u\d+p\d+_p6M", run) is None):
            continue
        historical_path(root, leaf)
        errors = []
        try:
            m = read_object(leaf / "manifest.json")
        except (OSError, ValueError) as exc:
            m = {}
            errors.append(f"manifest: {exc}")
        try:
            w = read_wide(leaf)
        except (OSError, ValueError, csv.Error) as exc:
            w = {}
            errors.append(f"summary: {exc}")
        if not m and not w and not errors and not any(leaf.glob("*_final.*.h5")):
            continue
        definition, cp = stored_cp(w)
        first = run == BASE
        historical = "continuity_boundary" if first and geo == "P_p100_h00" else None
        memberships = [
            key for key, member in (("R1", first and definition == "midplane"),
                                    ("R2", historical is not None),
                                    ("R3", family == "pillar")) if member
        ]
        observed.append({
            "source_id": leaf.relative_to(source_root).as_posix(),
            "geo": geo, "family": family, "mesh": mesh, "run": run,
            "velocity": m.get("u_target_ms"), "memberships": memberships,
            "acceptance": acceptance(m, historical=historical), "binding": report_binding_status(leaf),
            "inspection_errors": errors,
            "definition": definition, "cp": cp, "midplane_cp": number(w.get("cp_meanfirst_live_window_avg_midplane")),
            "cb_midplane": number(w.get("c_b_window_mol_m3")),
            "cb_cup": number(w.get("c_b_cup_window_mol_m3")),
            "dp": number(w.get(PRIMARY_DP)), "lmh": number(w.get("lmh_window_module")),
            "exposed_lmh": number(w.get("lmh_window_exposed")),
            "cp_c_excess": (None if number(w.get("cpc_window_avg_flux")) is None
                            else number(w["cpc_window_avg_flux"])-1),
        })
    return observed


def r4_sources():
    for dp, hole in PILLAR_DESIGNS[:3]:
        geo = format_mfbo_pillar_geo_id(float(dp), float(hole), 0.4)
        yield dict(source_id=f"mfbo3d/runs/pillar/{geo}/{HF_MESH}/{BASE}_hfm",
                   geo=geo, family="pillar", mesh=HF_MESH, run=BASE + "_hfm",
                   velocity=0.2, dimensions=[dp, hole, "0.400"], memberships=["R4"])


def resolved_sources(source_root, inventory):
    """Resolve R membership and global pair dedup while preserving unavailable sources."""
    rows = [r for r in inventory if r["memberships"]] + list(r4_sources())
    seen, result = {}, []
    for src in rows:
        leaf = source_root / src["source_id"]
        historical_path(source_root, leaf)
        try:
            m, _, hashes = source_pair(leaf)
            if "R4" in src["memberships"]:
                g = source_root / "mfbo3d/geometries/pillar" / src["geo"]
                raw = read_object(g / (src["geo"] + "_meta.json")).get("inputs", {})
                dp, hole, df = src["dimensions"]
                if (str(raw.get("geo_id")) != src["geo"] or number(raw.get("d_p_mm")) != float(dp)
                        or number(raw.get("d_f_mm")) != float(df)
                        or not original_grid_input(raw.get("d_h_mm"), hole)
                        or number(m.get("u_target_ms")) != 0.2 or number(m.get("p_gauge_pa")) != PRESSURE
                        or convergence_class(m) != "pass"):
                    raise Unavailable(f"R4 dimensions, operating point or acceptance unresolved: {leaf}")
                src = {**src, "raw_dimensions": raw, "acceptance": acceptance(m),
                       "binding": report_binding_status(leaf)}
        except (Unavailable, OSError, ValueError) as exc:
            result.append({**src, "unavailable": str(exc)})
            continue
        if hashes in seen:
            primary = seen[hashes]
            primary["aliases"].append(src["source_id"])
            primary["memberships"] = sorted(set(primary["memberships"]) | set(src["memberships"]))
            continue
        row = {**src, "hashes": list(hashes), "aliases": []}
        seen[hashes] = row
        result.append(row)
    return result


def inventory_counts(inventory):
    counts = Counter(r["definition"] for r in inventory)
    counts.update(k for row in inventory for k in row["memberships"])
    counts["total"] = len(inventory)
    counts["R1_R3_unique"] = sum(bool(row["memberships"]) for row in inventory)
    cups = {r["geo"] for r in inventory if r["run"] == BASE and r["definition"] == "cup_massavg"}
    return dict(counts=counts, cup_020=sorted(cups), missing_cup_020=sorted(CUP_020 - cups),
                extra_cup_020=sorted(cups - CUP_020))


def q5_level(raw, a, b, c):
    """Factor switches are explicit, with the native stopping/acceptance bundle intact."""
    native = raw["HF_m" if c == -1 else "LF_d"]
    return {
        **native,
        "n_active": 7 if a == -1 else 3,
        "window_source": "fidelity_table",
        "n_lead_excluded": 4 if a == -1 else 1,
        "bl_layers": 12 if b == -1 else 4,
        "spacer_bl_layers": 4,
    }


def plan(fidelity, sources=None):
    jobs = []

    def solve(job_id, group, family, geo, u, *, mesh=STANDARD, dimensions=None, **extra):
        run = make_base_case_name(float(u), PRESSURE)
        jobs.append(dict(id=str(job_id), group=group, kind="solve", family=family, geo=geo,
                         velocity=u, pressure_pa=PRESSURE, run=run, mesh=mesh,
                         dimensions=dimensions, **extra))

    for i, (d, h) in enumerate(PILLAR_DESIGNS, 1):
        solve(i, "Q1", "pillar", format_mfbo_pillar_geo_id(float(d), float(h), .4), "0.200",
              dimensions=[d, h, "0.400"])
    for i, family, geo, speed, target in (
        (9,"diamond","D2450_a45","0.157",25000), (10,"pillar","P_p80_h15","0.097",25000),
        (11,"pillar","P_p60_h15","0.137",35000), (12,"ml","M_c160","0.173",35000),
        (13,"pillar","P_p60_h15","0.175",50000), (14,"ml","M_c267","0.187",50000),
    ):
        solve(i, "Q2", family, geo, speed, target_pa_per_m=target)
    for i, speed in ((15,"0.175"),(16,"0.225"),(17,"0.200"),(18,"0.190"),(19,"0.210"),
                     ("17A","0.200"),("17B","0.200")):
        solve(i, "Q3", "diamond", "D2450_a45", speed)
        source = f"campaign_v3/runs/diamond/D2450_a45/{STANDARD}"
        if i == 17:
            jobs[-1].update(kind="travel_reference", source_id=source + "/" + BASE)
        elif i in ("17A", "17B"):
            jobs[-1]["init_source"] = initialization_source_id(i)
    for earlier in (1, 2):
        ref = jobs[earlier - 1]
        solve(19 + earlier, "Q4", ref["family"], ref["geo"], ref["velocity"], mesh=FINE,
              dimensions=ref["dimensions"], comparison_job=str(earlier))
    for i, family, geo in ((22,"diamond","D2450_a45"), (23,"pillar","P_p80_h15"), (24,"ml","M_c267")):
        solve(i, "Q4", family, geo, "0.100", mesh=FINE,
              comparison_source=f"campaign_v3/runs/{family}/{geo}/{STANDARD}/u0p1_p6M")
    from ro.mfbo_adapter import mesh_id_for_settings
    for i, a, b, c in (("25C",-1,-1,-1),("26C",1,1,1),("25",1,-1,-1),("26",-1,1,-1),
                        ("27",-1,-1,1),("25B",1,1,-1),("26B",1,-1,1),("27B",-1,1,1)):
        from ro.mfbo_fidelity import run_id_for_level
        level = parse_fidelity_level(q5_level(fidelity, a, b, c))
        geo = format_mfbo_pillar_geo_id(.75, .05625, .4, n_active=level["n_active"])
        solve(i, "Q5", "pillar", geo, "0.200", mesh=mesh_id_for_settings(level),
              dimensions=["0.750","0.05625","0.400"], factors=dict(A=a,B=b,C=c),
              level=level, mesh_group=f"A{a:+d}B{b:+d}")
        jobs[-1]["run"] = run_id_for_level(BASE, level)

    if sources is None:
        sources = [{"source_id": None, "memberships": ["R1/R2/R3 (host inventory)"]}
                   for _ in range(46)] + list(r4_sources())
    for i, src in enumerate(sources, 1):
        jobs.append({**src, "id": f"R{i:02d}", "group": "R", "kind": "historical_extract"})
    for i, (seed, method) in enumerate(((2,"hf_bo"), (2,"mfbo"), (3,"hf_bo"), (3,"mfbo")), 28):
        jobs.append(dict(id=str(i), group="Q6", kind="bo", seed=seed, method=method))
    return jobs


def planned_root_text():
    return PureWindowsPath("C:/ro_data_mfbo") / CAMPAIGN
