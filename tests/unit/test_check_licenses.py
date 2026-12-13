"""Tests for the dependency license gate in scripts/check_licenses.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[2] / "scripts" / "check_licenses.py"
_spec = importlib.util.spec_from_file_location("check_licenses", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_licenses = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_licenses)


def _pkg(expression: str = "UNKNOWN", classifier: str = "UNKNOWN", metadata: str = "UNKNOWN"):
    return {
        "Name": "demo",
        "Version": "1.0",
        "License-Expression": expression,
        "License-Classifier": classifier,
        "License-Metadata": metadata,
    }


@pytest.mark.parametrize(
    "pkg",
    [
        _pkg(expression="GPL-3.0-or-later"),
        _pkg(expression="AGPL-3.0-only"),
        _pkg(classifier="GNU General Public License v3 (GPLv3)"),
        _pkg(metadata="GNU General Public License"),
        _pkg(metadata="\n  GNU AFFERO GENERAL PUBLIC LICENSE\n  Version 3\n"),
        # An LGPL part must not excuse a GPL part next to it.
        _pkg(expression="LGPL-2.1-only AND GPL-2.0-only"),
        # A pasted text must not hide what the classifier says.
        _pkg(classifier="GNU General Public License v2 (GPLv2)", metadata="Copyright\nAll rights"),
    ],
)
def test_strong_copyleft_is_blocked(pkg) -> None:
    assert check_licenses.strong_copyleft(pkg) is not None


@pytest.mark.parametrize(
    "pkg",
    [
        _pkg(expression="MIT"),
        _pkg(expression="LGPL-3.0-only"),
        _pkg(classifier="GNU Lesser General Public License v3 (LGPLv3)"),
        _pkg(metadata="GNU Library General Public License"),
        _pkg(),
    ],
)
def test_permissive_and_lgpl_pass(pkg) -> None:
    assert check_licenses.strong_copyleft(pkg) is None


def test_gpl_named_inside_a_pasted_license_text_is_not_a_declaration() -> None:
    text = "BSD 3-Clause License\n\nCopyright (c) 2008\n\nBundled code is GPL-compatible.\n"
    pkg = _pkg(classifier="BSD License", metadata=text)

    assert check_licenses.strong_copyleft(pkg) is None
    assert check_licenses.declared_licenses(pkg) == ["BSD License", "BSD 3-Clause License"]


def test_main_fails_and_names_the_blocked_package(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        check_licenses, "_dependency_licenses", lambda: [_pkg(expression="GPL-3.0-only")]
    )

    assert check_licenses.main() == 1
    assert "demo: GPL-3.0-only" in capsys.readouterr().out
