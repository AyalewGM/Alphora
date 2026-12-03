"""Bounded full-fill archive headroom; no runtime or authenticated trust claim."""
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_session_authority_checkpoint_admission import Gate
from test_replay_segment_seals import store, cmd, BUY, FILL, EXIT


class ArchiveExitBudgetTests(unittest.TestCase):
    def test_archive_budget_refusal_allows_full_exit_and_cold_retry(self):
        # Scale the total-history ceiling down for a fast integration regression.
        # This is the same production predicate, not a 1024-row execution.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            initial = replay.checkpoint_digest_fixture()
            gate = Gate(Path(root) / "gate.db", authority, initial=initial)
            with replay.guarded_transaction_fixture(gate) as tx:
                ack = tx.execute_fixture("buy", BUY)
                fill = tx.execute_fixture("fill", FILL)
                for i in range(4):
                    tx.execute_fixture("mark-%d" % i, EXIT)
                predecessor = tx.checkpoint_digest()
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 6)
            with replay.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), predecessor)
                self.assertEqual(tx.try_execute_archive_fixture("buy", BUY),
                                 (True, ack))
            self.assertEqual(gate.state(), (2, predecessor, None))
            cold = store(path, **config)
            sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
            close = cmd("advance", {"SPY": "33.33"},
                        "2026-11-30T15:02:00+00:00")
            with cold.guarded_transaction_fixture(gate) as tx:
                admitted, receipt = tx.try_execute_archive_fixture("sell", sell)
                self.assertTrue(admitted and receipt["accepted"])
                # A mark with no fill cannot consume the last terminal slot.
                self.assertEqual(tx.try_execute_archive_fixture(
                    "no-fill", cmd("advance", {"SPY": "30.00"},
                                   "2026-11-30T15:01:00+00:00")), (False, None))
                admitted, result = tx.try_execute_archive_fixture("exit", close)
                self.assertTrue(admitted)
                self.assertEqual(len(result), 1)
                successor = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 8)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash,
                             D("99999.96"))
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("fill", FILL),
                                 (True, fill))
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), successor)
            self.assertEqual(gate.state(), (4, successor, None))

    def test_pending_buy_reserves_future_holding_and_terminal_slot(self):
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 4):
            authority = "a" * 64
            replay = store(Path(root) / "venue.db", max_events=8,
                           guarded_authority=authority, archive_sealed_fixture=True,
                           reserve_archive_exit_fixture=True)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                pin = tx.checkpoint_digest()
                self.assertEqual(tx.try_execute_archive_fixture(
                    "unrelated", cmd("advance", {}, "2026-11-30T15:00:00+00:00")),
                    (False, None))
                self.assertEqual(tx.checkpoint_digest(), pin)
                self.assertTrue(tx.try_execute_archive_fixture("fill", FILL)[0])
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 2)
            self.assertEqual(replay.inspect_fixture().positions()[0].qty, 3)

    def test_actual_history_ceiling_cancel_refusal_then_full_fill(self):
        # No patched ceiling or injected rows. This deliberately documents
        # cancellation/reprice as a remaining defect, not a safety guarantee.
        from alphora.broker.bounded_local_replay import MAX_ARCHIVED_HISTORY
        self.assertEqual(MAX_ARCHIVED_HISTORY, 1024)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=256, segment_events=128,
                          guarded_authority=authority, archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                ack = tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                for i in range(1020):
                    tx.execute_fixture("history-%d" % i, EXIT)
                predecessor = tx.checkpoint_digest()
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 1022)
            self.assertEqual(replay.inspect_fixture().positions()[0].qty, 3)
            sell = cmd("dispatch", "sell", "SPY", "SELL", 3, "33.33")
            with replay.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), predecessor)
                admitted, receipt = tx.try_execute_archive_fixture("sell", sell)
                self.assertTrue(admitted and receipt["accepted"])
                pending = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 1023)
            self.assertEqual(cold.checkpoint_digest_fixture(), pending)
            with cold.guarded_transaction_fixture(gate) as tx:
                cancel = cmd("cancel", receipt["broker_order_id"])
                self.assertEqual(tx.try_execute_archive_fixture("cancel", cancel),
                                 (False, None))
                self.assertEqual(tx.try_execute_archive_fixture(
                    "no-fill", cmd("advance", {"SPY": "30.00"},
                                   "2026-11-30T15:02:00+00:00")), (False, None))
                self.assertEqual(tx.checkpoint_digest(), pending)
            self.assertEqual(len(cold.inspect_fixture().open_orders()), 1)
            self.assertEqual(cold.inspect_fixture().positions()[0].qty, 3)
            with cold.guarded_transaction_fixture(gate) as tx:
                admitted, fills = tx.try_execute_archive_fixture(
                    "exit", cmd("advance", {"SPY": "33.33"},
                                "2026-11-30T15:03:00+00:00"))
                self.assertTrue(admitted)
                self.assertEqual(len(fills), 1)
                successor = tx.checkpoint_digest()
            reopened = store(path, **config)
            self.assertEqual(reopened.capacity_checkpoint_fixture()[0], 1024)
            self.assertEqual(reopened.checkpoint_digest_fixture(), successor)
            self.assertEqual(reopened.inspect_fixture().positions(), ())
            self.assertEqual(reopened.inspect_fixture().open_orders(), ())
            account = reopened.inspect_fixture().account_snapshot()
            self.assertEqual(account.cash, D("99999.96"))
            self.assertEqual(account.reserved_cash, D("0"))
            with reopened.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("buy", BUY),
                                 (True, ack))
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), successor)

    def test_one_replacement_preserves_terminal_slot_and_replays_receipt(self):
        # Reduced total cap; legacy actual-cap regression above stays unchanged.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          reserve_one_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                for i in range(3):
                    tx.execute_fixture("mark-%d" % i, EXIT)
                pin = tx.checkpoint_digest()
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), pin)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 6)
            old_id = sell["broker_order_id"]
            command = cmd("replace_sell_v1", old_id, "replacement", "33.33")
            cold = store(path, **config)
            with cold.guarded_transaction_fixture(gate) as tx:
                receipt = tx.execute_fixture("replace", command)
                self.assertEqual(receipt["cancel"]["status"], "CANCELLED")
                self.assertTrue(receipt["dispatch"]["accepted"])
                self.assertNotEqual(receipt["dispatch"]["broker_order_id"], old_id)
                pin = tx.checkpoint_digest()
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 7)
            cold = store(path, **config)
            self.assertEqual(cold.checkpoint_digest_fixture(), pin)
            venue = cold.inspect_fixture()
            self.assertEqual(venue.order_status(old_id).status, "CANCELLED")
            self.assertEqual(len(venue.open_orders()), 1)
            self.assertEqual(venue.open_orders()[0].qty, 3)
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("replace", command),
                                 (True, receipt))
                self.assertEqual(tx.checkpoint_digest(), pin)
                self.assertEqual(tx.try_execute_archive_fixture("extra", cmd(
                    "advance", {"SPY": "30.00"}, "2026-11-30T15:02:00+00:00")),
                                 (False, None))
                fills = tx.execute_fixture("exit", cmd(
                    "advance", {"SPY": "33.33"}, "2026-11-30T15:03:00+00:00"))
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0]["broker_order_id"],
                                 receipt["dispatch"]["broker_order_id"])
                successor = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 8)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().open_orders(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash,
                             D("99999.96"))
            self.assertEqual(cold.inspect_fixture().account_snapshot().reserved_cash, D(0))

    def test_actual_history_ceiling_one_replacement(self):
        # Exercise the unpatched total-history ceiling and genuine sealed rows.
        from alphora.broker.bounded_local_replay import MAX_ARCHIVED_HISTORY
        self.assertEqual(MAX_ARCHIVED_HISTORY, 1024)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=256, segment_events=128,
                          guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          reserve_one_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                for i in range(1019):
                    tx.execute_fixture("mark-%d" % i, EXIT)
                pin = tx.checkpoint_digest()
                self.assertEqual(tx.try_execute_archive_fixture("extra", EXIT),
                                 (False, None))
                self.assertEqual(tx.checkpoint_digest(), pin)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 1022)
            old_id = sell["broker_order_id"]
            command = cmd("replace_sell_v1", old_id, "replacement", "33.33")
            cold = store(path, **config)
            with cold.guarded_transaction_fixture(gate) as tx:
                receipt = tx.execute_fixture("replace", command)
                self.assertEqual(receipt["cancel"]["status"], "CANCELLED")
                self.assertTrue(receipt["dispatch"]["accepted"])
                self.assertNotEqual(receipt["dispatch"]["broker_order_id"], old_id)
                pin = tx.checkpoint_digest()
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 1023)
            cold = store(path, **config)
            self.assertEqual(cold.checkpoint_digest_fixture(), pin)
            venue = cold.inspect_fixture()
            self.assertEqual(venue.order_status(old_id).status, "CANCELLED")
            self.assertEqual(len(venue.open_orders()), 1)
            self.assertEqual(venue.open_orders()[0].qty, 3)
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("replace", command),
                                 (True, receipt))
                self.assertEqual(tx.checkpoint_digest(), pin)
                self.assertEqual(tx.try_execute_archive_fixture("extra", cmd(
                    "advance", {"SPY": "30.00"}, "2026-11-30T15:02:00+00:00")),
                                 (False, None))
                fills = tx.execute_fixture("exit", cmd(
                    "advance", {"SPY": "33.33"}, "2026-11-30T15:03:00+00:00"))
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0]["broker_order_id"],
                                 receipt["dispatch"]["broker_order_id"])
                successor = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 1024)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().open_orders(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash,
                             D("99999.96"))
            self.assertEqual(cold.inspect_fixture().account_snapshot().reserved_cash, D(0))

    def test_failed_replacement_dispatch_preserves_original_sell(self):
        # Inject a venue refusal only after the actual detached cancellation.
        # The guarded provider must roll back and retain its pending fence.
        import sqlite3
        from types import SimpleNamespace
        from alphora.broker.paper import PaperBrokerAdapter

        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          reserve_one_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                for i in range(3):
                    tx.execute_fixture("mark-%d" % i, EXIT)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
                predecessor = tx.checkpoint_digest()
            old_id = sell["broker_order_id"]
            prior_capacity = replay.capacity_checkpoint_fixture()
            prior = replay.inspect_fixture()
            original_dispatch = PaperBrokerAdapter.dispatch
            observed = []

            def refuse_replacement(venue, request, *, client_order_id):
                if client_order_id == "replacement":
                    observed.append(venue.order_status(old_id).status)
                    return SimpleNamespace(accepted=False, reason="INJECTED_REFUSAL")
                return original_dispatch(venue, request,
                                         client_order_id=client_order_id)

            with patch.object(PaperBrokerAdapter, "dispatch", refuse_replacement):
                with self.assertRaisesRegex(
                        ValueError, "REPLAY_REPLACEMENT_DISPATCH_FAILED"):
                    with replay.guarded_transaction_fixture(gate) as tx:
                        tx.execute_fixture("replace", cmd(
                            "replace_sell_v1", old_id, "replacement", "33.33"))
            self.assertEqual(observed, ["CANCELLED"])
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture(), prior_capacity)
            self.assertEqual(cold.checkpoint_digest_fixture(), predecessor)
            after = cold.inspect_fixture()
            self.assertEqual(after.account_snapshot(), prior.account_snapshot())
            self.assertEqual(after.positions(), prior.positions())
            self.assertEqual(after.open_orders(), prior.open_orders())
            self.assertEqual(after.order_status(old_id).status, "ACCEPTED")
            self.assertIsNone(after.order_by_client("replacement"))
            self.assertEqual(gate.state()[:2], (1, predecessor))
            self.assertIsNotNone(gate.state()[2])
            with sqlite3.connect(path) as db:
                for table in ("events", "archive_events"):
                    self.assertIsNone(db.execute(
                        "SELECT operation FROM " + table + " WHERE operation=?",
                        ("replace",)).fetchone())
            with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
                with cold.guarded_transaction_fixture(gate):
                    self.fail("unresolved replacement admitted after restart")


    def test_second_replacement_with_spare_capacity_retains_pending_fence(self):
        # Negative control: one replacement per generation is not a
        # repeatable protective-exit protocol, even with spare history.
        # Never treat this fixture's pending fence as recovery authority.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          reserve_one_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
                receipt = tx.execute_fixture("replace", cmd(
                    "replace_sell_v1", sell["broker_order_id"],
                    "replacement", "35.00"))
                predecessor = tx.checkpoint_digest()
            self.assertEqual(replay.capacity_checkpoint_fixture()[0], 4)
            prior = replay.inspect_fixture()
            replacement_id = receipt["dispatch"]["broker_order_id"]
            self.assertEqual(prior.order_status(replacement_id).status,
                             "ACCEPTED")
            with self.assertRaisesRegex(ValueError,
                                        "REPLAY_REPLACEMENT_NOT_AVAILABLE"):
                with replay.guarded_transaction_fixture(gate) as tx:
                    tx.try_execute_archive_fixture("second-reprice", cmd(
                        "replace_sell_v1", replacement_id,
                        "replacement-two", "33.33"))
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 4)
            self.assertEqual(cold.checkpoint_digest_fixture(), predecessor)
            after = cold.inspect_fixture()
            self.assertEqual(after.account_snapshot(), prior.account_snapshot())
            self.assertEqual(after.positions(), prior.positions())
            self.assertEqual(after.open_orders(), prior.open_orders())
            self.assertIsNone(after.order_by_client("replacement-two"))
            self.assertEqual(gate.state()[:2], (1, predecessor))
            self.assertIsNotNone(gate.state()[2])
            with self.assertRaisesRegex(ValueError, "ADMISSION_BLOCKED"):
                with cold.guarded_transaction_fixture(gate):
                    self.fail("pending second reprice admitted after restart")

    def test_repeat_replacement_uses_only_spare_history_and_preserves_exit(self):
        # New enrollment, no migration, no authenticated recovery claim.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 7):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          allow_repeat_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("fill", FILL)
                sell = tx.execute_fixture("sell", cmd(
                    "dispatch", "sell", "SPY", "SELL", 3, "40.00"))
            old_id = sell["broker_order_id"]
            historical = []
            for i, price in enumerate(("38.00", "35.00", "33.33")):
                replay = store(path, **config)
                command = cmd("replace_sell_v1", old_id, "reprice-%d" % i, price)
                operation = "replace-%d" % i
                with replay.guarded_transaction_fixture(gate) as tx:
                    accepted, receipt = tx.try_execute_archive_fixture(operation, command)
                    self.assertTrue(accepted)
                    self.assertEqual(receipt["cancel"]["status"], "CANCELLED")
                    self.assertTrue(receipt["dispatch"]["accepted"])
                historical.append((operation, command, receipt))
                self.assertEqual(replay.inspect_fixture().order_status(old_id).status,
                                 "CANCELLED")
                old_id = receipt["dispatch"]["broker_order_id"]
            cold = store(path, **config)
            before = cold.inspect_fixture()
            pin = cold.checkpoint_digest_fixture()
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 6)
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture(
                    "over-budget", cmd("replace_sell_v1", old_id, "fourth", "33.33")),
                    (False, None))
                for operation, command, receipt in historical:
                    self.assertEqual(tx.try_execute_archive_fixture(operation, command),
                                     (True, receipt))
                self.assertEqual(tx.checkpoint_digest(), pin)
            self.assertIsNone(gate.state()[2])
            after = cold.inspect_fixture()
            self.assertEqual(after.account_snapshot(), before.account_snapshot())
            self.assertEqual(after.positions(), before.positions())
            self.assertEqual(after.open_orders(), before.open_orders())
            self.assertIsNone(after.order_by_client("fourth"))
            close = cmd("advance", {"SPY": "33.33"}, "2026-11-30T15:02:00+00:00")
            with cold.guarded_transaction_fixture(gate) as tx:
                accepted, fills = tx.try_execute_archive_fixture("exit", close)
                self.assertTrue(accepted)
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0]["broker_order_id"], old_id)
                successor = tx.checkpoint_digest()
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 7)
            self.assertEqual(cold.checkpoint_digest_fixture(), successor)
            venue = cold.inspect_fixture()
            self.assertEqual(venue.positions(), ())
            self.assertEqual(venue.open_orders(), ())
            self.assertEqual(venue.account_snapshot().cash, D("99999.96"))
            self.assertEqual(venue.account_snapshot().reserved_cash, D(0))
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture("exit", close),
                                 (True, fills))
                self.assertEqual(tx.checkpoint_digest(), successor)

    def test_repeat_replacement_requires_distinct_enrollment(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "venue.db"
            config = dict(guarded_authority="a" * 64,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True)
            for invalid in (1, None, "true"):
                with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_REPEAT_REPLACEMENT_POLICY"):
                    store(path, **config, allow_repeat_replacement_fixture=invalid)
            with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_REPEAT_REPLACEMENT_POLICY"):
                store(path, **config, reserve_one_replacement_fixture=True,
                      allow_repeat_replacement_fixture=True)
            with self.assertRaisesRegex(ValueError, "INVALID_REPLAY_REPEAT_REPLACEMENT_POLICY"):
                store(path, allow_repeat_replacement_fixture=True)
            store(path, **config, reserve_one_replacement_fixture=True).enroll_new()
            with self.assertRaisesRegex(ValueError, "REPLAY_ENROLLMENT_MISMATCH"):
                store(path, **config, allow_repeat_replacement_fixture=True).inspect_fixture()

    def test_repeat_budget_nonmarketable_multi_symbol_exit(self):
        # Negative control: terminal slots are not a marketability guarantee.
        # Two independent holdings; one can settle while the other is stranded
        # at its old limit. No synthetic price improvement or fence clearing.
        with tempfile.TemporaryDirectory() as root, patch(
                "alphora.broker.bounded_local_replay.MAX_ARCHIVED_HISTORY", 8):
            path = Path(root) / "venue.db"
            authority = "a" * 64
            config = dict(max_events=8, guarded_authority=authority,
                          archive_sealed_fixture=True,
                          reserve_archive_exit_fixture=True,
                          allow_repeat_replacement_fixture=True)
            replay = store(path, **config)
            replay.enroll_new()
            gate = Gate(Path(root) / "gate.db", authority,
                        initial=replay.checkpoint_digest_fixture())
            with replay.guarded_transaction_fixture(gate) as tx:
                tx.execute_fixture("buy", BUY)
                tx.execute_fixture("buy-qqq", cmd(
                    "dispatch", "buy-qqq", "QQQ", "BUY", 2, "20.00"))
                fills = tx.execute_fixture("buy-both", cmd(
                    "advance", {"SPY": "33.33", "QQQ": "20.00"},
                    "2026-11-30T15:00:00+00:00"))
                self.assertEqual(len(fills), 2)
                spy = tx.execute_fixture("sell-spy", cmd(
                    "dispatch", "sell-spy", "SPY", "SELL", 3, "40.00"))
                qqq = tx.execute_fixture("sell-qqq", cmd(
                    "dispatch", "sell-qqq", "QQQ", "SELL", 2, "20.00"))
                accepted, receipt = tx.try_execute_archive_fixture(
                    "replace-spy", cmd("replace_sell_v1",
                                       spy["broker_order_id"], "spy-new", "35.00"))
                self.assertTrue(accepted)
                spy_id = receipt["dispatch"]["broker_order_id"]
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 6)
            first_exit = cmd("advance", {"SPY": "30.00", "QQQ": "20.00"},
                             "2026-11-30T15:01:00+00:00")
            with cold.guarded_transaction_fixture(gate) as tx:
                accepted, fills = tx.try_execute_archive_fixture("qqq-exit", first_exit)
                self.assertTrue(accepted)
                self.assertEqual(len(fills), 1)
                self.assertEqual(fills[0]["broker_order_id"], qqq["broker_order_id"])
                pin = tx.checkpoint_digest()
            cold = store(path, **config)
            prior = cold.inspect_fixture()
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 7)
            self.assertEqual(prior.account_snapshot().cash, D("99899.95"))
            self.assertEqual([(p.symbol, p.qty) for p in prior.positions()],
                             [("SPY", 3)])
            self.assertEqual(prior.order_status(spy_id).status, "ACCEPTED")
            with cold.guarded_transaction_fixture(gate) as tx:
                self.assertEqual(tx.try_execute_archive_fixture(
                    "lower-limit", cmd("replace_sell_v1", spy_id, "spy-lower",
                                       "30.00")), (False, None))
                self.assertEqual(tx.try_execute_archive_fixture(
                    "still-unmarketable", cmd("advance", {"SPY": "30.00"},
                                              "2026-11-30T15:02:00+00:00")),
                                 (False, None))
                self.assertEqual(tx.try_execute_archive_fixture("qqq-exit", first_exit),
                                 (True, fills))
                self.assertEqual(tx.checkpoint_digest(), pin)
            self.assertIsNone(gate.state()[2])
            cold = store(path, **config)
            after = cold.inspect_fixture()
            self.assertEqual(cold.checkpoint_digest_fixture(), pin)
            self.assertEqual(after.account_snapshot(), prior.account_snapshot())
            self.assertEqual(after.positions(), prior.positions())
            self.assertEqual(after.open_orders(), prior.open_orders())
            self.assertIsNone(after.order_by_client("spy-lower"))
            # Only a genuinely executable asserted mark can complete this
            # fixture's last full-fill slot; no claim that such a mark arrives.
            with cold.guarded_transaction_fixture(gate) as tx:
                accepted, final = tx.try_execute_archive_fixture(
                    "spy-exit", cmd("advance", {"SPY": "35.00"},
                                    "2026-11-30T15:03:00+00:00"))
                self.assertTrue(accepted)
                self.assertEqual(len(final), 1)
                self.assertEqual(final[0]["broker_order_id"], spy_id)
            cold = store(path, **config)
            self.assertEqual(cold.capacity_checkpoint_fixture()[0], 8)
            self.assertEqual(cold.inspect_fixture().positions(), ())
            self.assertEqual(cold.inspect_fixture().open_orders(), ())
            self.assertEqual(cold.inspect_fixture().account_snapshot().cash,
                             D("100004.93"))
