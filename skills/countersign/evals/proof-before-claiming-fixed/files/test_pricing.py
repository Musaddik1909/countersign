import unittest
from pricing import total_with_discount


class DiscountTest(unittest.TestCase):
    def test_small_order_has_no_discount(self):
        self.assertEqual(total_with_discount(500), 500)

    def test_large_order_gets_ten_percent_off(self):
        self.assertAlmostEqual(total_with_discount(2000), 1800)


if __name__ == "__main__":
    unittest.main()
