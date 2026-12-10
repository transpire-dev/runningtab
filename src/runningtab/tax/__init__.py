"""Annual partnership tax readiness checks and schedule worksheets (Form 1065 & CA Form 568)."""


class TaxError(ValueError):
    """`tax.toml` is malformed, fails chart validation, or tax worksheets cannot be generated."""
