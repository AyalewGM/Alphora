# Synthetic label prediction controls (#77)

This is a bounded first research control, not a full experiment manifest or
backtest. It uses artificial session indices and caller-attested synthetic
integer basis-point labels; there is no vendor data, feature computation,
model training, news processing, or paper order path.

* Reuses the existing purged walk-forward generator and coverage receipt.
* Requires a nonempty untouched holdout. The input contains no labels whose
  maturity enters that holdout, even if the splitter would not score them.
* Compares a zero predictor and a training-label mean predictor with exact
  fold-level mean squared errors (basis points squared). Neither is a
  trading strategy; no returns, costs, Sharpe or profitability are inferred.
* Canonically binds synthetic labels, fold settings/session receipt and output
  to SHA-256. Persist the input pin independently before replay; generating
  and verifying it on the same modified input is not independent evidence.
* No random seed is needed for these two deterministic controls.

Next: bind actual feature and catalyst receipts, source/environment and
code/tree hashes, price/label construction, and immutable experiment settings;
run regularized models with train-only preprocessing and independent clean
repeat artifacts. Add economic backtesting and aligned benchmarks using the
existing engine only after appropriate inputs and independent review. Real
market claims remain blocked by #20. No broker connectivity or orders.
