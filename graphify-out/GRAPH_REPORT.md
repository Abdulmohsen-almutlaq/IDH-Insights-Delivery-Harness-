# Graph Report - .  (2026-08-10)

## Corpus Check
- Corpus is ~11,782 words - fits in a single context window. You may not need a graph.

## Summary
- 230 nodes · 509 edges · 15 communities (11 shown, 4 thin omitted)
- Extraction: 94% EXTRACTED · 6% INFERRED · 0% AMBIGUOUS · INFERRED: 29 edges (avg confidence: 0.63)
- Token cost: 5,200 input · 4,300 output

## Community Hubs (Navigation)
- Extraction Pipeline & Graph Wiring
- Semantics Gate & Ports
- Prompt Registry
- SQL & Grain Gate Tests
- EDA Agent Sessions
- Findings & Brief Rendering
- Core Data Contracts
- Design Principles (idea.md)
- Invariant Checks
- Orders Table Semantics
- Semantics Loader
- Package Root
- Project Overview
- Brief Output Contract
- Package Node

## God Nodes (most connected - your core abstractions)
1. `RunState` - 38 edges
2. `get_prompt()` - 20 edges
3. `Finding` - 18 edges
4. `ScriptRecord` - 17 edges
5. `deps_from()` - 17 edges
6. `SemanticsContract` - 15 edges
7. `check_invariants()` - 14 edges
8. `_AnalysisSession` - 13 edges
9. `ColumnStat` - 12 edges
10. `validate_sql()` - 12 edges

## Surprising Connections (you probably didn't know these)
- `Join Fan-Out Warning` --semantically_similar_to--> `Automatic Invariant Checks`  [INFERRED] [semantically similar]
  aqr/data/semantics/orders.yaml → idea.md
- `never_sum Column List` --semantically_similar_to--> `Automatic Invariant Checks`  [INFERRED] [semantically similar]
  aqr/data/semantics/orders.yaml → idea.md
- `test_manifest_attested_ids_are_citable()` --calls--> `ColumnStat`  [EXTRACTED]
  tests/test_gates.py → aqr/contracts.py
- `_manifest()` --references--> `ExtractManifest`  [EXTRACTED]
  tests/test_gates.py → aqr/contracts.py
- `_script()` --references--> `ScriptRecord`  [EXTRACTED]
  tests/test_gates.py → aqr/contracts.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **Deterministic Correctness Guardrails Outside the Model's Control** — idea_semantics_layer, idea_invariant_checks, idea_attested_statistics, idea_evidence_ids, idea_snapshot [EXTRACTED 1.00]
- **Anti-Noise Mechanism Keeping the Loop From Being Muted** — idea_watch_registry, idea_materiality_gate, idea_suppression_fingerprint, idea_nothing_notable_state [EXTRACTED 1.00]
- **test_revenue Watch Configuration** — watches_test_revenue_watch, watches_test_revenue_materiality, watches_test_revenue_control_totals, watches_test_revenue_suppression [EXTRACTED 1.00]

## Communities (15 total, 4 thin omitted)

