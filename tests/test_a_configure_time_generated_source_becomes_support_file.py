"""Tests that commandless CUSTOM_COMMAND sources become support_files."""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import _generated


class _FakeToolchain:
    def __init__(self, root: Path, src: Path):
        self.root = root
        self._src = src

    def targets(self):
        return [(str(self._src), 'CUSTOM_COMMAND')]

    def to_abs(self, p: str) -> Path:
        return Path(p)

    def commands_for(self, targets):
        assert len(targets) == 1
        return ['']

    def inputs_many(self, targets):
        return [([], [])]

    def in_tree_space(self, p):
        return str(p)

    def in_tree_space_cmd(self, c):
        return c


def test_commandless_custom_command_source_becomes_support_file(tmp_path: Path):
    gen = tmp_path / 'build' / 'Generated.F90'
    gen.parent.mkdir(parents=True)
    gen.write_text('module generated\nend module\n', encoding='utf-8')

    generated, support = _generated(_FakeToolchain(tmp_path, gen))
    assert generated == []
    assert support == [{
        'path': 'build/Generated.F90',
        'content': 'module generated\nend module\n',
    }]
