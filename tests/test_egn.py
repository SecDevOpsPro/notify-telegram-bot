import pytest

from notify_bot.egn import is_egn


@pytest.mark.parametrize("value", ["7501010010", "0041010002", "0021010008"])
def test_valid_egn(value):
    assert is_egn(value)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "750101001",  # too short
        "75010100a0",  # not all digits
        "7501010011",  # bad checksum
        "1234567890",  # month 34 is no valid encoded month
        "7502300010",  # 30 February
    ],
)
def test_invalid_egn(value):
    assert not is_egn(value)
