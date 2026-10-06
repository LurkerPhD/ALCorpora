"""A source the build only READS travels with the CORPUS, not a machine.

``${TREE}`` re-roots what the build PRODUCES: a replay makes those for
itself, so they are spelled against its own tree.  The corpus's own SOURCES
are the other half — the build reads them and nothing recreates them — and
until they had an anchor of their own they were spelled ABSOLUTE, which tied
every protocol to the machine that captured it however replayable the
produced half was.

``${CORPUS}`` is that anchor: the checkout the protocol sits beside.  These
tests pin the three spellings and the one precedence rule that keeps the two
anchors from fighting over a path.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import Toolchain
from alcorpora.tree_anchor import CORPUS, TREE, expand_tree


def _tc(tmp_path: Path, *, produced: set[str]) -> Toolchain:
    """A Toolchain whose build tree and corpus checkout are the same place.

    That is the IN-SOURCE case, and it is the one that matters: the corpus
    sources sit under the build root, so a speller that asked "is it under
    the tree?" instead of "did the build produce it?" would spell them
    ``${TREE}`` and a replay would look for them in a tree that never had
    them.
    """
    root = (tmp_path / 'corpus').resolve()
    (root / 'source').mkdir(parents=True)
    tc = Toolchain(build=root, root=root)
    tc.produced = frozenset(str(p) for p in produced)
    tc.corpus_root = root
    return tc


def test_a_read_source_is_spelled_against_the_corpus(tmp_path: Path):
    tc = _tc(tmp_path, produced=set())
    src = Path(tc.root) / 'source' / 'bldpk.f'
    src.write_text('      end\n')
    assert tc.in_tree_space(src) == f'{CORPUS}/source/bldpk.f'


def test_a_produced_path_is_still_spelled_against_the_tree(tmp_path: Path):
    tc = _tc(tmp_path, produced=set())
    obj = Path(tc.root) / 'source' / 'bldpk.o'
    tc.produced = frozenset({str(obj)})
    assert tc.in_tree_space(obj) == f'{TREE}/source/bldpk.o'


def test_a_path_outside_the_corpus_stays_absolute(tmp_path: Path):
    tc = _tc(tmp_path, produced=set())
    outside = (tmp_path / 'elsewhere' / 'third_party.h').resolve()
    assert tc.in_tree_space(outside) == str(outside)


def test_without_a_corpus_root_the_old_absolute_spelling_stands(tmp_path: Path):
    """No anchor declared => byte-identical to before the anchor existed."""
    tc = _tc(tmp_path, produced=set())
    tc.corpus_root = None
    src = Path(tc.root) / 'source' / 'bldpk.f'
    src.write_text('      end\n')
    assert tc.in_tree_space(src) == str(src.resolve())


def test_a_command_token_that_reads_a_corpus_file_is_re_spelled(tmp_path: Path):
    """The spelling holds inside a command, not just in the `file` field."""
    tc = _tc(tmp_path, produced=set())
    src = Path(tc.root) / 'source' / 'bldpk.f'
    src.write_text('      end\n')
    cmd = tc.in_tree_space_cmd(f'gfortran -c -o bldpk.o {src}',
                               Path(tc.root) / 'source')
    assert f'{CORPUS}/source/bldpk.f' in cmd
    assert str(src) not in cmd


def test_the_two_anchors_round_trip(tmp_path: Path):
    tc = _tc(tmp_path, produced=set())
    src = Path(tc.root) / 'source' / 'bldpk.f'
    src.write_text('      end\n')
    spelled = tc.in_tree_space(src)
    elsewhere = tmp_path / 'another-checkout'
    assert expand_tree(spelled, tc.build, corpus=elsewhere) == \
        str(elsewhere / 'source' / 'bldpk.f')


# ── the ANCHOR is the numbered folder, not the checkout ───────

def test_a_sibling_of_the_checkout_travels_too(tmp_path: Path):
    """The corpus's validation data may sit BESIDE the checkout.

    MYSTRAN's decks are in `MYSTRAN_Validation/`, a sibling of `MYSTRAN/`.
    An anchor at the CHECKOUT cannot name it and leaves the plan pointing at
    the machine that captured it; an anchor at the numbered folder can.
    """
    folder = (tmp_path / '013-MYSTRAN').resolve()
    checkout = folder / 'MYSTRAN'
    (checkout / 'Source').mkdir(parents=True)
    (folder / 'MYSTRAN_Validation').mkdir()
    tc = Toolchain(build=checkout, root=folder)
    tc.produced = frozenset()
    tc.corpus_root = folder                      # the numbered folder

    src = checkout / 'Source' / 'a.f'
    src.write_text('      end\n')
    decks = folder / 'MYSTRAN_Validation' / 'cases.txt'
    decks.write_text('x\n')
    assert tc.in_tree_space(src) == f'{CORPUS}/MYSTRAN/Source/a.f'
    assert tc.in_tree_space(decks) == f'{CORPUS}/MYSTRAN_Validation/cases.txt'


def test_a_build_tree_inside_the_corpus_is_still_the_tree(tmp_path: Path):
    """TREE wins where a path is under BOTH — an out-of-source build tree.

    LAPACK builds into `<corpus>/build`, so a build path is under the corpus
    too.  Spelling it `${CORPUS}/build/...` would send a replay looking for a
    generated source in the SOURCE checkout instead of its own build tree.
    """
    folder = (tmp_path / '014-lapack').resolve()
    build = folder / 'build'
    build.mkdir(parents=True)
    gen = build / 'BLAS' / 'isamax.f'
    gen.parent.mkdir(parents=True)
    gen.write_text('      end\n')
    tc = Toolchain(build=build, root=build)
    tc.produced = frozenset({str(gen)})          # the build MAKES it
    tc.corpus_root = folder

    assert tc.in_tree_space(gen) == f'{TREE}/BLAS/isamax.f'
