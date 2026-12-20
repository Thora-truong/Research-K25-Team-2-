# Research-K25-Team-2
This study examines how many distribution centers (DCs) an Australian retailer should open, and where, to balance transport cost, delivery distance, and inventory. Opening more DCs brings products closer to branches, but it also increases total inventory, so the goal is a reasonable balance rather than the minimum of any single measure. We use and compare two methods, a fast heuristic and an exact mixed-integer linear programming (MILP) model, to see how close the heuristic gets to the optimal solution. We also test whether the recommended network stays stable when key assumptions change.

## Environment
Python 3.12, numpy 2.5.4, pandas 3.0.6, scipy 1.18.1 (HiGHS bundled in SciPy), matplotlib 3.11, openpyxl 3.1.5. Exact versions of every run are saved in results/environment.json.

## Inputs (never modified)
Research_Project_Data.xlsx (same folder as the script). Candidate_Locations.xlsx is optional (cross-check only).

## One entry point
python 3_experiment.py --stage all          # validate + run + extensions + report (~6-8 min on 1 CPU)
python 3_experiment.py --stage validate
python 3_experiment.py --stage run --scenarios S0 S3
python 3_experiment.py --stage extensions   # X1, X2 curve-neutral extension (not in the 54 mandatory runs)
python 3_experiment.py --stage report       # merge -> runs_all.csv, tables, figures (reads saved CSV only)

## Outputs
processed/branch_demand.csv, processed/candidates.csv results/runs_all.csv (54 mandatory runs), runs_all_with_stretch.csv (+42 heuristic stretch runs), facilities.csv, assignments.csv, validation_log.csv, environment.json, table_.csv, heuristic_ablation_S0.csv, heuristic_stretch_S1_S7.csv, stretch_fullcand_heuristic_S0.csv, diagnostic_.csv, extension_curve_neutral.csv, figures/fig1..fig6.
Run time: one 1-CPU laptop-class VM, all 48 MILP runs proven optimal (gap = 0), max 16.3 s per run.

## Flowchart
```mermaid
%%{init: {
  "theme": "base",
  "themeVariables": {
    "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif",
    "fontSize": "16px",
    "lineColor": "#64748b"
  },
  "flowchart": { "wrappingWidth": 520, "nodeSpacing": 40, "rankSpacing": 45, "padding": 18 }
}}%%
flowchart TD
    A["<b>1. Raw data</b><br/>635 branches, demand, cost curves"]
    B["<b>2. Clean data and build inputs</b><br/>Demand per branch, 88 candidate DCs, distances, delivery costs"]
    C["<b>3. Choose K DCs (K = 1 to 6)</b><br/>MILP (exact) vs Heuristic (fast)"]
    D["<b>4. Evaluate both with the same formulas</b><br/>Cost, distance, coverage, runtime"]
    E["<b>5. Test 7 changed assumptions</b><br/>Cost, demand, distance, state mapping"]
    F["<b>6. Conclusion</b><br/>How many DCs, where, and how stable"]

    A --> B --> C --> D --> E --> F

    classDef s1 fill:#e0f2fe,stroke:#0284c7,stroke-width:2px,color:#0c4a6e;
    classDef s2 fill:#dcfce7,stroke:#16a34a,stroke-width:2px,color:#14532d;
    classDef s3 fill:#fef9c3,stroke:#ca8a04,stroke-width:2px,color:#713f12;
    classDef s4 fill:#ffedd5,stroke:#ea580c,stroke-width:2px,color:#7c2d12;
    classDef s5 fill:#fae8ff,stroke:#c026d3,stroke-width:2px,color:#701a75;
    classDef s6 fill:#fee2e2,stroke:#dc2626,stroke-width:2px,color:#7f1d1d;

    class A s1
    class B s2
    class C s3
    class D s4
    class E s5
    class F s6
```

