"""Money as integer minor units. Floats are refused: amounts travel as strings."""
from decimal import Decimal, InvalidOperation

_EXPONENTS = {"JPY": 0, "KRW": 0, "USDC": 6, "USDT": 6}


def exponent(currency: str) -> int:
    code = str(currency).strip().upper()
    if not code.isalnum() or not 3 <= len(code) <= 5:
        raise ValueError(f"Invalid currency code: {currency!r}")
    return _EXPONENTS.get(code, 2)


def to_minor(amount, currency: str) -> int:
    """'19.99' USD -> 1999. Rejects floats, NaN and precision the currency cannot hold."""
    if isinstance(amount, (float, bool)):
        raise TypeError("Pass amounts as strings, e.g. \"19.99\"")
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation:
        raise ValueError(f"Invalid amount: {amount!r}") from None
    if not value.is_finite():
        raise ValueError(f"Invalid amount: {amount!r}")
    exp = exponent(currency)
    scaled = value.scaleb(exp)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{amount} has more than {exp} decimals for {currency.upper()}")
    return int(scaled)


def fmt(minor: int, currency: str) -> str:
    exp = exponent(currency)
    return f"{Decimal(int(minor)).scaleb(-exp):.{exp}f} {currency.upper()}"


def plain(minor: int, currency: str) -> str:
    """Amount without the currency code, for JSON: 1999 -> '19.99'."""
    exp = exponent(currency)
    return f"{Decimal(int(minor)).scaleb(-exp):.{exp}f}"