### Community 0 - "Extraction Pipeline & Graph Wiring"
Cohesion: 0.11
Nodes (32): ExtractManifest, What makes a run re-executable. Hash first, everything else follows., Evidence IDs the model may cite without having run a script., One declarative monitored question. Loaded from watches/*.yaml., Watch, build_graph(), build_with_sqlite_checkpointer(), Any (+24 more)

### Community 1 - "Semantics Gate & Ports"
Cohesion: 0.08
Nodes (25): assert_semantics(), derive_semantics(), Any, Steps 5-6: state what one row is, then prove it against the real rows.  `introsp, AGENT. View SQL + source semantics + samples -> a semantics contract., GATE. Deterministic. Proves the declared grain on the actual extract., _reject(), DbConnector (+17 more)

### Community 2 - "Prompt Registry"
Cohesion: 0.13
Nodes (23): get_prompt(), Prompt, Any, Prompt registry.  All agent prompts live in prompts.json — versioned data, not c, Single source of truth for the marker scripts must print; the invariant     pars, Replace {{tokens}} from mapping. partial=True leaves unknown tokens for     a la, Fill the user template. `correction` defaults to empty — pass         `errors=[., _registry() (+15 more)

### Community 3 - "SQL & Grain Gate Tests"
Cohesion: 0.22
Nodes (22): Measure, What one row *is*. Schema tells you `revenue: DOUBLE`; this tells you     whethe, SemanticsContract, GATE. Deterministic. The model cannot talk its way past this.      Rejects on: m, validate_sql(), DataFrame, _config(), _passed() (+14 more)

### Community 4 - "EDA Agent Sessions"
Cohesion: 0.17
Nodes (15): _AnalysisSession, eda_hypothesis(), eda_shape(), parse_result_block(), profile(), Any, Steps 7-10: attested profile, two EDA agents, and the invariants between them., Owns script numbering, invariant checking, and evidence resolution for     one a (+7 more)

### Community 5 - "Findings & Brief Rendering"
Cohesion: 0.12
Nodes (16): Finding, is_wellformed_evidence_id(), No `confidence` field, deliberately — see idea.md §4., Structural only — magnitude and claim text are excluded on purpose.          Inc, abort(), brief(), _clears_gate(), Any (+8 more)

### Community 6 - "Core Data Contracts"
Cohesion: 0.15
Nodes (14): ColumnStat, ControlTotal, ExtractPlan, InvariantResult, Materiality, Typed contracts shared across the graph.  These are the shapes that cross node b, One sandbox execution. The audit trail is a list of these., A number the analysis must reconcile to, declared by a human up front. (+6 more)

### Community 7 - "Design Principles (idea.md)"
Cohesion: 0.13
Nodes (17): orders Table Semantics, Attested Statistics (manifest IDs), Connector Interface + File Adapter, Evidence-ID Enforcement (emit_finding), Materiality Gate, The Model Never Computes the Numbers, No Self-Reported Confidence Field, Planted-Anomaly End-to-End Test (+9 more)

### Community 8 - "Invariant Checks"
Cohesion: 0.29
Nodes (12): check_invariants(), Execution success is not analysis correctness. A wrong join grain     double-cou, _manifest(), Regression: view names are schema-qualified, so attested ids contain a     dot., _script(), _state(), test_control_total_outside_tolerance_fails(), test_control_total_within_tolerance_passes() (+4 more)

### Community 9 - "Orders Table Semantics"
Cohesion: 0.33
Nodes (7): Join Fan-Out Warning, orders Grain (order_id, line_no), line_revenue (additive, USD), never_sum Column List, order_total (non-additive, repeated per line), Automatic Invariant Checks, test_revenue Control Totals

### Community 10 - "Semantics Loader"
Cohesion: 0.50
Nodes (3): load_semantics(), Source-table semantics live in aqr/data/semantics/*.yaml., Read the semantics YAML for a source table. Missing file is an error —     a tab

## Knowledge Gaps
- **12 isolated node(s):** `aqr`, `AgneticQReproter README`, `AgenticQReporter — Autonomous Data Analyst Harness`, `Sandbox (Security + Reproducibility)`, `Decision-Ready Briefs (Output Contract)` (+7 more)
  These have ≤1 connection - possible missing edges or undocumented components.
- **4 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `RunState` connect `Extraction Pipeline & Graph Wiring` to `Semantics Gate & Ports`, `SQL & Grain Gate Tests`, `EDA Agent Sessions`, `Findings & Brief Rendering`, `Core Data Contracts`, `Invariant Checks`?**
  _High betweenness centrality (0.153) - this node is a cross-community bridge._
- **Why does `get_prompt()` connect `Prompt Registry` to `Extraction Pipeline & Graph Wiring`, `Semantics Gate & Ports`, `EDA Agent Sessions`?**
  _High betweenness centrality (0.141) - this node is a cross-community bridge._
- **Why does `ScriptRecord` connect `Core Data Contracts` to `Extraction Pipeline & Graph Wiring`, `Semantics Gate & Ports`, `SQL & Grain Gate Tests`, `EDA Agent Sessions`, `Invariant Checks`?**
  _High betweenness centrality (0.096) - this node is a cross-community bridge._
- **Are the 9 inferred relationships involving `RunState` (e.g. with `build_graph()` and `_AnalysisSession`) actually correct?**
  _`RunState` has 9 INFERRED edges - model-reasoned connections that need verification._
- **Are the 2 inferred relationships involving `Finding` (e.g. with `_AnalysisSession` and `RunState`) actually correct?**
  _`Finding` has 2 INFERRED edges - model-reasoned connections that need verification._
- **Are the 6 inferred relationships involving `ScriptRecord` (e.g. with `_AnalysisSession` and `RunState`) actually correct?**
  _`ScriptRecord` has 6 INFERRED edges - model-reasoned connections that need verification._
- **What connects `aqr`, `AgneticQReproter README`, `AgenticQReporter — Autonomous Data Analyst Harness` to the rest of the system?**
  _12 weakly-connected nodes found - possible documentation gaps or missing edges._