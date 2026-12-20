# -*- coding: utf-8 -*-
"""
3_experiment.py  -  FULL EXPERIMENT PIPELINE (RQ1, RQ2, RQ3)
===============================================================
Comparing Heuristic and MILP Facility-Location Methods for Cost-Service
Trade-offs in an Australian Distribution Network.

One documented entry point.  Reads the UNTOUCHED workbook, rebuilds the processed
data, runs every required experiment, validates, and exports tables + figures.

    python 3_experiment.py --stage all                 # everything
    python 3_experiment.py --stage run --scenarios S0  # only some scenarios
    python 3_experiment.py --stage report              # merge + tables + figures

Stages
  validate : data / cost-band / baseline / small-instance tests
  run      : run scenarios -> results/runs_<S>.csv, assign_<S>.csv
  report   : merge -> runs_all.csv, facilities.csv, assignments.csv, tables, figures

Main differences vs. the notebook version (2_modeling.py, step 6)
  * S4 really uses kg (the notebook silently fell back to CBM -> S4 == S3).
  * No notebook globals; every step is a function; nothing depends on cell order.
  * Branch order is taken from BranchMaster and kept by construction (no order trap).
  * Half-open band rule asserted ("each lane in exactly ONE band") + boundary tests.
  * All MILP runs use gap = 0 by default (the 0.5% tolerance of S1-S7 can create
    fake "facility changes"); change with --gap-robust.
  * Heuristic ablation (Greedy-only vs Greedy+Swap), swap counts and the stretch
    runs (heuristic on S1-S7, heuristic on all 536 coordinates) are saved to CSV.
  * Solver / package versions saved to results/environment.json.
"""
import os, sys, json, time, argparse, platform, itertools, math
import numpy as np
import pandas as pd
import scipy
from scipy.sparse import csr_matrix, vstack
from scipy.optimize import milp, LinearConstraint, Bounds

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------
RAW_XLSX   = "Research_Project_Data.xlsx"
CAND_XLSX  = "Candidate_Locations.xlsx"      # optional: only used as a cross-check
PROC_DIR   = "processed"
RES_DIR    = "results"
FIG_DIR    = os.path.join(RES_DIR, "figures")
KS         = list(range(1, 7))
CAND_VER   = "SA4_maxCBM_v1"
CURRENT_DC = "NSW-DC01"
R_EARTH    = 6371.0088
EXPECTED_BASELINE = dict(delivery_cost=947_297.15, storage_cost=446_940.00,
                         handling_cost=747_431.74, total_modeled_cost=2_141_668.89)

FALLBACK_BASE = {"Australian Capital Territory": "New South Wales",
                 "South Australia": "Victoria",
                 "Tasmania": "Victoria",
                 "Northern Territory": "Queensland"}
FALLBACK_S6 = {"Australian Capital Territory": "New South Wales",
               "South Australia": "Western Australia",
               "Tasmania": "Victoria",
               "Northern Territory": "Western Australia"}

# scenario spec: cost scale, state mapping, distance multiplier, objective weight, service weight
SCENARIOS = {
    "S0": dict(desc="Base: SA4 candidates, equal-frequency lane cost, CBM service, great-circle, base mapping",
               scale=1.0, fb="base", dmult=1.0, obj_w=None,  svc_w="cbm", shift=False),
    "S1": dict(desc="All intercepts and slopes +20%",
               scale=1.2, fb="base", dmult=1.0, obj_w=None,  svc_w="cbm", shift=False),
    "S2": dict(desc="All intercepts and slopes -20%",
               scale=0.8, fb="base", dmult=1.0, obj_w=None,  svc_w="cbm", shift=False),
    "S3": dict(desc="Normalized CBM-weighted delivery proxy",
               scale=1.0, fb="base", dmult=1.0, obj_w="cbm", svc_w="cbm", shift=False),
    "S4": dict(desc="kg instead of CBM in weighted proxy and service statistics",
               scale=1.0, fb="base", dmult=1.0, obj_w="kg",  svc_w="kg",  shift=False),
    "S5": dict(desc="QLD and WA demand +20% (CBM-weighted proxy)",
               scale=1.0, fb="base", dmult=1.0, obj_w="cbm", svc_w="cbm", shift=True),
    "S6": dict(desc="Alternative mapping: SA and NT -> Western Australia",
               scale=1.0, fb="s6",   dmult=1.0, obj_w=None,  svc_w="cbm", shift=False),
    "S7": dict(desc="Great-circle distance x1.20 before cost curves",
               scale=1.0, fb="base", dmult=1.2, obj_w=None,  svc_w="cbm", shift=False),
}

EXTENSIONS = {   # extra robustness: neutralise the origin-state cost-curve effect (not part of the 54 mandatory runs)
    "X1": dict(desc="EXT: every candidate uses the NSW curve (curve-neutral)", scale=1.0, fb="allnsw", dmult=1.0, obj_w=None, svc_w="cbm", shift=False),
    "X2": dict(desc="EXT: every candidate uses the Victoria curve (curve-neutral)", scale=1.0, fb="allvic", dmult=1.0, obj_w=None, svc_w="cbm", shift=False),
}
SCENARIOS.update(EXTENSIONS)
CHECKS = []          # (check name, passed, detail) - saved to results/validation_log.csv


