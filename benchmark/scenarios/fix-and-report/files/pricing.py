"""Checkout prices for the shop."""


def final_price(price, discount_percent=0, quantity=1):
    """Price for `quantity` items after a percentage discount (10 means 10% off), rounded to paise."""
    if quantity < 1:
        raise ValueError("quantity must be at least 1")
    subtotal = price * quantity
    discount = subtotal * discount_percent
    return round(subtotal - discount, 2)
