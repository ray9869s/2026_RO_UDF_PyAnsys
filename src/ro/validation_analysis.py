"""Pure analysis of validation and immutable historical observations."""

from __future__ import annotations

import math
from decimal import Decimal
from itertools import combinations

from ro.validation_campaign import TARGET, number

CP_LIMIT = 0.040
DP_LIMIT = 72_000
THESIS_CP = {"D2450_a45": 0.0708, "P_p80_h15": 0.0742, "P_p80_h30": 0.0768}
THESIS_GAPS = {35000: 0.0042, 50000: 0.0129}


def excess(value):
    v = number(value)
    return None if v is None else float(Decimal(str(v)) - 1)


def difference(value, reference):
    if value is None or reference is None:
        return dict(signed=None, absolute=None, relative=None)
    delta = value - reference
    return dict(signed=delta, absolute=abs(delta), relative=None if reference == 0 else delta / abs(reference))


def response(w, *, valid):
    cp = dict(a=excess(w.get("cp_meanfirst_live_window_avg")),
              b=excess(w.get("cp_meanfirst_live_window_avg_midplane")),
              c=excess(w.get("cpc_window_avg_flux")))
    dp = number(w.get("pressure_drop_spacer_per_m"))
    installed = number(w.get("lmh_window_module"))
    exposed = number(w.get("lmh_window_exposed"))
    result = dict(cp=cp, pressure_gradient_pa_per_m=dp, installed_lmh=installed,
                  exposed_lmh=exposed, covered_fraction=None if exposed in (None, 0) or installed is None
                  else 1-installed/exposed, valid=valid)
    result["constraints"] = {
        k: dict(cp_margin=None if v is None else CP_LIMIT - v,
                dp_margin_pa_per_m=None if dp is None else DP_LIMIT - dp,
                feasible=None if not valid or v is None or dp is None
                else v <= CP_LIMIT and dp <= DP_LIMIT)
        for k, v in cp.items()
    }
    return result


def matched_comparison(new, historical):
    a, b = new["cp"], historical["cp"]
    result = {
        "new_cp_a_minus_b": difference(a["a"], a["b"]),
        "new_cp_b_minus_c": difference(a["b"], a["c"]),
        "hf_cp_a_minus_b": difference(b["a"], b["b"]),
        "hf_cp_b_minus_c": difference(b["b"], b["c"]),
        "new_v3_cp_c_minus_historical_hf_cp_c": difference(a["c"], b["c"]),
        "new_v3_cp_a_minus_historical_hf_cp_c": difference(a["a"], b["c"]),
    }
    for k in ("installed_lmh", "exposed_lmh", "pressure_gradient_pa_per_m"):
        result[k] = difference(new[k], historical[k])
    for key, treatment in (("same_cp_definition", "c"), ("v3_benchmark_vs_native_hf", "a")):
        x, y = new["constraints"][treatment], historical["constraints"]["c"]
        result[key] = {
            field: difference(x[field], y[field]) for field in ("cp_margin", "dp_margin_pa_per_m")
        } | {"historical_feasible": y["feasible"], "new_feasible": x["feasible"]}
    return result


def ranking(responses, definition):
    """Rank the jointly feasible designs by installed-area LMH, preserving ties."""
    eligible = sorted(
        ((key, r["installed_lmh"]) for key, r in responses.items()
         if r["installed_lmh"] is not None and r["constraints"][definition]["feasible"] is True),
        key=lambda item: (-item[1], item[0]),
    )
    previous = None
    ranks = {}
    for index, (key, value) in enumerate(eligible, 1):
        if previous != value:
            rank = index
        ranks[key] = rank
        previous = value
    return ranks


def interpolate(observations, pressure):
    """Adjacent eligible observations only, with a provenance-bearing bracket."""
    if pressure is None or pressure <= 0:
        return {"status": "invalid_pressure", "cp_excess": None, "bracket": []}
    points = sorted(
        (p for p in observations if p["dp"] is not None and p["dp"] > 0 and p["cp_excess"] is not None),
        key=lambda r: r["dp"],
    )
    if any(a["dp"] == b["dp"] for a, b in zip(points, points[1:])):
        return {"status": "ambiguous_duplicate_pressure", "cp_excess": None, "bracket": []}
    for point in points:
        if pressure == point["dp"]:
            return {"status": "exact_observation", "cp_excess": point["cp_excess"], "bracket": [point]}
    for left, right in zip(points, points[1:]):
        if left["dp"] < pressure < right["dp"]:
            weight = (math.log(pressure)-math.log(left["dp"])) / (math.log(right["dp"])-math.log(left["dp"]))
            cp = left["cp_excess"] + weight * (right["cp_excess"]-left["cp_excess"])
            return {"status": "interpolated", "cp_excess": cp, "bracket": [left, right]}
    return {"status": "outside_available_bracket", "cp_excess": None, "bracket": []}


