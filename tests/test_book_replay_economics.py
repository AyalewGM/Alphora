"""Economic replay regression; not an authenticated multi-session journal."""
import unittest
from decimal import Decimal as D

from alphora.reservations import _BookReplay


class BookReplayEconomicsTests(unittest.TestCase):
    def test_fee_inclusive_partial_exit_reentry(self):
        book = _BookReplay()
        book.buy("SPY", 100, D("100"), D("1.00"))
        book.sell("SPY", 40, D("110"), D(".40"), D("4000.40"))
        book.buy("SPY", 50, D("120"), D(".50"))
        book.sell("SPY", 30, D("125"), D(".30"), D("3273.03"))
        cash = D("100000") - book.spent_cash + book.sold_cash
        self.assertEqual(cash, D("92147.80"))
        self.assertEqual(book.holdings, {"SPY": (80, D("8728.07"))})
        self.assertEqual(book.realized, D("875.87"))
        self.assertEqual(cash + book.holdings["SPY"][1],
                         D("100000") + book.realized)

    def test_grouped_replay_cannot_accept_chronological_retired_basis(self):
        book = _BookReplay()
        book.buy("SPY", 100, D("100"), D("1.00"))
        book.buy("SPY", 50, D("120"), D(".50"))
        before = (book.holdings.copy(), book.spent_cash, book.sold_cash,
                  book.realized)
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            book.sell("SPY", 40, D("110"), D(".40"), D("4000.40"))
        self.assertEqual((book.holdings, book.spent_cash, book.sold_cash,
                          book.realized), before)

    def test_full_exit_reentry_does_not_reuse_retired_basis(self):
        book = _BookReplay()
        book.buy("SPY", 100, D("100"), D("1"))
        book.sell("SPY", 100, D("110"), D("1"), D("10001"))
        self.assertEqual(book.holdings, {})
        book.buy("SPY", 100, D("120"), D("1"))
        self.assertEqual(book.holdings, {"SPY": (100, D("12001"))})
        self.assertEqual(book.realized, D("998"))

    def test_sell_before_acquisition_rejected_without_mutation(self):
        book = _BookReplay()
        with self.assertRaisesRegex(ValueError, "BOOK_STATE_CORRUPT"):
            book.sell("SPY", 1, D("100"), D("0"), D("99"))
        self.assertEqual(book.holdings, {})
        self.assertEqual((book.spent_cash, book.sold_cash, book.realized),
                         (D(0), D(0), D(0)))
