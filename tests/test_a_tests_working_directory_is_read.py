"""A test reads its data relative to the directory it RUNS in.

`capture_support_files` carries the files a registered test READS that neither
compiles nor generates — as CONTENT, because there is no command to replay and
reimplementing the derivation would be a second and worse implementation of
what already ran.  For a file the command NAMES that question is answered from
the argv; for a test's own DATA there is nothing to read it off, because the
path exists only in the sources of the test itself (`#define TEST_DIR_PATH
"inputs/"`, and then `inputs/<name>` and `inputs/<name>.expected`).

So the answer comes from the one directory the registration DOES state: the
one it runs in.  Everything a test reads by a relative path resolves against
that directory.

Measured, on a corpus whose 18 registered test programs read `<cwd>/inputs/*`:
21 files, 88 KB on disk — named by no command and no property.  The replay of
that protocol was green on 19 of 19 cases while the self-check still mirrored
the capture tree, and red on 11 of 15 assertions once the replay's tree was
empty, because nothing had put `inputs/` there.

What the directory's contents must NOT be made of is the other half.  A build
system's own directories hold its bookkeeping and its per-run OUTPUTS, and
carrying those would hand the replay a run it did not perform — the failure
`-DOUTPUT=` is already skipped for.  Measured: sweeping them whole pulled
21 MB of one corpus's own test results into a protocol.

A directory a registration fills FROM THE CORPUS is the same case once
removed: the corpus is the input, the registration that copies it is replayed,
so carrying the result would embed a copy of the corpus in the protocol.
Measured: one such directory, 6.8 MB in a single file, whose bracket argument
alone cost a replay 342.2 s of configure.  A directory the BUILD fills is NOT
that case — a replayed build's own export rules are the replay's and may write
nothing at all — and is carried.

Measured across the benchmark with these rules in place: 55 files, 1.14 MB in
all, the largest set being 21 files (a corpus whose replayed install step
exported nothing, so its installed package is carried rather than assumed).
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.private_protocol import CORPUS, TREE
from alcorpora.onboard.extract import capture_support_files


def _run_in(where: str) -> list[dict]:
    """A registration that runs in *where* (a ${TREE}-relative directory)."""
    return [{'command': [f'{TREE}/{where}/run'],
             'working_directory': f'{TREE}/{where}'}]


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / 'tree'
    (tree / 'build' / 'tests').mkdir(parents=True)
    return tree


def test_the_data_a_test_reads_beside_itself_is_carried(tmp_path: Path):
    tree = _tree(tmp_path)
    (tree / 'build' / 'tests' / 'inputs').mkdir()
    (tree / 'build' / 'tests' / 'inputs' / 'test1').write_text('{a: 1}\n')
    (tree / 'build' / 'tests' / 'inputs' / 'test1.expected').write_text('1\n')

    got = capture_support_files(_run_in('build/tests'),
                                tree / 'build', tree)
    assert {f['path'] for f in got} == {
        'build/tests/inputs/test1', 'build/tests/inputs/test1.expected'}


def test_the_build_systems_own_directories_are_not_swept(tmp_path: Path):
    tree = _tree(tmp_path)
    tests = tree / 'build' / 'tests'
    (tests / 'inputs').mkdir()
    (tests / 'inputs' / 'test1').write_text('{a: 1}\n')
    # The build's own bookkeeping, and a result file it wrote beside itself.
    (tests / 'CTestTestfile.cmake').write_text('add_test(...)\n')
    (tests / 'results.out').write_text('what the last run printed\n')
    (tests / 'CMakeFiles').mkdir()
    (tests / 'CMakeFiles' / 'install_manifest.txt').write_text('/x\n')

    got = capture_support_files(_run_in('build/tests'),
                                tree / 'build', tree)
    paths = {f['path'] for f in got}
    assert 'build/tests/inputs/test1' in paths, paths
    for unwanted in ('build/tests/CTestTestfile.cmake',
                     'build/tests/CMakeFiles/install_manifest.txt'):
        assert unwanted not in paths, (
            f'{unwanted} is the build\'s own, not something the test reads; '
            'carrying it embeds the build tree in the protocol')


def test_a_produced_file_is_not_carried(tmp_path: Path):
    tree = _tree(tmp_path)
    (tree / 'build' / 'tests' / 'inputs').mkdir()
    (tree / 'build' / 'tests' / 'inputs' / 'test1').write_text('{a: 1}\n')

    got = capture_support_files(
        _run_in('build/tests'), tree / 'build', tree,
        produced=[str(tree / 'build' / 'tests' / 'inputs' / 'test1')])
    assert {f['path'] for f in got} == set()


def test_a_working_directory_outside_the_tree_is_not_swept(tmp_path: Path):
    """A registration running in the corpus reads the corpus's own files,
    which step 3 of the role rule already sent to ``${CORPUS}``."""
    tree = _tree(tmp_path)
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    (outside / 'data.txt').write_text('x\n')

    got = capture_support_files(
        [{'command': ['run'], 'working_directory': str(outside)}],
        tree / 'build', tree)
    assert got == []


def test_a_directory_the_command_fills_from_the_corpus_is_left_to_it(tmp_path: Path):
    """Whatever a registration makes OUT OF THE CORPUS is made again by the
    replay that runs it, so carrying the result would embed a copy of the
    corpus in the protocol."""
    tree = _tree(tmp_path)
    tests = tree / 'build' / 'tests'
    copied = tests / 'copied'
    copied.mkdir()
    (copied / 'fixture.json').write_text('{"a": 1}\n')
    (tests / 'inputs').mkdir()
    (tests / 'inputs' / 'test1').write_text('{a: 1}\n')
    fixture = {'command': ['cmake', '-E', 'copy_directory',
                           f'{CORPUS}/data', f'{TREE}/build/tests/copied'],
               'working_directory': f'{TREE}/build/tests'}

    got = capture_support_files([fixture, *_run_in('build/tests')],
                                tree / 'build', tree)
    paths = {f['path'] for f in got}
    assert 'build/tests/inputs/test1' in paths, paths
    assert 'build/tests/copied/fixture.json' not in paths, (
        'the registration copies the corpus into that directory itself')


def test_a_directory_the_build_fills_is_carried(tmp_path: Path):
    """The other side of the same question, and the one that is not obvious:
    a directory a command fills with NO corpus among its inputs comes from
    the BUILD — and a replayed build's own rules are the replay's, so it may
    export nothing at all.  Measured: a corpus whose replayed install step
    printed 'Install configuration' and wrote no file, after which every
    registration that looks for the installed package found none."""
    tree = _tree(tmp_path)
    tests = tree / 'build' / 'tests'
    installed = tests / 'installed'
    (installed / 'lib').mkdir(parents=True)
    (installed / 'lib' / 'package.cmake').write_text('set(x 1)\n')
    fixture = {'command': ['cmake', '--install', f'{TREE}/build', '--prefix',
                           f'{TREE}/build/tests/installed'],
               'working_directory': f'{TREE}/build/tests'}

    got = capture_support_files([fixture], tree / 'build', tree)
    assert {f['path'] for f in got} == {'build/tests/installed/lib/package.cmake'}
