"""Tests that post-test outputs are skipped and large text support files use copy_from."""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import capture_support_files
from alcorpora.private_protocol import TREE


def test_post_test_files_are_excluded_when_pre_test_snapshot_is_given(tmp_path: Path):
    tree = tmp_path / 'tree'
    build = tree / 'build'
    test_dir = build / 'tests'
    test_dir.mkdir(parents=True)

    pre_input = test_dir / 'input.txt'
    pre_input.write_text('input\n', encoding='utf-8')
    post_output = test_dir / 'result.out'
    post_output.write_text('generated during test run\n', encoding='utf-8')

    tests = [{
        'name': 't1',
        'command': [f'{TREE}/build/tests/t1.x'],
        'working_directory': f'{TREE}/build/tests',
    }]
    got = capture_support_files(
        tests, build, tree,
        pre_test_files={pre_input.resolve()},
    )
    paths = {f['path'] for f in got}
    assert 'build/tests/input.txt' in paths
    assert 'build/tests/result.out' not in paths


def test_large_non_corpus_text_support_file_uses_copy_from(tmp_path: Path):
    tree = tmp_path / 'tree'
    build = tree / 'build'
    test_dir = build / 'tests'
    test_dir.mkdir(parents=True)

    large_txt = test_dir / 'fixture.txt'
    large_txt.write_text('A' * 300_000, encoding='utf-8')
    large_bin = test_dir / 'blob.bin'
    large_bin.write_bytes(b'\x00' * 300_000)

    tests = [{
        'name': 't1',
        'command': [f'{TREE}/build/tests/t1.x', 'fixture.txt', 'blob.bin'],
        'working_directory': f'{TREE}/build/tests',
    }]
    got = capture_support_files(tests, build, tree)
    assert got == [{
        'path': 'build/tests/fixture.txt',
        'copy_from': str(large_txt.resolve()),
    }]
