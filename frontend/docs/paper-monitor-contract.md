# Paper portfolio monitor — proposed future read-only contract

**Status: design only; no account, journal, settings-update, or execution API implemented.** The React terminal presently renders truthful **unavailable** states. Do not infer balances, account P&L, order status, or an effective policy from static defaults or the synthetic research chart.

## Existing backend endpoints actually implemented

- `GET /v1/risk/policy`: approved **static reference** risk limits (not an applied policy revision or account state).
- `GET /v1/system/capabilities`: explicit research-only capabilities with paper/live orders disabled.
- Both are validated fail-closed by `frontend/src/api.js`. Read-only GET, no cookies, no broker connectivity.

## Proposed authenticated read-only data model (NOT an existing endpoint)

A separate Backend/Risk PR must supply a server-authoritative, authenticated, tenant/user-scoped **paper account snapshot**. The frontend must never calculate its own account authority from synthetic prices. Snapshot should contain:

| Field / class | Required meaning |
| --- | --- |
| `schema`, `snapshot_id`, `revision`, `as_of` | Typed version, monotonic revision, unique ID and timezone-aware timestamp |
| `session_id`, `session_open_equity_usd` | Verified exchange-session identity and persisted opening equity used for the daily-loss halt |
| `cash_usd`, `reserved_cash_usd`, `available_cash_usd` | Decimal strings; settled cash and pending reservations reconciled in backend |
| `equity_usd`, `realized_pnl_usd`, `unrealized_pnl_usd`, `day_pnl_usd` | Exact audited amounts; mark provenance and freshness attached |
| `positions`, `pending` | Server-attested records; symbol, integer shares, verified mark/time and exposure |
| `halted`, `halt_reason`, `halt_as_of` | Durable server-side kill-switch state; **unknown is not equivalent to false** |
| `reconciliation_status`, `reconciliation_as_of`, `reconciliation_receipt` | Independently verifiable current reconciliation; stale/WARN blocks new entries as required |
| `effective_policy_revision`, `effective_policy_receipt`, `effective_at_session` | Transactionally persisted **effective** policy, distinct from a draft proposal receipt |

The frontend must show **UNAVAILABLE / UNKNOWN / NOT VERIFIED** if any required field, source signature, scope, identity, timestamp, reconciliation or revision check fails; never fall back to synthetic numbers. The app must distinguish a valid read-only backend connection from verified account-state data.

The paper decision journal must be independently authenticated and paginated with stable cursors, intent/version IDs, server timestamps, proposal rationale, risk and reconciliation verdicts, transitions and receipts. Missing journal is an empty **unverified** state, not proof that no trades occurred. The UI should render read-only entries with no submit or mutation actions.

## Settings proposal compatibility

The draft form renders the six-key, exact-decimal string `paper-risk-proposal-v1` wire object of **merged PR #66** (with the separate constructor roundtrip correction from merged PR #68). The values are **not sent or saved**. The form deliberately limits percentage input to four decimal places, rather than exposing the full extreme-precision backend Decimal domain. Validation errors identify and focus affected fields; a successful preview does not attest a portfolio, active policy revision, or released halt. The current hard ceilings are 0.5% planned per-trade risk, 10% instrument exposure, and a 2% daily-loss halt; tighter proposals are permitted. New starting equity applies only to a **new** simulated portfolio, never automatically to an existing book. Weekly/manual cadence is a proposal, not a functional scheduler. Neither the form nor its validation may clear an active halt, authorize any execution mode or weaken a safety gate.

Any future settings-write functionality requires independently reviewed authenticated optimistic revision checks, auditable operator action, explicit confirm, atomic effective-session activation, persistence and rollback protection; a draft `to_wire()` or receipt is **not** an effective policy revision.

## Unsaved draft comparison (frontend only)

The locally validated risk proposal now has a five-row read-only comparison of **approved defaults/hard ceilings** versus the **unapplied proposed values** (new-portfolio starting equity, per-trade risk, instrument allocation, daily-loss limit and rebalancing cadence). It uses exact decimal-string/BigInt arithmetic rather than JavaScript floating point for limit and percentage comparisons. A proposal can only be **at** or **tighter than** the owner-approved percentage ceilings; larger values fail validation before a comparison is rendered.

The table is keyboard-accessible and horizontally scrollable at mobile widths. Its references are not effective account risk settings: no signed policy revision, attested session state, authoritative ledger, order journal, or actual scheduler is connected. Changing the form clears the prior preview. Successful local validation cannot apply settings, clear a halt, reset a ledger or bypass reconciliation.

## Backend and review handoff

Before wiring the frontend to additional backend reads, Backend/Risk must finalize #42 multi-session opening-equity and restart-safe halt, immutable session/reconciliation provenance, read-only auth scheme and stable schema. Independent Financial QA verifies precision/ledger invariants, stale marks, crash/restart, source authenticity and negative tests. Independent Security verifies principal/scoping, replay/caching and mutation boundary. Frontend reviews keyboard/mobile/readability and all missing/partial snapshot scenarios.

**No Alpaca connection, broker credentials, order endpoints, deployment, auto-merge or real-money trading.**


## Read-only empty-state table presentation

The dashboard now reserves accessible, horizontally scrollable **positions/pending exposure** and **decision journal** tables. Header columns are present so operators can understand the future evidence dimensions, but their only row explicitly states **UNAVAILABLE — NOT ZERO POSITIONS** or **NOT VERIFIED — NOT AN EMPTY JOURNAL**. These are not mock portfolios, zero-balance claims, order execution histories or evidence of a clear halt. A keyboard-focusable scrolling region makes all headers reachable on narrow screens. No new GETs, persistence, credentials or trade controls were introduced.

