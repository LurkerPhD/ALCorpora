"""Tests that symlinked corpus directories in test working dirs replay."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import capture_support_files
from alcorpora.private_protocol import Protocol


def test_symlink_support_file_is_captured_and_replayed(tmp_path: Path):
    corpus = tmp_path / 'corpus'
    data_dir = corpus / 'tests' / 'data'
    data_dir.mkdir(parents=True)
    (data_dir / 'sample.bin').write_bytes(b'\x00\x01\x02')

    tree = tmp_path / 'tree'
    build = tree / 'build'
    test_dir = build / 'tests'
    test_dir.mkdir(parents=True)
    (test_dir / 'data').symlink_to(data_dir)

    tests = [{'name': 't1', 'working_directory': '${TREE}/build/tests'}]
    got = capture_support_files(tests, build, tree, corpus_root=corpus)
    assert got == [{'path': 'build/tests/data', 'symlink': '${CORPUS}/tests/data'}]

    proto = Protocol(support_files=got)
    cmake_path = flat_cmake(proto, tree=tmp_path / 'replay', corpus=corpus)
    cmake = Path(cmake_path).read_text(encoding='utf-8')
    assert 'file(CREATE_LINK "' in cmake
    assert 'tests/data" "' in cmake
    assert 'SYMBOLIC)' in cmake
