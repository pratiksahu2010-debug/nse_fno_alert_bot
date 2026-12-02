"""Regression tripwires for the signal-only broker boundary.

These checks are intentionally static: CI must fail if an order-execution
adapter or call path is accidentally added to the application package.
"""
import ast
from pathlib import Path
import re

from app.config import Settings


APP_ROOT = Path(__file__).resolve().parents[2] / "app"
FORBIDDEN_ORDER_NAMES = {
    "place_order",
    "placeorder",
    "modify_order",
    "modifyorder",
    "cancel_order",
    "cancelorder",
    "submit_order",
    "submitorder",
    "create_order",
    "createorder",
    "execute_order",
    "executeorder",
    "exit_order",
    "exitorder",
    "order_place",
    "orderplace",
}
ORDER_ENDPOINT = re.compile(
    r"/(?:v[0-9]+/)?(?:orders?(?:/|$)|place[-_]order|modify[-_]order|cancel[-_]order)",
    re.IGNORECASE,
)


def _application_python_files():
    return sorted(APP_ROOT.rglob("*.py"))


def test_application_defines_no_order_execution_methods_or_calls():
    violations = []
    for path in _application_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.lower() in FORBIDDEN_ORDER_NAMES:
                    violations.append(f"{path}: defines {node.name}")
            elif isinstance(node, ast.Call):
                function = node.func
                name = (
                    function.attr if isinstance(function, ast.Attribute)
                    else function.id if isinstance(function, ast.Name)
                    else ""
                )
                if name.lower() in FORBIDDEN_ORDER_NAMES:
                    violations.append(f"{path}: calls {name}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if ORDER_ENDPOINT.search(node.value):
                    violations.append(f"{path}: contains order endpoint {node.value!r}")

    assert not violations, "Signal-only safety boundary violated:\n" + "\n".join(violations)


def test_live_runtime_uses_upstox_only_and_has_no_dhan_import():
    runtime_source = (APP_ROOT / "runtime.py").read_text(encoding="utf-8")
    main_source = (APP_ROOT / "main.py").read_text(encoding="utf-8")

    assert "UpstoxClient" in runtime_source
    assert "Dhan" not in runtime_source
    assert "dhan" not in runtime_source.lower()
    assert "Dhan" not in main_source
    assert "dhan" not in main_source.lower()


def test_signal_suite_remains_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_SIGNAL_SUITE", raising=False)
    settings = Settings(_env_file=None)
    assert settings.enable_signal_suite is False
