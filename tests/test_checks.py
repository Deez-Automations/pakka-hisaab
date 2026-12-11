"""DEMO DATA ONLY: every name below is made up."""

import copy
import unittest

from pakka.checks import FAILED, UNVERIFIABLE, VERIFIED, check_parchi
from pakka.numwords import english_words_to_int, int_to_roman_urdu, pk_digits

# Same shape as a real Ravi Road supplier bill, with fake party names.
GOOD = {
    "party": "M/S Demo Traders (DEMO)",
    "lines": [
        {"desc": "Bags PPCO with UV and Laser", "qty": 10, "rate": 18500, "amount": 185000},
        {"desc": "Bags Crystal", "qty": 6, "rate": 16200, "amount": 97200},
    ],
    "total": 282200,
    "total_in_words": "Two Lac Eighty Two Thousand Two Hundred Only",
    "payments": [{"method": "deposit", "to": "Fake Poly Pvt Ltd (DEMO)", "amount": 282200}],
    "balance": "Nil",
}

# Transporter bilti shape: charges with no qty/rate.
BILTI = {
    "lines": [
        {"desc": "kiraya", "amount": 900},
        {"desc": "mazdoori", "amount": 500},
        {"desc": "local kiraya", "amount": 50},
    ],
    "total": 1450,
}


class ChecksTest(unittest.TestCase):
    def test_good_bill_verified(self):
        v = check_parchi(GOOD)
        self.assertEqual(v.status, VERIFIED, [f.detail for f in v.findings])
        self.assertEqual(v.checks_passed, 5)

    def test_misread_rate_caught(self):
        p = copy.deepcopy(GOOD)
        p["lines"][0]["rate"] = 15800  # AI misreads 18500
        v = check_parchi(p)
        self.assertEqual(v.status, FAILED)
        self.assertEqual(v.failures[0].field, "lines[0]")

    def test_misread_total_caught_by_words(self):
        p = copy.deepcopy(GOOD)
        p["total"] = 288200
        v = check_parchi(p)
        self.assertEqual(v.status, FAILED)
        self.assertIn("words_match", {f.check for f in v.failures})

    def test_short_deposit_caught(self):
        p = copy.deepcopy(GOOD)
        p["payments"][0]["amount"] = 280000  # staff wrote Nil but deposit is short
        v = check_parchi(p)
        self.assertEqual(v.status, FAILED)
        self.assertEqual(v.failures[0].check, "payments_balance")

    def test_unreadable_amount_fails(self):
        p = copy.deepcopy(GOOD)
        p["lines"][1]["amount"] = None
        self.assertEqual(check_parchi(p).status, FAILED)

    def test_bilti_verified(self):
        self.assertEqual(check_parchi(BILTI).status, VERIFIED)

    def test_single_line_no_total_unverifiable(self):
        v = check_parchi({"lines": [{"desc": "daana", "amount": 5000}]})
        self.assertEqual(v.status, UNVERIFIABLE)  # one line = total, nothing to cross-check
        v = check_parchi({"lines": [{"desc": "a", "amount": 5000}, {"desc": "b", "amount": 100}]})
        self.assertEqual(v.status, FAILED)  # two lines, no readable total
        v = check_parchi({"lines": [], "total": 5000})
        self.assertEqual(v.status, UNVERIFIABLE)

    def test_string_amounts(self):
        p = copy.deepcopy(GOOD)
        p["total"] = "2,82,200/-"
        self.assertEqual(check_parchi(p).status, VERIFIED)


class NumWordsTest(unittest.TestCase):
    def test_english(self):
        self.assertEqual(english_words_to_int("Two Lac Eighty Two Thousand Two Hundred Only"), 282200)
        self.assertEqual(english_words_to_int("One Crore Five Lakh"), 10_500_000)
        self.assertEqual(english_words_to_int("Rupees Nine Hundred Fifty only"), 950)
        self.assertIsNone(english_words_to_int("Two Lac Banana"))

    def test_roman_urdu(self):
        self.assertEqual(int_to_roman_urdu(314600), "teen lakh chaudah hazaar chhe sau")
        self.assertEqual(int_to_roman_urdu(16200), "solah hazaar do sau")
        self.assertEqual(int_to_roman_urdu(1450), "ek hazaar chaar sau pachaas")
        self.assertEqual(int_to_roman_urdu(25), "pachchees")

    def test_pk_digits(self):
        self.assertEqual(pk_digits(282200), "2,82,200")
        self.assertEqual(pk_digits(10500000), "1,05,00,000")
        self.assertEqual(pk_digits(950), "950")


if __name__ == "__main__":
    unittest.main()