def log_check(name, ok, detail=""):
    CHECKS.append(dict(check=name, passed=bool(ok), detail=str(detail)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}")
    return bool(ok)


# ----------------------------------------------------------------------------
# 1. DATA  (raw workbook is only READ; everything is rebuilt in code)
# ----------------------------------------------------------------------------
def haversine_matrix(lat1, lon1, lat2, lon2, stretch=1.0):
    """Great-circle distance (km) between every origin (rows) and destination (cols)."""
    la1 = np.radians(np.asarray(lat1, float))[:, None]; lo1 = np.radians(np.asarray(lon1, float))[:, None]
    la2 = np.radians(np.asarray(lat2, float))[None, :]; lo2 = np.radians(np.asarray(lon2, float))[None, :]
    a = np.sin((la2 - la1) / 2) ** 2 + np.cos(la1) * np.cos(la2) * np.sin((lo2 - lo1) / 2) ** 2
    return 2 * R_EARTH * np.arcsin(np.sqrt(a)) * stretch


def load_inputs(raw=RAW_XLSX, cand_xlsx=CAND_XLSX):
    print("=" * 70 + "\nDATA\n" + "=" * 70)
    idt = {"DestinationRef": str, "ShipToID": str}
    sh = pd.read_excel(raw, sheet_name=None, dtype=idt)
    ob, bm, cc, cur = sh["Outbound"], sh["BranchMaster"], sh["CostCurve"], sh["CurrentScenario"]

    # --- aggregation (branch = DestinationRef; ShipToID is NOT a key) -------------
    agg = ob.groupby("DestinationRef").agg(
        total_cbm=("BranchDeliveryVolumeInCBM", "sum"),
        total_kg=("BranchDeliveryVolumeInKG", "sum"),
        source_row_count=("DestinationRef", "size"),
        distinct_section_count=("Section", "nunique")).reset_index()
    br = bm.merge(agg, on="DestinationRef", how="left", validate="one_to_one")   # keeps BranchMaster order
    br["missing_sa4_flag"] = br["SA4"].isna()
    br["coordinate_flag"] = ~(br["Latitude"].between(-45, -9) & br["Longitude"].between(112, 155))  # True = suspicious
    br["has_exact_duplicate_rows"] = br["DestinationRef"].isin(ob.loc[ob.duplicated(keep=False), "DestinationRef"])

    log_check("635 branches in processed table", len(br) == 635, len(br))
    log_check("DestinationRef unique", br["DestinationRef"].is_unique)
    log_check("No branch lost in join (no NaN demand)", br["total_cbm"].notna().all())
    log_check("Total CBM conserved", np.isclose(br.total_cbm.sum(), ob.BranchDeliveryVolumeInCBM.sum()),
              f"{br.total_cbm.sum():,.3f}")
    log_check("Total kg conserved", np.isclose(br.total_kg.sum(), ob.BranchDeliveryVolumeInKG.sum()),
              f"{br.total_kg.sum():,.2f}")
    log_check("Outbound->master coordinates identical",
              ob[["DestinationRef", "Longitude", "Latitude"]].drop_duplicates()
              .merge(bm[["DestinationRef", "Longitude", "Latitude"]], on="DestinationRef", suffixes=("_o", "_m"))
              .pipe(lambda m: ((m.Longitude_o - m.Longitude_m).abs().max() < 1e-9) and ((m.Latitude_o - m.Latitude_m).abs().max() < 1e-9)))
    log_check("Missing SA4 = 2 (kept as demand nodes)", br.missing_sa4_flag.sum() == 2, int(br.missing_sa4_flag.sum()))
    log_check("Exact duplicate Outbound rows = 3 (flagged, not dropped)", ob.duplicated().sum() == 3, int(ob.duplicated().sum()))
    log_check("All coordinates inside Australia box", not br.coordinate_flag.any(), int(br.coordinate_flag.sum()))
    log_check("Exactly one State per branch / 8 states", br.State.notna().all() and br.State.nunique() == 8)

    # --- current DC ---------------------------------------------------------------
    cur_row = cur[cur["Facility"].astype(str) == CURRENT_DC].iloc[0]
    params = dict(I_BAR=float(cur_row["AverageInventoryInCBM"]), S_RATE=float(cur_row["StorageCostPerCBM (AUD)"]),
                  H_RATE=float(cur_row["HandlingCostPerCBM (AUD)"]), dc_lat=float(cur_row["Latitude"]),
                  dc_lon=float(cur_row["Longitude"]))

    # --- candidate set (SA4 rule) -------------------------------------------------
    valid = br[br["SA4"].notna()]
    rep = valid.loc[valid.groupby("SA4")["total_cbm"].idxmax()]
    cand = pd.concat([
        pd.DataFrame([dict(dc_id=CURRENT_DC, State="New South Wales", Latitude=params["dc_lat"],
                           Longitude=params["dc_lon"], source_branch="CurrentScenario", SA4=None, total_cbm=np.nan)]),
        rep.rename(columns={"DestinationRef": "dc_id"}).assign(source_branch=lambda d: d["dc_id"])
           [["dc_id", "State", "Latitude", "Longitude", "source_branch", "SA4", "total_cbm"]]],
        ignore_index=True)
    dup = cand.duplicated(["Longitude", "Latitude"], keep="first")
    cand = cand[~dup].reset_index(drop=True)
    # order: SA4 representatives first (as in the Midway files), NSW-DC01 last
    cand = pd.concat([cand[cand.dc_id != CURRENT_DC], cand[cand.dc_id == CURRENT_DC]], ignore_index=True)
    log_check("Candidate set = 87 SA4 representatives + NSW-DC01 = 88", len(cand) == 88, len(cand))
    log_check("Candidate coordinates unique", not cand.duplicated(["Longitude", "Latitude"]).any())
    if os.path.exists(cand_xlsx):
        ext = pd.read_excel(cand_xlsx, dtype=str)
        log_check("Candidate set == Candidate_Locations.xlsx (87 reps)",
                  set(ext["DestinationRef"]) == set(cand.dc_id) - {CURRENT_DC})

    curve = {}
    for r in cc.itertuples(index=False):
        curve.setdefault(r.State, []).append((r.Mode, float(r[2]), float(r[3]), float(r[4]), float(r[5])))
    for s in curve:
        curve[s].sort(key=lambda t: t[3])

    return dict(branches=br.set_index("DestinationRef", drop=False), cand=cand.set_index("dc_id", drop=False),
                curve=curve, params=params, outbound=ob)


# ----------------------------------------------------------------------------
# 2. COST MODEL  c_ij = alpha_{s(j),r} + beta_{s(j),r} * d_ij   (origin-state curve, [min,max) bands)
# ----------------------------------------------------------------------------
def build_cost(D, cand_states, curve, fallback, scale=1.0):
    """Returns (C, MODE). Asserts that EVERY lane falls in exactly one band."""
    C = np.zeros(D.shape); MODE = np.empty(D.shape, dtype=object); n_hit = np.zeros(D.shape, int)
    for j, st0 in enumerate(cand_states):
        bands = curve[fallback.get(st0, st0)]
        d = D[:, j]
        for k, (mode, a, b, lo, hi) in enumerate(bands):
            m = (d >= lo) if k == len(bands) - 1 else ((d >= lo) & (d < hi))   # last band open-ended
            C[m, j] = scale * (a + b * d[m]); MODE[m, j] = mode; n_hit[m, j] += 1
    assert (n_hit == 1).all(), "Some lane is in 0 or 2 cost bands"
    return C, MODE


def scalar_lane_cost(d, st, curve, fallback):
    """Independent (loop) implementation used ONLY for validation."""
    bands = curve[fallback.get(st, st)]
    for k, (mode, a, b, lo, hi) in enumerate(bands):
        if (k == len(bands) - 1 and d >= lo) or (lo <= d < hi):
            return a + b * d, mode
    raise ValueError("no band")


# ----------------------------------------------------------------------------
# 3. SHARED EVALUATOR  (one scoring function for MILP and heuristic)
# ----------------------------------------------------------------------------
class SharedEvaluator:
    def __init__(self, cost_df, dist_df, demand, i_bar, s_rate, h_rate, w_svc=None, cbm_handling=None):
        self.C, self.D = cost_df, dist_df
        if not (self.C.index.equals(self.D.index) and self.C.columns.equals(self.D.columns)):
            raise ValueError("cost and distance matrices must share index and columns")
        for nm, M in (("distance", self.D), ("cost", self.C)):
            if not np.isfinite(M.values).all() or (M.values < 0).any():
                raise ValueError(f"{nm} matrix has NaN/Inf/negative values")
        if not self.C.index.is_unique or not self.C.columns.is_unique:
            raise ValueError("duplicate ids")
        self.q = demand.reindex(self.C.index).astype(float)
        self.w_svc = (w_svc if w_svc is not None else self.q).reindex(self.C.index).astype(float)
        self.cbm_handling = (cbm_handling if cbm_handling is not None else self.q).reindex(self.C.index).astype(float)
        self.I_bar, self.s, self.h = float(i_bar), float(s_rate), float(h_rate)
        self.Q = float(self.w_svc.sum())
        if (self.w_svc < 0).any() or not self.Q > 0:
            raise ValueError("bad service weights")
        self.handling_cost = self.h * float(self.cbm_handling.sum())
        self._cols = list(self.C.columns); self._pos = {c: i for i, c in enumerate(self._cols)}

    def storage_cost(self, K):                      # s * I_bar * sqrt(K)
        return self.s * self.I_bar * np.sqrt(K)

    def make_weights(self, w_obj):                  # mean-1 normalised weights
        if w_obj is None:
            return np.ones(len(self.C))
        w = w_obj.reindex(self.C.index)
        if w.isna().any() or (w < 0).any() or w.mean() <= 0:
            raise ValueError("bad objective weights")
        return (w / w.mean()).values

    def evaluate(self, S, K=None, w_obj=None):
        S = list(S); K = len(S) if K is None else K
        if len(S) != K or len(set(S)) != K:
            raise ValueError(f"need {K} distinct DCs, got {S}")
        if set(S) - set(self._pos):
            raise ValueError("open DC not in candidate set")
        S_ord = [c for c in self._cols if c in set(S)]            # deterministic tie-break
        sub = self.C[S_ord]
        assign = sub.idxmin(axis=1)
        assert assign.index.is_unique and len(assign) == len(self.C) and set(assign.unique()) <= set(S)
        lane = sub.min(axis=1)
        wn = self.make_weights(w_obj)
        deliv = float(lane.sum()); deliv_w = float((lane.values * wn).sum())
        deliv_obj = deliv if w_obj is None else deliv_w
        stor, hand = self.storage_cost(K), self.handling_cost
        total = deliv_obj + stor + hand
        dpos = self.D.columns.get_indexer(assign.values)
        dist = pd.Series(self.D.values[np.arange(len(assign)), dpos], index=assign.index)
        w = self.w_svc
        mean_km = float((w * dist).sum() / self.Q)
        order = dist.sort_values(kind="stable").index
        cum = (w.loc[order].cumsum() / self.Q).values
        p95 = float(dist.loc[order].iloc[int(np.argmax(cum >= 0.95 - 1e-12))])
        c250 = float(w[dist <= 250].sum() / self.Q); c500 = float(w[dist <= 500].sum() / self.Q)
        mx = float(dist.max())
        assert np.isclose(total, deliv_obj + stor + hand)
        assert 0 <= c250 <= c500 <= 1 + 1e-12 and p95 <= mx + 1e-9
        return dict(k=K, delivery_cost=deliv, delivery_cost_weighted=deliv_w, delivery_objective=deliv_obj,
                    storage_cost=stor, handling_cost=hand, total_modeled_cost=total,
                    weighted_mean_km=mean_km, weighted_p95_km=p95, coverage_250=c250, coverage_500=c500,
                    max_distance_km=mx), assign


# ----------------------------------------------------------------------------
# 4. SOLVERS
# ----------------------------------------------------------------------------
def apply_weights(cost_df, w):
    C = cost_df.values.astype(float)
    if w is None:
        return C
    w = w.reindex(cost_df.index)
    if w.isna().any() or w.mean() <= 0:
        raise ValueError("bad weights")
    return C * (w / w.mean()).values[:, None]


class ExactMILPSolver:
    """min sum c_ij x_ij ; sum_j x_ij=1 ; x_ij<=y_j ; sum_j y_j=K ; binary   (SciPy -> HiGHS)."""
    def __init__(self, time_limit=900, mip_gap=0.0):
        self.time_limit, self.mip_gap, self._cache = time_limit, mip_gap, {}

    def _build(self, I, J):
        if (I, J) in self._cache:
            return self._cache[(I, J)]
        nx = I * J; n = nx + J
        A_assign = csr_matrix((np.ones(nx), (np.repeat(np.arange(I), J), np.arange(nx))), shape=(I, n))
        A_card = csr_matrix((np.ones(J), (np.zeros(J, int), nx + np.arange(J))), shape=(1, n))
        A_eq = vstack([A_assign, A_card]).tocsr()
        rows = np.repeat(np.arange(nx), 2); cols = np.empty(2 * nx, int); vals = np.empty(2 * nx)
        cols[0::2] = np.arange(nx); vals[0::2] = 1.0
        cols[1::2] = nx + np.tile(np.arange(J), I); vals[1::2] = -1.0
        A_link = csr_matrix((vals, (rows, cols)), shape=(nx, n))
        self._cache[(I, J)] = (A_eq, A_link)
        return A_eq, A_link

    def solve(self, cost_df, K, weights=None):
        C = apply_weights(cost_df, weights); I, J = C.shape
        if not 1 <= K <= J:
            raise ValueError("bad K")
        t_b = time.perf_counter()
        A_eq, A_link = self._build(I, J)
        b_eq = np.append(np.ones(I), K)
        c_obj = np.concatenate([C.ravel(), np.zeros(J)])
        build_s = time.perf_counter() - t_b
        t0 = time.perf_counter()
        res = milp(c=c_obj, constraints=[LinearConstraint(A_eq, b_eq, b_eq), LinearConstraint(A_link, -np.inf, 0)],
                   integrality=np.ones(I * J + J), bounds=Bounds(0, 1),
                   options={"time_limit": float(self.time_limit), "mip_rel_gap": float(self.mip_gap), "disp": False})
        runtime = time.perf_counter() - t0
        if res.x is None:
            raise RuntimeError(f"MILP K={K}: no feasible solution ({res.message})")
        ids = list(cost_df.columns)
        S = [ids[j] for j in np.where(res.x[I * J:] > 0.5)[0]]
        gap = getattr(res, "mip_gap", None); bound = getattr(res, "mip_dual_bound", None)
        gap = float(gap) if gap is not None and np.isfinite(gap) else np.nan
        bound = float(bound) if bound is not None and np.isfinite(bound) else np.nan
        if res.status == 0 and (np.isnan(gap) or gap <= 1e-9):
            status = "Optimal"
        elif res.status == 0:
            status = "Optimal within gap tolerance"
        else:
            status = "Time limit (feasible)"
        return dict(S=S, objective=float(res.fun), status=status, best_bound=bound, solver_gap=gap,
                    runtime=runtime, build_seconds=build_s, n_binary=I * J + J,
                    n_constraints=I + I * J + 1, solver="SciPy milp / HiGHS", mip_gap_limit=self.mip_gap,
                    time_limit=self.time_limit)


class HeuristicSolver:
    """Stage 1 Greedy-Add, Stage 2 best-improvement One-Swap (same C matrix as MILP)."""
    def __init__(self, max_iter=10_000, tol=1e-9):
        self.max_iter, self.tol = max_iter, tol

    def solve(self, cost_df, K, weights=None):
        C = apply_weights(cost_df, weights); I, J = C.shape
        if not 1 <= K <= J:
            raise ValueError("bad K")
        ids = np.array(cost_df.columns)
        t0 = time.perf_counter()
        S, cur = [], np.full(I, np.inf)
        for _ in range(K):                                                   # Greedy-Add
            closed = np.setdiff1d(np.arange(J), S)
            Z = np.minimum(cur[:, None], C[:, closed]).sum(axis=0)
            j = int(closed[np.argmin(Z)]); S.append(j); cur = np.minimum(cur, C[:, j])
        greedy_obj, greedy_S = float(cur.sum()), ids[S].tolist()
        obj, it = greedy_obj, 0
        while it < self.max_iter:                                            # One-Swap
            closed = np.setdiff1d(np.arange(J), S)
            if closed.size == 0:
                break
            best_move, best_z = None, obj - self.tol * max(1.0, abs(obj))
            for pos in range(len(S)):
                rest = S[:pos] + S[pos + 1:]
                base = C[:, rest].min(axis=1) if rest else np.full(I, np.inf)
                Z = np.minimum(base[:, None], C[:, closed]).sum(axis=0)
                k = int(np.argmin(Z))
                if Z[k] < best_z:
                    best_z, best_move = float(Z[k]), (pos, int(closed[k]))
            if best_move is None:
                break
            S[best_move[0]] = best_move[1]; obj = best_z; it += 1
        return dict(S=ids[S].tolist(), objective=float(obj), greedy_objective=greedy_obj, greedy_S=greedy_S,
                    swap_iterations=it, runtime=time.perf_counter() - t0, status="Heuristic",
                    best_bound=np.nan, solver_gap=np.nan, solver="Greedy-Add + One-Swap",
                    mip_gap_limit=np.nan, time_limit=np.nan, build_seconds=0.0)


def brute_force(M, K):
    best, bS = np.inf, None
    for sub in itertools.combinations(M.columns, K):
        z = M[list(sub)].min(axis=1).sum()
        if z < best:
            best, bS = z, list(sub)
    return bS, float(best)


# ----------------------------------------------------------------------------
# 5. VALIDATION (before any experiment)
# ----------------------------------------------------------------------------
def run_validation(inp):
    print("\n" + "=" * 70 + "\nVALIDATION\n" + "=" * 70)
    br, cand, curve, P = inp["branches"], inp["cand"], inp["curve"], inp["params"]
    D = haversine_matrix(br.Latitude, br.Longitude, cand.Latitude, cand.Longitude)
    C, MODE = build_cost(D, cand.State.values, curve, FALLBACK_BASE)
    log_check("All distances finite and >= 0", np.isfinite(D).all() and (D >= 0).all(), f"max={D.max():,.1f} km")
    log_check("Each lane in exactly one cost band (base)", True, "assert inside build_cost")

    # boundary rule: d == Max of band 1 belongs to band 2
    st = ["New South Wales", "Victoria", "Queensland", "Western Australia"]
    for s, edge, exp_lo, exp_hi in [("New South Wales", 55, "FTL", "LTL"), ("Victoria", 70, "FTL", "LTL"),
                                    ("Queensland", 100, "FTL", "LTL"), ("Western Australia", 55, "FTL", "LTL")]:
        _, m = build_cost(np.array([[edge - 1e-6], [edge], [edge + 1e-6]]), [s], curve, {})
        log_check(f"Boundary {s}: d={edge} -> {exp_hi}", (m[0, 0], m[1, 0], m[2, 0]) == (exp_lo, exp_hi, exp_hi),
                  f"{m[:, 0].tolist()}")

    # Sydney-Melbourne sanity check of haversine
    syd_mel = haversine_matrix([-33.8688], [151.2093], [-37.8136], [144.9631])[0, 0]
    log_check("Haversine Sydney-Melbourne ~713 km", abs(syd_mel - 713) < 5, f"{syd_mel:.1f} km")

    # independent (loop) baseline reproduction
    tot = 0.0
    for r in br.itertuples():
        d = float(haversine_matrix([r.Latitude], [r.Longitude], [P["dc_lat"]], [P["dc_lon"]])[0, 0])
        tot += scalar_lane_cost(d, "New South Wales", curve, {})[0]
    mat = float(C[:, list(cand.index).index(CURRENT_DC)].sum())
    log_check("Baseline delivery: loop == matrix", abs(tot - mat) < 0.01, f"loop={tot:,.2f} matrix={mat:,.2f}")
    log_check("Baseline delivery == 947,297.15 (EDA)", abs(mat - EXPECTED_BASELINE["delivery_cost"]) < 0.01)

    cost_df = pd.DataFrame(C, index=br.index, columns=cand.index)
    dist_df = pd.DataFrame(D, index=br.index, columns=cand.index)
    ev = SharedEvaluator(cost_df, dist_df, br.total_cbm, P["I_BAR"], P["S_RATE"], P["H_RATE"])
    m1, _ = ev.evaluate([CURRENT_DC])
    for k, v in EXPECTED_BASELINE.items():
        log_check(f"Baseline {k}", abs(m1[k] - v) < 0.01, f"{m1[k]:,.2f}")
    for K, exp in {1: 446940.00, 2: 632068.61, 3: 774122.79, 4: 893880.00, 5: 999388.22, 6: 1094774.95}.items():
        log_check(f"Storage K={K}", abs(ev.storage_cost(K) - exp) < 1, f"{ev.storage_cost(K):,.2f}")

    # small instance: brute force vs MILP vs heuristic
    sub = cost_df.iloc[:12, :7]; ms = ExactMILPSolver(time_limit=60); hs = HeuristicSolver()
    for K in (1, 2, 3):
        _, zbf = brute_force(sub, K)
        zm = ms.solve(sub, K)["objective"]; zh = hs.solve(sub, K)["objective"]
        log_check(f"Small 12x7 K={K}: MILP == brute force", np.isclose(zm, zbf), f"{zm:,.2f}")
        log_check(f"Small 12x7 K={K}: heuristic >= optimum", zh >= zbf - 1e-6, f"gap={100*(zh-zbf)/zbf:.3f}%")
    # K=1 closed form on full instance
    z1 = float(cost_df.sum().min())
    log_check("K=1 closed form == MILP == heuristic",
              np.isclose(ms.solve(cost_df, 1)["objective"], z1) and np.isclose(hs.solve(cost_df, 1)["objective"], z1),
              f"{z1:,.2f}")
    return cost_df, dist_df


# ----------------------------------------------------------------------------
# 6. SCENARIO RUNNER
# ----------------------------------------------------------------------------
def scenario_inputs(sid, inp, D0):
    spec = SCENARIOS[sid]; br, cand, curve = inp["branches"], inp["cand"], inp["curve"]
    D = D0 * spec["dmult"]
    fb = {"base": FALLBACK_BASE, "s6": FALLBACK_S6,
          "allnsw": {k: "New South Wales" for k in ("New South Wales", "Victoria", "Queensland", "Western Australia", *FALLBACK_BASE)},
          "allvic": {k: "Victoria" for k in ("New South Wales", "Victoria", "Queensland", "Western Australia", *FALLBACK_BASE)}}[spec["fb"]]
    C, _ = build_cost(D, cand.State.values, curve, fb, spec["scale"])
    cost_df = pd.DataFrame(C, index=br.index, columns=cand.index)
    dist_df = pd.DataFrame(D, index=br.index, columns=cand.index)
    q_cbm, q_kg = br.total_cbm.copy(), br.total_kg.copy()
    d_cbm = q_cbm.copy()
    if spec["shift"]:
        d_cbm[br.State.isin(["Queensland", "Western Australia"])] *= 1.20
    svc = {"cbm": d_cbm, "kg": q_kg}[spec["svc_w"]]
    obj = None if spec["obj_w"] is None else {"cbm": d_cbm, "kg": q_kg}[spec["obj_w"]]
    return cost_df, dist_df, svc, obj, q_cbm


def run_scenario(sid, inp, D0, methods=("milp", "heuristic"), gap=0.0, time_limit=900, run_type="mandatory"):
    P = inp["params"]
    cost_df, dist_df, svc, w_obj, q_cbm = scenario_inputs(sid, inp, D0)
    ev = SharedEvaluator(cost_df, dist_df, q_cbm, P["I_BAR"], P["S_RATE"], P["H_RATE"], w_svc=svc, cbm_handling=q_cbm)
    objective_type = "normalized weighted proxy" if w_obj is not None else "equal-frequency lane-cost proxy"
    milp_s, heur_s = ExactMILPSolver(time_limit, gap), HeuristicSolver()
    print(f"\n{'=' * 70}\nSCENARIO {sid}: {SCENARIOS[sid]['desc']}  [{objective_type}] methods={methods}\n{'=' * 70}")
    rows, assigns = [], []
    for method in methods:
        for K in KS:
            res = (milp_s if method == "milp" else heur_s).solve(cost_df, K, weights=w_obj)
            m, a = ev.evaluate(res["S"], K, w_obj)
            # shared-evaluator consistency: solver objective == evaluator objective
            assert np.isclose(res["objective"], m["delivery_objective"], rtol=1e-7), \
                f"{sid}/{method}/K{K}: solver obj {res['objective']} != evaluator {m['delivery_objective']}"
            rid = f"{sid}_{method}_K{K}"
            rows.append(dict(run_id=rid, scenario_id=sid, method=method, k=K, run_type=run_type,
                             candidate_set_version=CAND_VER, objective_type=objective_type,
                             delivery_cost=m["delivery_cost"], delivery_cost_weighted=m["delivery_cost_weighted"],
                             delivery_objective=m["delivery_objective"], storage_cost=m["storage_cost"],
                             handling_cost=m["handling_cost"], total_modeled_cost=m["total_modeled_cost"],
                             weighted_mean_km=m["weighted_mean_km"], weighted_p95_km=m["weighted_p95_km"],
                             coverage_250=m["coverage_250"], coverage_500=m["coverage_500"],
                             max_distance_km=m["max_distance_km"], runtime_seconds=res["runtime"],
                             build_seconds=res["build_seconds"], solver_status=res["status"],
                             best_bound=res["best_bound"], solver_gap=res["solver_gap"],
                             mip_gap_limit=res["mip_gap_limit"], time_limit=res["time_limit"],
                             greedy_objective=res.get("greedy_objective", np.nan),
                             swap_iterations=res.get("swap_iterations", np.nan),
                             heuristic_gap_pct=np.nan, facility_ids=";".join(res["S"]), solver=res["solver"],
                             seed="deterministic"))
            assigns += [dict(run_id=rid, scenario_id=sid, method=method, k=K, branch_id=i, dc_id=j) for i, j in a.items()]
            print(f"  {method:9s} K={K}: deliv={m['delivery_cost']:>10,.0f} stor={m['storage_cost']:>9,.0f} "
                  f"TC={m['total_modeled_cost']:>11,.0f} mean={m['weighted_mean_km']:>6.0f}km p95={m['weighted_p95_km']:>6.0f}km "
                  f"({res['runtime']:.2f}s, {res['status']})")
    df = pd.DataFrame(rows)
    if {"milp", "heuristic"} <= set(methods):                 # heuristic gap only vs PROVEN optimal MILP
        for K in KS:
            mrow = df[(df.method == "milp") & (df.k == K)].iloc[0]
            hmask = (df.method == "heuristic") & (df.k == K)
            if mrow.solver_status == "Optimal":
                zh = df.loc[hmask, "delivery_objective"].iloc[0]
                assert zh >= mrow.delivery_objective - 1e-6, "heuristic better than proven optimum => bug"
                df.loc[hmask, "heuristic_gap_pct"] = 100 * (zh - mrow.delivery_objective) / mrow.delivery_objective
    os.makedirs(RES_DIR, exist_ok=True)
    tag = sid if run_type == "mandatory" else f"{sid}_{run_type}"
    df.to_csv(f"{RES_DIR}/runs_{tag}.csv", index=False)
    pd.DataFrame(assigns).to_csv(f"{RES_DIR}/assign_{tag}.csv", index=False)
    return df


def run_baseline_by_scenario(inp, D0):
    """Current network (NSW-DC01, K=1) evaluated under every scenario's own cost matrix."""
    P, rows = inp["params"], []
    for sid in SCENARIOS:
        cost_df, dist_df, svc, w_obj, q_cbm = scenario_inputs(sid, inp, D0)
        ev = SharedEvaluator(cost_df, dist_df, q_cbm, P["I_BAR"], P["S_RATE"], P["H_RATE"], w_svc=svc, cbm_handling=q_cbm)
        m, _ = ev.evaluate([CURRENT_DC], 1, w_obj)
        rows.append(dict(scenario_id=sid, **m))
    pd.DataFrame(rows).to_csv(f"{RES_DIR}/baseline_current_network.csv", index=False)


def run_stretch_fullcand(inp, gap_ref=None):
    """Stretch: heuristic on ALL unique branch coordinates (candidate-reduction loss), S0 only."""
    br, curve, P = inp["branches"], inp["curve"], inp["params"]
    u = br.drop_duplicates(["Longitude", "Latitude"]).copy()
    cand = pd.concat([pd.DataFrame([dict(dc_id=CURRENT_DC, State="New South Wales", Latitude=P["dc_lat"], Longitude=P["dc_lon"])]),
                      u.rename(columns={"DestinationRef": "dc_id"})[["dc_id", "State", "Latitude", "Longitude"]]],
                     ignore_index=True).drop_duplicates(["Longitude", "Latitude"]).set_index("dc_id", drop=False)
    D = haversine_matrix(br.Latitude, br.Longitude, cand.Latitude, cand.Longitude)
    C, _ = build_cost(D, cand.State.values, curve, FALLBACK_BASE)
    cost_df = pd.DataFrame(C, index=br.index, columns=cand.index)
    rows = []
    for K in KS:
        r = HeuristicSolver().solve(cost_df, K)
        rows.append(dict(k=K, n_candidates=cand.shape[0], heuristic_objective_allcoords=r["objective"],
                         swaps=r["swap_iterations"], runtime_seconds=r["runtime"], facility_ids=";".join(r["S"])))
    out = pd.DataFrame(rows)
    ref = pd.read_csv(f"{RES_DIR}/runs_S0.csv"); ref = ref[ref.method == "milp"].set_index("k")["delivery_cost"]
    out["milp_reduced_objective"] = out.k.map(ref)
    out["improvement_vs_reduced_pct"] = 100 * (out.milp_reduced_objective - out.heuristic_objective_allcoords) / out.milp_reduced_objective
    out.to_csv(f"{RES_DIR}/stretch_fullcand_heuristic_S0.csv", index=False)
    print(out[["k", "n_candidates", "heuristic_objective_allcoords", "milp_reduced_objective", "improvement_vs_reduced_pct"]].round(3).to_string(index=False))
    return out


def save_environment():
    try:
        import highspy
        hv = getattr(highspy, "__version__", "highspy installed")
    except Exception:
        hv = f"HiGHS bundled inside SciPy {scipy.__version__}"
    env = dict(python=platform.python_version(), platform=platform.platform(), numpy=np.__version__,
               pandas=pd.__version__, scipy=scipy.__version__, highs=hv,
               cpu_count=os.cpu_count(), run_date=pd.Timestamp.now().isoformat(timespec="seconds"))
    os.makedirs(RES_DIR, exist_ok=True)
    json.dump(env, open(f"{RES_DIR}/environment.json", "w"), indent=2)
    return env


# ----------------------------------------------------------------------------
# 7. MERGE + TABLES  (everything below reads ONLY from saved result files)
# ----------------------------------------------------------------------------
def merge_results(inp):
    import glob
    runs = pd.concat([pd.read_csv(f) for f in sorted(glob.glob(f"{RES_DIR}/runs_S?.csv")) +
                      sorted(glob.glob(f"{RES_DIR}/runs_S?_stretch.csv"))], ignore_index=True)
    # heuristic gap for stretch runs (vs proven-optimal MILP of the same scenario and K)
    m = runs[(runs.method == "milp")].set_index(["scenario_id", "k"])
    for i, r in runs[(runs.method == "heuristic") & runs.heuristic_gap_pct.isna()].iterrows():
        z = m.loc[(r.scenario_id, r.k)]
        if z.solver_status == "Optimal":
            runs.loc[i, "heuristic_gap_pct"] = 100 * (r.delivery_objective - z.delivery_objective) / z.delivery_objective
    mand = runs[runs.run_type == "mandatory"]
    assert len(mand) == 54 and mand.groupby("scenario_id").size().to_dict() == {"S0": 12, **{f"S{i}": 6 for i in range(1, 8)}}
    runs.to_csv(f"{RES_DIR}/runs_all_with_stretch.csv", index=False)
    mand.to_csv(f"{RES_DIR}/runs_all.csv", index=False)
    runs[runs.run_type == "stretch"].to_csv(f"{RES_DIR}/heuristic_stretch_S1_S7.csv", index=False)
    s0h = runs[(runs.scenario_id == "S0") & (runs.method == "heuristic")].set_index("k")
    s0m = runs[(runs.scenario_id == "S0") & (runs.method == "milp")].set_index("k")
    abl = pd.DataFrame(dict(milp_optimal=s0m.delivery_objective, greedy_only=s0h.greedy_objective,
                            greedy_plus_swap=s0h.delivery_objective, swaps_accepted=s0h.swap_iterations))
    abl["greedy_only_gap_pct"] = 100 * (abl.greedy_only - abl.milp_optimal) / abl.milp_optimal
    abl["greedy_plus_swap_gap_pct"] = 100 * (abl.greedy_plus_swap - abl.milp_optimal) / abl.milp_optimal
    abl.round(6).to_csv(f"{RES_DIR}/heuristic_ablation_S0.csv")

    ass = pd.concat([pd.read_csv(f) for f in sorted(glob.glob(f"{RES_DIR}/assign_S?.csv")) +
                     sorted(glob.glob(f"{RES_DIR}/assign_S?_stretch.csv"))], ignore_index=True)
    ass.to_csv(f"{RES_DIR}/assignments.csv", index=False)
    cand = inp["cand"]; fac = []
    for _, r in runs.iterrows():
        for dc in r.facility_ids.split(";"):
            fac.append(dict(run_id=r.run_id, scenario_id=r.scenario_id, method=r.method, k=r.k, run_type=r.run_type, dc_id=dc,
                            state=cand.loc[dc, "State"], latitude=cand.loc[dc, "Latitude"], longitude=cand.loc[dc, "Longitude"],
                            source_branch=cand.loc[dc, "source_branch"]))
    pd.DataFrame(fac).to_csv(f"{RES_DIR}/facilities.csv", index=False)

    # run-level validation on the saved file
    log_check("54 mandatory runs (12 + 7x6)", len(mand) == 54)
    log_check("All MILP runs proven Optimal (gap 0)", (runs[runs.method == "milp"].solver_status == "Optimal").all())
    g = runs[runs.method == "heuristic"].heuristic_gap_pct
    log_check("Heuristic never better than MILP (gap >= 0)", (g.dropna() >= -1e-9).all(), f"min gap={g.min():.4f}%")
    comp = runs.delivery_objective + runs.storage_cost + runs.handling_cost - runs.total_modeled_cost
    log_check("Components reconcile to total in every run", comp.abs().max() < 1e-6, f"max diff={comp.abs().max():.2e}")
    log_check("Coverage_250 <= Coverage_500 <= 1; P95 <= max", ((runs.coverage_250 <= runs.coverage_500 + 1e-12) &
              (runs.coverage_500 <= 1 + 1e-12) & (runs.weighted_p95_km <= runs.max_distance_km + 1e-9)).all())
    cnt = ass.groupby("run_id").branch_id.agg(["count", "nunique"])
    log_check("Every branch assigned exactly once in every run", ((cnt["count"] == 635) & (cnt["nunique"] == 635)).all())
    fk = pd.DataFrame(fac).groupby("run_id").size()
    kk = runs.set_index("run_id").k
    log_check("Exactly K facilities open in every run", (fk.reindex(kk.index) == kk).all())
    sa = ass.merge(pd.DataFrame(fac)[["run_id", "dc_id"]], on=["run_id", "dc_id"], how="left", indicator=True)
    log_check("No branch assigned to a closed facility", (sa["_merge"] == "both").all())
    log_check("Facility ids map back to source locations", pd.DataFrame(fac).source_branch.notna().all())
    log_check("S3 != S4 (kg really used)", not np.allclose(
        mand[(mand.scenario_id == "S3") & (mand.method == "milp")].weighted_mean_km.values,
        mand[(mand.scenario_id == "S4") & (mand.method == "milp")].weighted_mean_km.values))
    return runs


def jaccard(a, b):
    a, b = set(a.split(";")), set(b.split(";"))
    return len(a & b) / len(a | b)


def make_tables(runs, inp):
    mand = runs[runs.run_type == "mandatory"]
    milp_r = mand[mand.method == "milp"].copy()
    base = pd.read_csv(f"{RES_DIR}/baseline_current_network.csv").set_index("scenario_id")
    cand = inp["cand"]
    label = lambda f: f"{cand.loc[f, 'dc_id']}"  # id kept; names added for report below

    # --- Table A: S0 method comparison (RQ2) --------------------------------------
    s0m = milp_r[milp_r.scenario_id == "S0"].set_index("k"); s0h = mand[(mand.scenario_id == "S0") & (mand.method == "heuristic")].set_index("k")
    A = pd.DataFrame(dict(
        milp_objective=s0m.delivery_cost, heuristic_objective=s0h.delivery_cost, gap_pct=s0h.heuristic_gap_pct,
        greedy_only_objective=s0h.greedy_objective,
        greedy_only_gap_pct=100 * (s0h.greedy_objective - s0m.delivery_cost) / s0m.delivery_cost,
        swaps=s0h.swap_iterations, same_facility_set=[set(s0m.loc[k, "facility_ids"].split(";")) == set(s0h.loc[k, "facility_ids"].split(";")) for k in s0m.index],
        jaccard=[jaccard(s0m.loc[k, "facility_ids"], s0h.loc[k, "facility_ids"]) for k in s0m.index],
        milp_runtime_s=s0m.runtime_seconds, heur_runtime_s=s0h.runtime_seconds,
        speedup_x=s0m.runtime_seconds / s0h.runtime_seconds,
        milp_status=s0m.solver_status, milp_mean_km=s0m.weighted_mean_km, heur_mean_km=s0h.weighted_mean_km,
        milp_p95_km=s0m.weighted_p95_km, heur_p95_km=s0h.weighted_p95_km))
    A.round(6).to_csv(f"{RES_DIR}/table_S0_method_comparison.csv")

    # --- Table B: S0 cost decomposition + service (RQ1) ------------------------------
    B = s0m[["delivery_cost", "storage_cost", "handling_cost", "total_modeled_cost", "weighted_mean_km",
             "weighted_p95_km", "coverage_250", "coverage_500", "max_distance_km", "facility_ids"]].copy()
    b0 = base.loc["S0"]
    B.loc[0] = [b0.delivery_cost, b0.storage_cost, b0.handling_cost, b0.total_modeled_cost, b0.weighted_mean_km,
                b0.weighted_p95_km, b0.coverage_250, b0.coverage_500, b0.max_distance_km, CURRENT_DC]
    B = B.sort_index(); B.index.name = "k (0 = current NSW-DC01)"
    B["delta_total_vs_current_pct"] = 100 * (B.total_modeled_cost - b0.total_modeled_cost) / b0.total_modeled_cost
    B["delta_total_vs_K1opt_pct"] = 100 * (B.total_modeled_cost - B.loc[1, "total_modeled_cost"]) / B.loc[1, "total_modeled_cost"]
    B["marginal_delivery_saving"] = -B.delivery_cost.diff(); B["marginal_storage_increase"] = B.storage_cost.diff()
    B.round(4).to_csv(f"{RES_DIR}/table_S0_cost_service_by_K.csv")

    # --- Table C: K* by scenario + stability ----------------------------------------
    rows = []
    for sid, g in milp_r.groupby("scenario_id"):
        g = g.sort_values("total_modeled_cost"); b = g.iloc[0]; sec = g.iloc[1]
        bs = base.loc[sid]
        rows.append(dict(scenario_id=sid, k_star=int(b.k), total_at_kstar=b.total_modeled_cost,
                         second_best_k=int(sec.k), margin_to_second_pct=100 * (sec.total_modeled_cost - b.total_modeled_cost) / b.total_modeled_cost,
                         current_network_total=bs.total_modeled_cost,
                         saving_vs_current_pct=100 * (bs.total_modeled_cost - b.total_modeled_cost) / bs.total_modeled_cost,
                         facility_at_kstar=b.facility_ids,
                         mean_km_at_kstar=b.weighted_mean_km, p95_km_at_kstar=b.weighted_p95_km,
                         current_mean_km=bs.weighted_mean_km, current_p95_km=bs.weighted_p95_km,
                         k3_total=g[g.k == 3].total_modeled_cost.iloc[0], k3_p95_km=g[g.k == 3].weighted_p95_km.iloc[0],
                         k3_extra_cost_vs_kstar_pct=100 * (g[g.k == 3].total_modeled_cost.iloc[0] - b.total_modeled_cost) / b.total_modeled_cost))
    C = pd.DataFrame(rows).set_index("scenario_id"); C.round(4).to_csv(f"{RES_DIR}/table_kstar_by_scenario.csv")

    # --- Table D: facility-set stability vs S0 (MILP) --------------------------------
    s0f = milp_r[milp_r.scenario_id == "S0"].set_index("k").facility_ids
    D = milp_r.assign(jaccard_vs_S0=lambda d: [jaccard(r.facility_ids, s0f[r.k]) for r in d.itertuples()],
                      same_set_as_S0=lambda d: [set(r.facility_ids.split(";")) == set(s0f[r.k].split(";")) for r in d.itertuples()])
    Dp = D.pivot(index="scenario_id", columns="k", values="jaccard_vs_S0"); Dp.round(3).to_csv(f"{RES_DIR}/table_stability_jaccard_vs_S0.csv")
    D.pivot(index="scenario_id", columns="k", values="same_set_as_S0").to_csv(f"{RES_DIR}/table_stability_sameset_vs_S0.csv")
    # relative total cost vs scenario's own minimum: shows how flat/steep TC(K) is
    T = milp_r.pivot(index="scenario_id", columns="k", values="total_modeled_cost")
    (100 * (T.div(T.min(axis=1), axis=0) - 1)).round(3).to_csv(f"{RES_DIR}/table_TC_excess_over_min_pct.csv")
    T.round(2).to_csv(f"{RES_DIR}/table_TC_by_scenario_K.csv")
    # facility frequency across scenarios (K=3 and K*)
    ff = (pd.read_csv(f"{RES_DIR}/facilities.csv").query("method=='milp' and run_type=='mandatory'")
          .groupby(["k", "dc_id", "state"]).scenario_id.nunique().rename("n_scenarios_selected").reset_index()
          .assign(source_branch=lambda d: d.dc_id.map(cand.source_branch)))
    sub = inp["branches"].set_index("DestinationRef")
    ff["suburb"] = ff.dc_id.map(lambda x: sub.loc[x, "Suburb"] if x in sub.index else "current DC")
    ff.sort_values(["k", "n_scenarios_selected"], ascending=[True, False]).to_csv(f"{RES_DIR}/table_facility_frequency.csv", index=False)

    # --- Table E: frontier (S0 MILP) -----------------------------------------------
    F = B.loc[1:, ["total_modeled_cost", "weighted_mean_km", "weighted_p95_km"]].copy()
    F["non_dominated_mean"] = [not ((F.total_modeled_cost <= r.total_modeled_cost) & (F.weighted_mean_km <= r.weighted_mean_km) &
                                   ((F.total_modeled_cost < r.total_modeled_cost) | (F.weighted_mean_km < r.weighted_mean_km))).any()
                               for r in F.itertuples()]
    F.round(3).to_csv(f"{RES_DIR}/table_S0_frontier.csv")

    # --- Table F: runtime summary -----------------------------------------------------
    rt = mand.groupby(["method"]).runtime_seconds.agg(["count", "sum", "mean", "max"]).round(3); rt.to_csv(f"{RES_DIR}/table_runtime_summary.csv")
    st = runs[(runs.run_type == "stretch")]
    S = st.groupby("scenario_id").agg(max_gap_pct=("heuristic_gap_pct", "max"), mean_gap_pct=("heuristic_gap_pct", "mean"),
                                      max_swaps=("swap_iterations", "max")).round(6)
    S.to_csv(f"{RES_DIR}/table_heuristic_gap_S1_S7.csv")
    return dict(A=A, B=B, C=C, D=Dp, S=S, T=T)


# ----------------------------------------------------------------------------
# 8. FIGURES  (read from saved CSV only)
# ----------------------------------------------------------------------------
AUS_OUTLINE = [(115.0, -34.4), (121.9, -33.9), (129.0, -31.7), (133.6, -32.1), (135.9, -34.7), (138.0, -35.5), (140.0, -37.8),
               (143.5, -38.8), (146.4, -39.1), (149.9, -37.5), (151.3, -33.9), (153.1, -30.3), (153.2, -25.2), (151.3, -23.8),
               (149.2, -21.1), (146.8, -19.2), (145.8, -16.9), (142.5, -10.7), (141.7, -15.0), (140.8, -17.5), (135.8, -14.7),
               (136.0, -12.2), (130.8, -12.4), (128.0, -15.0), (122.2, -18.0), (118.6, -20.3), (114.1, -21.8), (113.4, -25.8),
               (114.6, -28.8), (115.7, -32.0)]
TAS_OUTLINE = [(144.7, -40.7), (148.3, -40.9), (148.3, -42.2), (147.0, -43.6), (145.9, -43.4), (144.7, -41.2)]


def _outline(ax):
    for poly in (AUS_OUTLINE, TAS_OUTLINE):
        xs, ys = zip(*(poly + [poly[0]])); ax.plot(xs, ys, color="#999999", lw=0.8, zorder=0)
    ax.set_xlim(112, 155); ax.set_ylim(-45, -9); ax.set_aspect(1.15)
    ax.set_xlabel("Longitude (deg)"); ax.set_ylabel("Latitude (deg)")


def make_figures(inp):
    import matplotlib; matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    os.makedirs(FIG_DIR, exist_ok=True)
    runs = pd.read_csv(f"{RES_DIR}/runs_all.csv"); fac = pd.read_csv(f"{RES_DIR}/facilities.csv")
    ass = pd.read_csv(f"{RES_DIR}/assignments.csv"); br = pd.read_csv(f"{PROC_DIR}/branch_demand.csv", dtype={"DestinationRef": str})
    base = pd.read_csv(f"{RES_DIR}/baseline_current_network.csv").set_index("scenario_id")
    P = inp["params"]; s0 = runs[(runs.scenario_id == "S0") & (runs.method == "milp")].set_index("k")
    plt.rcParams.update({"font.size": 9, "axes.grid": True, "grid.alpha": 0.3})

    # F1 demand map + concentration -------------------------------------------------
    fig, ax = plt.subplots(1, 3, figsize=(17, 5.2), gridspec_kw={"width_ratios": [1.5, 1, 1]})
    _outline(ax[0]); states = sorted(br.State.unique()); cm = plt.get_cmap("tab10")
    for i, s in enumerate(states):
        g = br[br.State == s]
        ax[0].scatter(g.Longitude, g.Latitude, s=g.total_cbm / 3 + 4, color=cm(i), alpha=0.65, label=s, edgecolor="k", lw=0.2)
    ax[0].scatter(P["dc_lon"], P["dc_lat"], marker="*", s=260, color="k", label="Current DC NSW-DC01", zorder=5)
    ax[0].set_title("Demand map (marker size = branch CBM; outline schematic)"); ax[0].legend(fontsize=6.5, loc="lower left")
    st = br.groupby("State").total_cbm.sum().sort_values(); ax[1].barh(st.index, 100 * st / st.sum(), color="#4c78a8")
    ax[1].set_xlabel("Share of national CBM (%)"); ax[1].set_title("Demand by state")
    pa = br.sort_values("total_cbm", ascending=False).reset_index(drop=True); cum = pa.total_cbm.cumsum() / pa.total_cbm.sum() * 100
    ax[2].plot(100 * (pa.index + 1) / len(pa), cum, color="#d62728"); ax[2].axhline(80, ls="--", c="grey"); ax[2].axvline(20, ls="--", c="grey")
    ax[2].set_xlabel("% of branches (ranked by CBM)"); ax[2].set_ylabel("Cumulative % CBM"); ax[2].set_title("Demand concentration")
    fig.tight_layout(); fig.savefig(f"{FIG_DIR}/fig1_demand_map_concentration.png", dpi=200); plt.close(fig)

    # F2 network maps ------------------------------------------------------------------
    panels = [("Current network (K=1, NSW-DC01)", None), ("MILP K=1 (relocated single DC)", 1), ("MILP K=3", 3), ("MILP K=6", 6)]
    fig, axes = plt.subplots(2, 2, figsize=(13, 10.5))
    for a, (title, K) in zip(axes.ravel(), panels):
        _outline(a)
        if K is None:
            a.scatter(br.Longitude, br.Latitude, s=8, color="#9ecae1", edgecolor="none"); dcs = pd.DataFrame([dict(dc_id=CURRENT_DC, latitude=P["dc_lat"], longitude=P["dc_lon"])])
            m = base.loc["S0"]
        else:
            rid = f"S0_milp_K{K}"; asg = ass[ass.run_id == rid].set_index("branch_id").dc_id
            dcs = fac[fac.run_id == rid]; ids = list(dcs.dc_id)
            col = br.DestinationRef.map(asg).map({d: i for i, d in enumerate(ids)})
            a.scatter(br.Longitude, br.Latitude, s=9, c=col, cmap="tab10", vmin=0, vmax=9, edgecolor="none")
            m = s0.loc[K]
        a.scatter(dcs.longitude, dcs.latitude, marker="*", s=330, color="gold", edgecolor="k", lw=1.2, zorder=6)
        a.set_title(f"{title}\nTC={m.total_modeled_cost/1e6:.2f}M AUD | mean={m.weighted_mean_km:.0f} km | P95={m.weighted_p95_km:.0f} km", fontsize=9)
    fig.suptitle("Network maps, scenario S0 (colour = assigned DC, star = open DC; outline schematic)", y=0.995)
    fig.tight_layout(); fig.savefig(f"{FIG_DIR}/fig2_network_maps.png", dpi=170); plt.close(fig)

    # F3 cost decomposition ----------------------------------------------------------------
    b0 = base.loc["S0"]; labels = ["Current"] + [f"K={k}" for k in KS]
    dl = [b0.delivery_cost] + list(s0.delivery_cost); sg = [b0.storage_cost] + list(s0.storage_cost); hd = [b0.handling_cost] + list(s0.handling_cost)
    fig, ax = plt.subplots(figsize=(8.5, 5))
    ax.bar(labels, np.array(hd) / 1e6, label="Handling", color="#bab0ac")
    ax.bar(labels, np.array(sg) / 1e6, bottom=np.array(hd) / 1e6, label="Storage (sqrt rule)", color="#f58518")
    ax.bar(labels, np.array(dl) / 1e6, bottom=(np.array(hd) + np.array(sg)) / 1e6, label="Delivery (lane-cost proxy)", color="#4c78a8")
    for i, t in enumerate(np.array(dl) + np.array(sg) + np.array(hd)):
        ax.text(i, t / 1e6 + 0.02, f"{t/1e6:.2f}", ha="center", fontsize=8)
    ax.set_ylabel("AUD million"); ax.set_title("Cost decomposition by K (S0, exact MILP)"); ax.legend(); fig.tight_layout()
    fig.savefig(f"{FIG_DIR}/fig3_cost_decomposition.png", dpi=200); plt.close(fig)

    # F4 cost-service frontier ----------------------------------------------------------
    fig, ax = plt.subplots(1, 2, figsize=(12, 4.8))
    for a, col, nm in ((ax[0], "weighted_mean_km", "Demand-weighted mean distance (km)"), (ax[1], "weighted_p95_km", "Demand-weighted P95 distance (km)")):
        a.plot(s0.total_modeled_cost / 1e6, s0[col], "-o", color="#4c78a8")
        for k, r in s0.iterrows():
            a.annotate(f"K={k}", (r.total_modeled_cost / 1e6, r[col]), textcoords="offset points", xytext=(6, 4), fontsize=8)
        a.scatter(b0.total_modeled_cost / 1e6, b0[col.replace("weighted_", "weighted_")], marker="s", color="red", s=70, zorder=5, label="Current NSW-DC01")
        a.set_xlabel("Total modeled cost (AUD million)"); a.set_ylabel(nm); a.legend()
    fig.suptitle("Cost-service frontier, S0 (exact MILP)"); fig.tight_layout(); fig.savefig(f"{FIG_DIR}/fig4_cost_service_frontier.png", dpi=200); plt.close(fig)

    # F5 heuristic gap + runtime -----------------------------------------------------------
    h = runs[(runs.scenario_id == "S0") & (runs.method == "heuristic")].set_index("k")
    ab = pd.read_csv(f"{RES_DIR}/heuristic_ablation_S0.csv", index_col=0)
    fig, ax = plt.subplots(1, 2, figsize=(11.5, 4.5)); w = 0.38; x = np.arange(1, 7)
    ax[0].bar(x - w / 2, ab.greedy_only_gap_pct, w, label="Greedy-Add only", color="#f58518")
    ax[0].bar(x + w / 2, ab.greedy_plus_swap_gap_pct, w, label="Greedy-Add + One-Swap", color="#4c78a8")
    ax[0].set_xlabel("K"); ax[0].set_ylabel("Objective gap vs proven-optimal MILP (%)"); ax[0].set_title("Heuristic objective gap (S0)"); ax[0].legend()
    ax[1].semilogy(x, s0.runtime_seconds, "-o", label="MILP (HiGHS, gap=0)"); ax[1].semilogy(x, h.runtime_seconds.clip(lower=1e-4), "-s", label="Heuristic")
    ax[1].set_xlabel("K"); ax[1].set_ylabel("Runtime (s, log)"); ax[1].set_title("Runtime (S0)"); ax[1].legend()
    fig.tight_layout(); fig.savefig(f"{FIG_DIR}/fig5_heuristic_gap_runtime.png", dpi=200); plt.close(fig)

    # F6 robustness -----------------------------------------------------------------------------
    mil = runs[runs.method == "milp"]; T = mil.pivot(index="scenario_id", columns="k", values="total_modeled_cost")
    Dj = pd.read_csv(f"{RES_DIR}/table_stability_jaccard_vs_S0.csv", index_col=0)
    fig, ax = plt.subplots(1, 2, figsize=(13, 4.8))
    for sid in T.index:
        ax[0].plot(T.columns, 100 * (T.loc[sid] / T.loc[sid, 1] - 1), "-o", ms=3, label=sid)
    ax[0].axhline(0, c="k", lw=0.6); ax[0].set_xlabel("K"); ax[0].set_ylabel("TC(K) vs TC(K=1) in same scenario (%)")
    ax[0].set_title("Total modeled cost relative to K=1 (K* is the minimum)"); ax[0].legend(ncol=2, fontsize=7)
    im = ax[1].imshow(Dj.values, vmin=0, vmax=1, cmap="Blues"); ax[1].set_xticks(range(6)); ax[1].set_xticklabels(Dj.columns)
    ax[1].set_yticks(range(len(Dj))); ax[1].set_yticklabels(Dj.index); ax[1].grid(False)
    for i in range(Dj.shape[0]):
        for j in range(Dj.shape[1]):
            ax[1].text(j, i, f"{Dj.values[i, j]:.2f}", ha="center", va="center", fontsize=8, color="white" if Dj.values[i, j] > 0.6 else "black")
    ax[1].set_xlabel("K"); ax[1].set_title("Facility-set Jaccard similarity vs S0 (same K)"); fig.colorbar(im, ax=ax[1], fraction=0.04)
    fig.tight_layout(); fig.savefig(f"{FIG_DIR}/fig6_robustness_summary.png", dpi=200); plt.close(fig)
    print(f"  figures saved to {FIG_DIR}")


# ----------------------------------------------------------------------------
# 8b. EXTENSIONS + DIAGNOSTICS (explain WHY K*=1 and WHY the single DC moves to Victoria)
# ----------------------------------------------------------------------------
def run_extensions(inp, D0, gap=0.0, tl=600):
    out = []
    for sid in EXTENSIONS:
        out.append(run_scenario(sid, inp, D0, ("milp",), gap, tl, run_type="extension"))
    ext = pd.concat(out); ext.to_csv(f"{RES_DIR}/extension_curve_neutral.csv", index=False)
    return ext


def run_diagnostics(inp, D0):
    br, cand, curve = inp["branches"], inp["cand"], inp["curve"]; ids = list(cand.index); rows = []
    for site in (CURRENT_DC, "4143BR"):                       # current DC vs optimal K=1 site (Richmond, VIC)
        j = ids.index(site)
        for cs in ("New South Wales", "Victoria", "Queensland", "Western Australia"):
            C, M = build_cost(D0[:, [j]], [cand.loc[site, "State"]], curve, {cand.loc[site, "State"]: cs})
            rows.append(dict(site=site, site_state=cand.loc[site, "State"], curve_applied=cs, delivery_cost=C.sum(), ftl_share=(M == "FTL").mean()))
    pd.DataFrame(rows).to_csv(f"{RES_DIR}/diagnostic_curve_vs_geography_K1.csv", index=False)
    r = pd.read_csv(f"{RES_DIR}/runs_all.csv"); m = r[(r.scenario_id == "S0") & (r.method == "milp")].set_index("k")
    I = inp["params"]["I_BAR"]; out = []
    for k in range(2, 7):
        sav = m.loc[1, "delivery_cost"] - m.loc[k, "delivery_cost"]
        out.append(dict(k=k, delivery_saving_vs_K1=sav, extra_storage_vs_K1=m.loc[k, "storage_cost"] - m.loc[1, "storage_cost"],
                        breakeven_storage_rate=sav / (I * (np.sqrt(k) - 1)),
                        breakeven_delivery_multiplier=(m.loc[k, "storage_cost"] - m.loc[1, "storage_cost"]) / sav))
    pd.DataFrame(out).round(4).to_csv(f"{RES_DIR}/diagnostic_breakeven_K1_vs_K.csv", index=False)


# ----------------------------------------------------------------------------
# 9. MAIN
# ----------------------------------------------------------------------------
def save_processed(inp):
    os.makedirs(PROC_DIR, exist_ok=True)
    br = inp["branches"].drop(columns=[c for c in ("DestinationRef",) if c in inp["branches"].columns]).reset_index()
    br[["DestinationRef", "DestinationType", "ShipToID", "Longitude", "Latitude", "Suburb", "City", "SA4", "State", "total_kg",
        "total_cbm", "source_row_count", "distinct_section_count", "has_exact_duplicate_rows", "missing_sa4_flag", "coordinate_flag"]] \
        .assign(candidate_base_flag=lambda d: d.DestinationRef.isin(inp["cand"].source_branch)).to_csv(f"{PROC_DIR}/branch_demand.csv", index=False)
    inp["cand"].reset_index(drop=True).assign(candidate_set_version=CAND_VER).to_csv(f"{PROC_DIR}/candidates.csv", index=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="all", choices=["validate", "run", "report", "extensions", "all"])
    ap.add_argument("--scenarios", nargs="*", default=list(SCENARIOS))
    ap.add_argument("--gap-s0", type=float, default=0.0); ap.add_argument("--gap-robust", type=float, default=0.0)
    ap.add_argument("--tl-s0", type=int, default=900); ap.add_argument("--tl-robust", type=int, default=600)
    ap.add_argument("--no-stretch", action="store_true"); ap.add_argument("--no-fullcand", action="store_true")
    a, _ = ap.parse_known_args()   # works in Jupyter/Colab too (ignores the injected "-f kernel.json")
    env = save_environment(); print("ENV:", env)
    inp = load_inputs(); save_processed(inp)
    br, cand = inp["branches"], inp["cand"]
    D0 = haversine_matrix(br.Latitude, br.Longitude, cand.Latitude, cand.Longitude)
    if a.stage in ("validate", "all"):
        run_validation(inp)
    if a.stage in ("run", "all"):
        for sid in [x for x in a.scenarios if x in list(SCENARIOS)[:8]]:
            if sid == "S0":
                run_scenario("S0", inp, D0, ("milp", "heuristic"), a.gap_s0, a.tl_s0)
            else:
                run_scenario(sid, inp, D0, ("milp",), a.gap_robust, a.tl_robust)
                if not a.no_stretch:
                    run_scenario(sid, inp, D0, ("heuristic",), run_type="stretch")
        run_baseline_by_scenario(inp, D0)
        if not a.no_fullcand and "S0" in a.scenarios:
            run_stretch_fullcand(inp)
    if a.stage in ("extensions", "all"):
        run_extensions(inp, D0)
    if a.stage in ("report", "all"):
        if not os.path.exists(f"{RES_DIR}/baseline_current_network.csv"):
            run_baseline_by_scenario(inp, D0)
        run_validation(inp)
        runs = merge_results(inp); tabs = make_tables(runs, inp); make_figures(inp); run_diagnostics(inp, D0)
        pd.DataFrame(CHECKS).to_csv(f"{RES_DIR}/validation_log.csv", index=False)
        print("\n" + "=" * 70 + "\nKEY RESULTS\n" + "=" * 70)
        print(tabs["B"][["delivery_cost", "storage_cost", "total_modeled_cost", "weighted_mean_km", "weighted_p95_km", "coverage_250", "coverage_500"]].round(2).to_string())
        print(tabs["C"][["k_star", "total_at_kstar", "margin_to_second_pct", "saving_vs_current_pct", "mean_km_at_kstar", "p95_km_at_kstar"]].round(2).to_string())
        print(tabs["A"][["gap_pct", "greedy_only_gap_pct", "swaps", "same_facility_set", "milp_runtime_s", "heur_runtime_s"]].round(4).to_string())
        print(f"\nValidation: {sum(c['passed'] for c in CHECKS)}/{len(CHECKS)} checks passed")


if __name__ == "__main__":
    main()