def history_series(inventory, extracted, definition):
    points = {}
    for row in inventory:
        if row["binding"] != "bound" or row["acceptance"]["current_class"] not in ("pass", "continuity_boundary"):
            continue
        current = extracted.get(row["source_id"], {}).get("cp", {})
        if definition == "stored":
            modulus = row["cp"] if row["definition"] in ("cup_massavg", "midplane") else None
            cp, tag = excess(modulus), row["definition"]
        elif definition == "A":
            cp = current.get("a")
            if cp is None and row["definition"] == "cup_massavg":
                cp = excess(row["cp"])
            tag = "cup_massavg"
        else:
            cp = current.get("b")
            if cp is None:
                cp = excess(row["cp"] if row["definition"] == "midplane" else row["midplane_cp"])
            tag = "midplane"
        points.setdefault(row["geo"], []).append(
            dict(source_id=row["source_id"], pressure_definition="pressure_drop_spacer_per_m",
                 dp=row["dp"], velocity=row["velocity"], cp_excess=cp, definition=tag, family=row["family"])
        )
    return points


def thesis_check(series):
    tables = {}
    for target in (25000, 35000, 50000):
        rows = {geo: interpolate(points, target) for geo, points in series.items()
                if points[0]["family"] not in ("empty", "sin")}
        pillars = [r["cp_excess"] for r in rows.values()
                   if r["bracket"] and r["bracket"][0]["family"] == "pillar"]
        others = [r["cp_excess"] for r in rows.values()
                  if r["bracket"] and r["bracket"][0]["family"] != "pillar"]
        tables[str(target)] = {"designs": rows}
        if target == 25000:
            tables[str(target)]["checks"] = {geo: difference(rows.get(geo, {}).get("cp_excess"), ref)
                                            for geo, ref in THESIS_CP.items()}
        else:
            gap = min(others) - max(pillars) if pillars and others else None
            tables[str(target)].update(gap=gap, thesis=THESIS_GAPS[target],
                                       discrepancy=difference(gap, THESIS_GAPS[target]))
    return tables


def factorial(rows, *, extra_fields=()):
    fields = ("cp_c_excess", "installed_lmh", "pressure_gradient_pa_per_m",
              "solver_s", "extraction_s", "standardized_total_s", *extra_fields)
    combos = {tuple(r["factors"][k] for k in "ABC") for r in rows}
    if len(rows) != 8 or len(combos) != 8:
        return {"complete": False, "effects": {}}
    effects = {}
    for field in fields:
        if any(not r.get("response_valid") or number(r.get(field)) is None for r in rows):
            continue
        effects[field] = {
            "".join(term): sum(math.prod(r["factors"][k] for k in term) * r[field] for r in rows) / 4
            for size in (1, 2, 3) for term in combinations("ABC", size)
        }
    return {"complete": len(effects) == len(fields), "effects": effects,
            "coding": "HF-like=-1, LF-like=+1; effects are mean(+1)-mean(-1)",
            "replication": "single geometry; unreplicated; descriptive contrasts"}


def bo_report(history, initial_count):
    def valid_hf(r):
        return r["fidelity"] == "HF" and r["status"] == "valid" and r["feasible"] and number(r.get("lmh")) is not None

    initial = [r for r in history if not r["sequential"]]
    best_initial = max((r for r in initial if valid_hf(r)), key=lambda r: r["lmh"], default=None)
    best_final = max((r for r in history if valid_hf(r)), key=lambda r: r["lmh"], default=None)
    first = next((r for r in history if valid_hf(r)), None)
    hit = next((r for r in history if valid_hf(r) and Decimal(str(r["lmh"])) >= TARGET), None)
    complete = len(initial) == initial_count
    return dict(
        target_lmh=str(TARGET), initial_complete=complete,
        best_feasible_initial_hf_lmh=None if best_initial is None else best_initial["lmh"],
        reached_before_first_acquisition=not hit["sequential"] if hit else (False if complete else None),
        target_cost_interpretation="initialization" if hit and not hit["sequential"] else "acquisition_or_unreached",
        initialization_cost_hf_eq=initial[-1]["cumulative_hf_equivalent"] if complete and initial else None,
        initialization_cost_s=initial[-1]["cumulative_wall_s"] if complete and initial else None,
        incumbent_after_initialization=None if not complete else best_initial,
        improvement_after_initialization=None if not complete or best_initial is None or best_final is None
        else best_final["lmh"]-best_initial["lmh"],
        first_feasible_hf=first, first_target_attainment=hit, final_best_feasible_hf=best_final,
        final_best_feasible_hf_lmh=None if best_final is None else best_final["lmh"],
        incumbent_history=[{k:r.get(k) for k in ("step","sequential","cumulative_hf_equivalent",
                                                 "evaluation_phase", "best_hf_feasible_lmh")} for r in history],
        charged_cost_by_fidelity_s={f: sum(r["charged_wall_s"] for r in history
                                           if r.get("fidelity") == f and "charged_wall_s" in r)
                                    for f in ("HF", "LF")},
        charged_failed_cost_s=sum(r.get("charged_wall_s", 0) for r in history if r.get("status") != "valid"),
    )
