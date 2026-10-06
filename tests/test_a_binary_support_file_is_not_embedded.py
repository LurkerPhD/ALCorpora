"""A BINARY file a test reads is not a support file — it cannot be embedded.

`capture_support_files` records files a registered test READS, as CONTENT, so
the generated CMakeLists can re-materialise them with `file(WRITE [[...]])`.
That content is written as a CMake BRACKET argument, and a NUL byte ends a
bracket argument at CMake's lexer — so one binary file poisons the whole
generated CMakeLists with a parse error that names no cause.

The trigger is not exotic: a project that builds in-source leaves its own
build products in the tree (a `.gcda` coverage file, an object), and a test
command that names one of those paths under the tree hands it to this reader.
Measured on a corpus whose in-source native build wrote a `.gcda` into the
tree: the replay died at configure time with `Parse error. Function missing
ending ")"`, and the offending argument held the coverage data.

Text is the only thing that can be re-materialised as CMake source, so a file
that cannot be decoded is left out — the same treatment a non-input gets.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.private_protocol import TREE
from alcorpora.onboard.extract import capture_support_files


def _read_by_a_test(*names: str) -> list[dict]:
    """A test registration whose command reads each of *names* under ${TREE}."""
    return [{'command': ['python', *(f'{TREE}/{n}' for n in names)]}]


def test_a_binary_file_is_not_captured(tmp_path: Path):
    tree = tmp_path / 'tree'
    tree.mkdir()
    (tree / 'run.py').write_text('print(1)\n')
    (tree / 'cover.gcda').write_bytes(b'\x00\x01\x02\x03not text\x00')

    got = capture_support_files(_read_by_a_test('run.py', 'cover.gcda'),
                                tmp_path / 'build', tree)
    paths = {f['path'] for f in got}
    assert 'run.py' in paths, paths
    assert 'cover.gcda' not in paths, (
        'a binary file embedded as a CMake bracket argument ends the argument '
        'at its first NUL and breaks the generated file')


def test_an_undecodable_file_is_not_captured(tmp_path: Path):
    tree = tmp_path / 'tree'
    tree.mkdir()
    # No NUL, but not valid UTF-8 — still not CMake source.
    (tree / 'latin1.in').write_bytes(b'caf\xe9\n')

    got = capture_support_files(_read_by_a_test('latin1.in'),
                                tmp_path / 'build', tree)
    assert 'latin1.in' not in {f['path'] for f in got}


def test_a_text_file_is_still_captured(tmp_path: Path):
    tree = tmp_path / 'tree'
    tree.mkdir()
    (tree / 'params.in').write_text('alpha\nbeta\n')

    got = capture_support_files(_read_by_a_test('params.in'),
                                tmp_path / 'build', tree)
    assert {f['path'] for f in got} == {'params.in'}
    assert got[0]['content'] == 'alpha\nbeta\n'