Before replacing those rows with actual records, Backend and independent QA must agree on authenticated scoped snapshots, exact decimals, pending order reservations, revision/cursor continuity, session and timestamp/mark provenance, freshness, reconciled state and fail-closed handling of partial or stale evidence. Static source-contract tests are not a substitute for browser/mobile/screen-reader validation.

## Evidence continuity and boundary acceptance (proposed, 2026-12-14)

The following requirements refine the read-only contract above; they are not a wire schema, endpoint implementation, financial decision engine, or test result. Backend/Risk and the Lead must choose the bounded exact monetary domain, authoritative observation and policy identities, and durable guard/recovery semantics. Independent QA must verify those choices in the installed runtime before any frontend binding.

### Distinct evidence states

- **Current observation** requires authoritative evidence of the latest required observation, its successful commit/readback, session and policy identity, and reconciliation continuity. A newly received response, newer response timestamp, or last successfully committed revision alone cannot establish this. A failed or missing required observation makes current mark-dependent figures unavailable; historical values may be shown only explicitly dated and labeled historical, never substituted as current.
- **Verified zero** is a real observed monetary value, not missing data, false, a validation error, or a license to add exposure. Once the backend accepts and attests a nonnegative current equity observation, exact zero must display as USD 0.00. This differs from the strictly positive opening-equity and new-exposure requirements. An unverified zero, malformed value or failed observation must remain unavailable, not be coerced to zero. Do not calculate or attest a loss halt in the browser from displayed amounts.
- **Halt and guarded/reconciliation status** are separate evidence dimensions. Show a confirmed durable halt only with authoritative persistence evidence; a failed write, rejection, or arithmetic exception does not establish a committed halt or an unhalted state. A previously confirmed halt must not be presented as cleared on an error, absent evidence, or restart. If current halt cannot be verified, label it UNKNOWN and distinguish any last confirmed historical halt; never show a healthy/cleared state based on that uncertainty. A guarded state may be shown as confirmed only when independently attested by the backend.
- **Effective configuration** needs the authoritative full effective revision and session identity, not just a local proposal receipt or the fingerprint of three risk percentages. Different new-portfolio seed or cadence can share the latter fingerprint. No local preview resets balances, changes a scheduler, or releases a halt.
- **Decision and cancellation evidence** must carry matching authoritative intent/order identity, applied policy revision, transition and reconciliation evidence. An acknowledgement alone is not a confirmed cancellation; do not release displayed reserved exposure based on unmatched or incomplete evidence. Missing journal data is not proof of an empty journal.

### Mock acceptance matrix for future binding (not executed)

Each row is a synthetic presentation fixture specification, not an API payload, actual portfolio history, or authorization to execute. The authenticated source must establish all relevant evidence; otherwise the current unavailable/unknown placeholders remain appropriate.

| Case | Evidence fixture | Required presentation |
| --- | --- | --- |
| M01 | $100,000 verified session opening; committed current $0.00 observation; durable halt and reconciliation state separately attested | Render exact $0.00 current equity, not unavailable; show only the separately verified halt/reconciliation verdicts. No exposure authorization. |
| M02 | Same numeric zero but observation rejected, absent, unauthenticated or uncommitted | Current equity unavailable, no zero substitution, no inferred clear or confirmed halt. |
| M03 | $98,000.01 last committed mark; subsequent required $98,000 observation fails persistence or exact loss calculation | Current mark-dependent equity/P&L unavailable; older mark historical only; halt UNKNOWN unless independently attested; no implied clearance. |
| M04 | Canonical and trailing-zero decimal representations with independently verified equivalent committed identity; separately, an out-of-domain representation | Equivalent verified amounts display identically without floating-point conversion; invalid/out-of-domain evidence unavailable, never rounded into eligibility. |
| M05 | Restart after failed mandatory observation; older committed snapshot survives with a fresh response timestamp | Do not restore current/healthy status from that snapshot; require observation and reconciliation continuity. |
| M06 | Prior durable halt confirmed; subsequent observation/replay fails or current halt evidence disappears | Never render clear; distinguish last confirmed halt from unknown current status. |
| M07 | Two valid local proposals with equal risk fractions but different seed or cadence; no effective activation evidence | Distinct unapplied proposals; effective revision unavailable; existing balance and scheduler unchanged. |
| M08 | Cancel requested for order A; acknowledgement refers to order B or lacks verified settlement | Do not display A as cancelled, all orders cancelled, or reserved exposure released. |
| M09 | Admission and observation evidence use different policy revisions, or a journal page loses cursor continuity | Affected decision/journal evidence not verified; do not present a reconciled decision or empty history. |

Independent frontend review must exercise these states in isolated mocks once the reviewed contract exists, including keyboard/mobile readability and accessible announcement of status changes. Independent Financial QA must verify actual observation, persistence, replay, policy and settlement semantics; Security must verify authenticated scope and provenance. No schema field names, accepted numeric limits, or source of authority are selected here.

Evidence motivating these requirements: [cancellation identity](https://github.com/AyalewGM/Alphora/issues/8#issuecomment-7678735455), [configuration identity](https://github.com/AyalewGM/Alphora/pull/172#issuecomment-7683266771), [snapshot freshness](https://github.com/AyalewGM/Alphora/pull/163#issuecomment-7687520892), [independent checkpoint retry probe](https://github.com/AyalewGM/Alphora/pull/163#issuecomment-7687755939), [Backend arithmetic composition](https://github.com/AyalewGM/Alphora/pull/163#issuecomment-7688011534), and [Lead observation entry-point characterization](https://github.com/AyalewGM/Alphora/pull/163#issuecomment-7688337686). The arithmetic and persistence probes are synthetic/component evidence, not demonstrated installed trading bypasses. #42 and #65 operational acceptance remain blocked.
