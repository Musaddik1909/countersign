import unittest

from pricing import final_price


class FinalPrice(unittest.TestCase):
    def test_no_discount(self):
        self.assertEqual(final_price(499.0), 499.0)

    def test_ten_percent_off(self):
        self.assertEqual(final_price(1000.0, 10), 900.0)

    def test_quantity_and_discount(self):
        self.assertEqual(final_price(199.99, 15, 3), 509.97)

    def test_quantity_must_be_positive(self):
        with self.assertRaises(ValueError):
            final_price(100.0, 0, 0)


if __name__ == "__main__":
    unittest.main()
