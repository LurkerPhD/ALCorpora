"""A path inside a comma-joined `-Wl,` option is spelled like any other.

A CMake link edge carries the directories the product loads from at run time
as an rpath, and it writes them the way the linker takes them — as one flag
whose value is a comma-separated list:

    gfortran ... @{objects} -o '${TREE}/build/bin/jf_test_01' \
        -Wl,-rpath,<build>/lib '${TREE}/build/lib/libjsonfortran.so.9.3.1'

The `-o` and the explicit library on the same line ARE re-rooted; the rpath
was not, because the token does not begin with a spelling the speller knows
and contains no `/` until three commas in — so it fell through to "leave it
alone" and the CORPUS path stayed absolute in the protocol.  Measured: a
corpus re-admitted with the current code kept 53 such paths (016) and 10 (018)
while the sibling placeholder count on the same lines was complete.

The rule is the same one the `-I<dir>` prefixes already follow: the flag is
the program's argument syntax, not part of the path, so it is held back and
the PATH is spelled on its own.  `-Wl,` is the linkeditor's own comma list,
and more than one element of it can be a path (`-Wl,-rpath,<dir>` and
`-Wl,-rpath-link,<dir>` both name directories).

What must NOT change: a `-Wl,` element that is not a path (`--as-needed`,
`-z,relro`, `--build-id=sha1`) is left byte-for-byte, and outside the corpus
or tree a path keeps its absolute spelling exactly as a bare operand would.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import Toolchain
from alcorpora.tree_anchor import CORPUS, TREE


def _tc(tmp_path: Path) -> Toolchain:
    """An out-of-source build: the tree holds what it produces, the corpus is
    the sibling checkout the build only READS (the CMake case)."""
    root = (tmp_path / 'tree').resolve()
    root.mkdir()
    corpus = (tmp_path / 'corpus').resolve()
    (corpus / 'build' / 'lib').mkdir(parents=True)
    tc = Toolchain(build=root, root=root)
    tc.produced = frozenset()
    tc.corpus_root = corpus
    return tc


def test_an_rpath_under_the_corpus_travels_with_it(tmp_path: Path):
    """The measured case: the rpath names the build's OWN lib dir."""
    tc = _tc(tmp_path)
    lib = Path(tc.corpus_root) / 'build' / 'lib'
    cmd = f'gfortran a.o -o out -Wl,-rpath,{lib} libx.so'
    got = tc.in_tree_space_cmd(cmd, directory=Path(tc.build))
    assert str(lib) not in got, (
        'the rpath kept the corpus\'s absolute path:\n  ' + got)
    assert f'-Wl,-rpath,{CORPUS}/build/lib' in got, (
        'the rpath was not spelled against the corpus:\n  ' + got)


def test_an_rpath_link_under_the_tree_is_spelled_against_the_tree(tmp_path: Path):
    """A produced directory in the rpath is the replay's own."""
    tc = _tc(tmp_path)
    libdir = Path(tc.build) / 'build' / 'lib'
    libdir.mkdir(parents=True)
    tc.produced = frozenset({str(libdir)})
    cmd = f'gfortran -o out -Wl,-rpath-link,{libdir} a.o'
    got = tc.in_tree_space_cmd(cmd, directory=Path(tc.build))
    assert f'-Wl,-rpath-link,{TREE}/build/lib' in got, got


def test_a_non_path_wl_element_is_left_alone(tmp_path: Path):
    """`--as-needed` is an option, not a path — the flag stays byte-for-byte."""
    tc = _tc(tmp_path)
    cmd = 'gfortran -o out -Wl,--as-needed,-z,relro a.o'
    assert tc.in_tree_space_cmd(cmd, directory=Path(tc.build)) == cmd


def test_a_wl_path_outside_corpus_and_tree_stays_absolute(tmp_path: Path):
    """The linker's own library directory belongs to the MACHINE, so it keeps
    its absolute spelling — spelling it against the corpus would point the
    replay at a directory the corpus never had."""
    tc = _tc(tmp_path)
    system = Path('/usr/lib/x86_64-linux-gnu')
    cmd = f'gfortran -o out -Wl,-rpath,{system} a.o'
    got = tc.in_tree_space_cmd(cmd, directory=Path(tc.build))
    assert f'-Wl,-rpath,{system}' in got, got
