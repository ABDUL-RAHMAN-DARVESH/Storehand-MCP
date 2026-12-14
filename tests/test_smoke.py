import storehand_mcp
from storehand_mcp.server import mcp


def test_package_imports():
    assert storehand_mcp.__version__ == "0.1.0"
    assert mcp is not None
