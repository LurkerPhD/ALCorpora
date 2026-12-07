"""Tests that generated commands with leading `cd <dir> &&` resolve relative outputs against `<dir>`."""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import _generated


class _CdFakeToolchain:
    def __init__(self, root: Path, sub_out: Path):
        self.root = root
        self._out = sub_out
        self.seen_dirs: list[Path | None] = []

    def targets(self):
        return [(str(self._out), 'CUSTOM_COMMAND')]

    def to_abs(self, p: str) -> Path:
        return Path(p)

    def commands_for(self, targets):
        assert len(targets) == 1
        sub_dir = self._out.parent.parent
        return [f"cd '{sub_dir}' && gen_tool > T/out.inc"]

    def inputs_many(self, targets):
        return [([], [])]

    def in_tree_space(self, p):
        return str(p)

    def in_tree_space_cmd(self, c, directory: Path | None = None):
        self.seen_dirs.append(directory)
        return c


def test_generated_command_resolves_cd_directory(tmp_path: Path):
    sub_out = tmp_path / 'build' / 'sub' / 'T' / 'out.inc'
    sub_out.parent.mkdir(parents=True)
    tc = _CdFakeToolchain(tmp_path, sub_out)
    generated, support = _generated(tc)
    assert support == []
    assert len(generated) == 1
    assert tc.seen_dirs == [tmp_path / 'build' / 'sub']
