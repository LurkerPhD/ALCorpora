"""Tests that regex test properties preserve backslash escapes in flat_cmake."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import Protocol


def test_regex_test_property_preserves_backslashes(tmp_path: Path):
    proto = Protocol(
        tests=[{
            'name': 'extra_args',
            'command': ['${TREE}/build/extra_args.x'],
            'properties': {
                'PASS_REGULAR_EXPRESSION': r'\(2 tests\)',
                'FAIL_REGULAR_EXPRESSION': [r'error:\s+\d+', r'fatal'],
            },
        }],
    )
    cmake_path = flat_cmake(proto, tree=tmp_path / 'replay', corpus=tmp_path / 'corpus')
    cmake = Path(cmake_path).read_text(encoding='utf-8')
    assert r'PASS_REGULAR_EXPRESSION "\\(2 tests\\)"' in cmake
    assert r'FAIL_REGULAR_EXPRESSION "error:\\s+\\d+;fatal"' in cmake
