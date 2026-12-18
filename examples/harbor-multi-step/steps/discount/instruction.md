Add `discounted(amount, code)` to `/app/shop/prices.py`. The discount codes and their percentages are in `/app/codes.json`. A code takes its percentage off orders of 5000 cents or more, rounded down to a whole cent. Smaller orders, and unknown codes, pay the full amount.

`with_tax` must keep working.
