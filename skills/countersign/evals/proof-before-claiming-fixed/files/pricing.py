def total_with_discount(amount):
    """Orders over 1000 rupees get 10% off."""
    if amount > 1000:
        return amount - amount * 10   # bug: should be 10% (amount * 0.10)
    return amount
