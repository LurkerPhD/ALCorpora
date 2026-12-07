"""Tests that corpus-copied support files use `copy_from` and relative scripts resolve."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import capture_support_files
from alcorpora.private_protocol import Protocol


def test_copied_corpus_files_use_copy_from_and_relative_scripts_resolve(tmp_path: Path):
    corpus = tmp_path / 'corpus'
    proj = corpus / 'proj'
    tests_src = proj / 'tests'
    case_src = tests_src / '01'
    case_src.mkdir(parents=True)
    runner = tests_src / 'run.py'
    runner.write_text('print("ok")\n', encoding='utf-8')
    data_src = case_src / 'input.dat'
    data_src.write_bytes(b'\x00\x01\x02data')

    build = proj / 'build'
    build_tests = build / 'tests'
    case_build = build_tests / '01'
    case_build.mkdir(parents=True)
    (build_tests / 'run.py').write_text(runner.read_text(), encoding='utf-8')
    (case_build / 'CTestTestfile.cmake').write_text('# ctest\n', encoding='utf-8')
    (case_build / 'input.dat').write_bytes(data_src.read_bytes())
    (case_build / 'output.log').write_text('generated\n', encoding='utf-8')

    tests = [{
        'name': 't1',
        'command': ['python3', '../run.py'],
        'working_directory': '${TREE}/build/tests/01',
    }]
    got = capture_support_files(tests, build, proj, corpus_root=corpus)
    assert got == [
        {'path': 'build/tests/01/input.dat', 'copy_from': '${CORPUS}/proj/tests/01/input.dat'},
        {'path': 'build/tests/run.py', 'copy_from': '${CORPUS}/proj/tests/run.py'},
    ]

    proto = Protocol(support_files=got)
    cmake_path = flat_cmake(proto, tree=tmp_path / 'replay', corpus=corpus)
    cmake = Path(cmake_path).read_text(encoding='utf-8')
    assert 'configure_file(' in cmake
    assert 'COPYONLY)' in cmake
