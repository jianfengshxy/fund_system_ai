import importlib


def test_lowercase_api_namespace_aliases_legacy_api_package():
    lower_root = importlib.import_module("src.api")
    upper_root = importlib.import_module("src.API")
    lower_module = importlib.import_module("src.api.trade.fee")

    assert lower_root is upper_root
    assert lower_module.__file__ is not None
    assert "/src/API/trade/fee.py" in lower_module.__file__.replace("\\", "/")
    assert hasattr(lower_module, "getFee")
