<!-- Current entry, 2026-10-27: dated NOT IMPLEMENTED/branch-only notes below
retain their historical scope. Current SM main b9ae704 contains the scoped SessionMemory,
instance-field and passage-index implementation; this prose batch does not close its
remaining recovery/multiplayer limits. Resolve required sibling documents from the
logical parallel workspace. -->

# Development standards

These instructions apply throughout this repository. Follow more explicit instructions
in the current user task when they differ. Keep changes scoped to the requested batch.

## Start and architecture

- 查看、认领或更新待办时，读 [Linear 项目与 Issue 流程](https://github.com/agentic-trpg/agentic-trpg/blob/main/docs/LINEAR_WORKFLOW.md)。

- Check `git branch --show-current`, `git status --short --branch`, and record the
  starting HEAD before editing. Inspect relevant code, tests, and development docs first.
- Work on a feature/chore branch. Never commit directly to `main`. If the current
  checkout is `main`, create an appropriate feature branch before making changes,
  unless the user explicitly prohibits branch creation (then clarify that conflict).
- Preserve user modifications. Do not overwrite, stage, or commit unrelated changes.
- Preserve deterministic replay (events, final authoritative state, and RNG state),
  fail-closed validation before payment/RNG, typed events and effects, and the shared
  Activity Resolver architecture. Never infer runtime rules from natural-language prose.
- Do not change unrelated modules, remove tests, weaken assertions, or lower coverage
  thresholds to obtain a passing result.

## Authoritative project architecture (mandatory)

**规则求值必读。** 每次接手检定、豁免、攻击、施法、骰子、效果修正或 SM／RE 接口任务，先读逻辑同级 DOC 的 [Module Contracts §4.2a](../agentic-trpg/docs/MODULE_CONTRACTS.md#42a-按规则声明补齐求值事实)。RE 根据已绑定规则声明所需事实并选择已有计算步骤，SM 取齐固定事实并提交结果。设计或重构前沿真实公开入口核对已有共用读取、计算、提交和重放，只迁移需要接入的专用逻辑。平行 worktree 先定位本任务配对的 DOC。

This Rules Engine is one repository in the Agentic TRPG project. The sibling
`agentic-trpg` repository holds the authoritative cross-module architecture.
For structural, ownership or cross-repository interface changes, first read
[the system overview](docs/SYSTEM_OVERVIEW.md), then the relevant documents below,
resolved from this repository root:

- `../agentic-trpg/docs/MODULE_CONTRACTS.md` (primary cross-module authority;
  especially the state ownership, runtime data reuse / snapshot principles in
  section 2.3, package/instance boundaries, and RulesetBinding in section 4.3).
- `../agentic-trpg/docs/STATE_MACHINE_ARCHITECTURE.md` (state ownership,
  authoritative commits, snapshots, OCC, transaction, RNG, and recovery rules).
- `../agentic-trpg/docs/WORLD_SUBSYSTEM_DESIGN.md` (world/geometry dependencies,
  local queries, scene snapshots, and full-audit versus local-check boundaries).

For changes touching a particular domain, also read other relevant top-level
project docs (for example, `AGENT_ARCHITECTURE.md`, `ADVENTURE_PACKAGE_SCHEMA.md`,
`MVP_SCOPE.md`, or `GAME_CORE_EVOLUTION_PLAN.md`) and the local RE docs/tests.
The current authoritative docs take precedence over older progress notes or
historical reviews; preserve their `[DECIDED]`, `[PROPOSED]`, `[OPEN]`, and
`[NOT IMPLEMENTED]` distinctions. Do not assume a documented target is already
implemented or invent a new cross-module contract from an unapproved proposal.

If the sibling repository or a required document is unavailable in this Codex
workspace, say exactly what could not be read and request access before any
architecture-sensitive change. Do not claim to have read inaccessible docs.
Do not modify the sibling repository unless the current task explicitly asks.

### Global integrity audits versus normal evaluation

- Full-corpus / full-world / full-session integrity audits belong at explicit
  initialization or frozen-dataset admission, save-load/recovery integrity
  verification, migration verification, or explicitly requested diagnostics.
  Do not introduce such audits into ordinary queries, action preflight,
  evaluation, or commit paths merely for defensive convenience.
- Normal RE requests **must** still validate their typed request/snapshot,
  ruleset identity, relevant dependency closure, state delta, RNG transition,
  and result invariants. Checking the **complete relevant mechanical snapshot**
  is not a forbidden whole-world audit; never weaken required validation.
- Use the proven immutable `FrozenRuleset` identity for inexpensive runtime
  ruleset checks. Full effective-corpus capture, duplicate-identity checks,
  and digest computation belong to freezing/admission. Mutable/custom loaders
  require their existing correctness safeguards unless an equivalent safe
  freeze/version protocol is implemented and tested.
- For a bounded lookup or operation, inspect the full call chain: an apparently
  local wrapper must not enumerate unrelated rules assets, actors, scenes, or
  objects unnecessarily. Preserve fail-closed behavior, version consistency,
  deterministic replay, and authorization. Replace any inappropriate global
  audit with an equivalent scoped check before removing it; add regression tests
  for both valid and invalid states.

## Choose validation once

Run relevant unit tests while developing, especially regression tests that first
demonstrate a confirmed defect. At the final gate, inspect `make check-plan BASE=<start-SHA>`.
The planner includes committed changes since that SHA AND staged/unstaged/untracked files.
Without BASE it uses dirty files, or the latest commit when the checkout is clean.

- Ordinary batch: run `make check-fast BASE=<start-SHA>` once after the final edits.
- Public APIs, schema/canonical data/dependencies, shared resolvers, multiple underlying
  modules, or high-risk mechanisms: run `make check-integration BASE=<start-SHA>` instead.
  The planner's `integration_required` is a minimum, not permission to ignore known risk.
  Focused includes Fast checks once; do not run both gates on unchanged code.
- `make check-auto BASE=<start-SHA>` automatically escalates the planner's high-risk
  categories and is the CI entrypoint. Use Focused explicitly for risks only you can infer.
- Full `make check` retains complete pytest, original coverage thresholds, security,
  examples, strict docs, and clean-wheel installation. Use it only when requested,
  before release/freeze, or when a concrete risk requires it. It is NOT a normal batch default.
- Docs-only batches build strict MkDocs without unrelated Python tests. Unknown paths
  conservatively broaden checks. Never bypass a reported missing/invalid comparison base.
- Do not repeatedly rerun completed unchanged checks. Broaden or repeat only after new
  changes, a failure, or a newly identified risk. Record commands and actual outcomes.
- Fix relevant failures before completion. If blocked or unable to execute a check,
  report the exact limitation and distinguish unexecuted checks from passing checks.

See [validation design and measurements](docs/dev/validation.md). The selector is an
optimization; explicitly include extra tests when the task's behavior demands them.

## Commit, push, review

After scoped changes and necessary validation, automatically stage the batch's files,
commit with a descriptive message, and push the current feature branch to `origin`.
Normal commit/push needs no additional confirmation. Explicit task restrictions override
this default. Check the staged diff before committing and verify the resulting commit.

Never automatically merge into `main`. Never rebase, force push, commit directly to
`main`, modify the upstream Nat20 repository, or overwrite user changes without explicit
authorization. If validation cannot pass, report and leave the limitation visible;
do not claim completion or green checks that did not run.

After commit/push report the branch, commit SHA, executed validation and timings,
push result, and remaining issues. Distinguish local evidence from GitHub Actions results.
The user and ChatGPT review the branch; the user decides whether and when to merge.


## Current contracts and consumer compatibility

- Check the Current Implemented Interface separately from the Target Architecture Contract and migration gap. Module Contracts §1.6 is the dated source index; verify the actual repository SHA and DTOs before using it. Never infer current API version, required fields, operation support or statuses from a `[PROPOSED]` example such as module-contracts/0.2.
- Public-contract changes must check SM's exact Engine/SRD dependency pin and real consumer validators/adoption whitelist; matching Schema shapes alone do not establish supported end-to-end behavior. Review whether the top-level architecture DOC and local Progress need synchronization after implementation.
- Full-audit/query/finalize policy is maintained once in Module Contracts §2.3 and §6.5–§6.6. Ordinary rules operations should not unnecessarily enumerate the full asset corpus or unrelated entities. Retain complete relevant mechanical dependency validation, Snapshot, Schema, RNG and RulesetBinding checks; performance never authorizes removing them.
- For scoped optimizations, test fixed target work against growing unrelated data using deterministic read/parse/projection/scan counts. Audit cache/index validity through commit/rollback, OCC, failure/retry and lifecycle changes; keep authorization and fail-closed behavior on hits.
- Record remote/main baseline and existing branches before new work. Use an isolated worktree for overlapping dirty work; never reset, stash, delete branches or overwrite unrelated files without explicit task authorization. Resolve mandatory sibling-doc paths against the actual parallel workspace when using worktrees.

## References and runtime reuse (2026-10-21)

- Before design or implementation, read the [project contract](../agentic-trpg/docs/MODULE_CONTRACTS.md), relevant domain docs and [unified references](../agentic-trpg/docs/REFERENCES.md). For rule behavior, consult the relevant original passages of the bound version; small changes do not require every rulebook. For lore, confirm the Package's adopted setting, era and adventure edition.
- Cache, Snapshot, query scope and state persistence follow MC §2.3–§2.4 and §4.3 for ruleset identity. Distinguish official rules, project adaptations, engineering choices, target design and current implementation; report conflicts and inaccessible/unverified sources instead of silently changing rules/architecture or presenting memory/inference as verified. External sources are development references and do not introduce ordinary runtime online rule lookup.
- Reuse parsed/frozen rules inputs according to their verified identity; do not infer that every derived rule result is cached. Preserve mutable-loader safeguards, complete relevant mechanical checks, bindings, RNG, fail-closed admission and the existing commit boundary. See the dated source check in [validation docs](docs/dev/validation.md#runtime-reuse-and-source-research-2026-10-21).

## Session memory consumer target (2026-10-21)

- Follow [paired MC §2.3/§4/§6](https://github.com/agentic-trpg/agentic-trpg/blob/docs/session-memory-runtime/docs/MODULE_CONTRACTS.md) and [the local input contract](docs/dev/stateless-evaluation.md#session-ram-consumer-architecture-2026-10-21). The link is a coordinated docs branch, not main; resolve local mandatory sibling docs against the parallel logical workspace.
- SM builds fixed-version complete necessary inputs from its unified RAM scope; loaded facts must not be re-read/reassembled from SQL merely for Snapshot construction or validity checks. Candidate stages read isolated candidates, cold persisted inputs remain version-consistent, old supplied inputs cannot change on later publication.
- RE never reads SM SQL, mutates shared runtime objects, owns Session RAM lifecycle or restores an independent cross-request world/combat. In-process/read-only structure reuse requires demonstrated isolation; preserve typed/Schema/binding/RNG/dependency validation and FrozenRuleset safeguards.
- Results/Delta/events/RNG transitions are uncommitted. SM validates and incrementally persists facts/versions/RNG/Receipt/Outbox/reliable work, then publishes RAM before normal success/current projections. Publication failure after durable commit pauses/reconciles SM; no new RE commit protocol or Legacy Stateful restoration is authorized.
- Complete Session RAM integration remains NOT IMPLEMENTED; concrete structures, fine-grained versions and ABI details remain OPEN. Preserve current DTO/Schema and the single-player MVP. Future acceptance must cover SQL/current RAM/old references/indexes/caches/recovery and failure/retry boundaries; docs-only work runs the existing strict docs path, not unrelated runtime suites.

## Source documentation maintenance (2026-10-27)

- Use English standard terms from the [shared project glossary](../agentic-trpg/docs/TERMINOLOGY.md)
  in source docstrings where they describe actual behavior. Resolve the glossary from the logical workspace root.
- Follow [the shared source documentation standard](../agentic-trpg/docs/CODE_DOCUMENTATION.md).
  New modules/classes/functions need proportionate docstrings; changed responsibilities,
  inputs/outputs, side effects or constraints require synchronized explanations. Preserve
  stronger existing constraints and review prose against implementation. Plans belong in
  contracts; current docstrings are the future index's maintained functional explanation.
- Use the applicable repository workflows in `.agents/skills/`: `trpg-code-documentation`.
  Read each matching SKILL.md explicitly when needed; these mandatory requirements do
  not depend on automatic triggering. Resolve sibling DOC paths from the logical workspace
  root. Keep the SM/RE documentation workflow copies consistent with the one shared standard.

## System overview navigation

For changes to system structure, cross-module responsibilities, state ownership or
cross-repository interfaces, first read [this repository's system overview](docs/SYSTEM_OVERVIEW.md),
then the relevant authoritative contracts and current source. Update the overview when
those relationships change. Local function/docstring edits require the relevant source
and necessary context; they do not require rereading all architecture documents or
mechanically changing the overview.

## Optional local code graph

- For call chains, consumers, or cross-module impact, consider the local `trpg-rules-engine` graph when available. Check the workspace, index location, and configured checkout against the revision under investigation, then confirm the project with `lct_graph.list_projects`.
- Use `lct_graph.resolve` and `definition` for symbols, and `callers` or `callees` for relationships. Verify consequential results in source. Use local source search for text lookups or when the matching graph is unavailable.
- Follow the `code-graph-research` skill for index maintenance. After code lands on `main`, verify the resulting revision and incrementally refresh this repository's local baseline graph if it exists. Keep candidate indexes separate from the baseline. First-time indexing and full rebuilds require explicit human authorization.
