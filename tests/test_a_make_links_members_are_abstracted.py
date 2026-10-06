"""A make build's member objects are abstracted to ``@{objects}``.

A link or archive command from a make build names its members the way the
Makefile spelled them — bare, relative to the directory the command runs in:

    ar crs libnastran.a a42a8.o a82int.o adr.o ...
    gfortran -o nastran.exe nastran.f90 bldpk.o ../bd/dpdcbd.o

Those are the objects the CAPTURE build made.  A generated build puts the
objects where ITS rule says (``obj/mis/a42a8.o``, re-spelled from the units it
selected), so a verbatim replay of the bare name resolves to nothing and `ar`
reports only "No such file or directory" (measured: NASTRAN-95's archive, and
so every executable that links it).

The ninja backend already abstracts its members to ``@{objects}`` (see
``extract._abstract_objects``); the make backend did not, so an all-make
corpus was the one shape the abstraction never reached.  These pin both the
abstraction and the two traps the make spelling sets:

* a member that appears in ANOTHER directory as ``../dir/x.o`` is re-spelled
  to ``${TREE}/dir/x.o`` by ``in_tree_space_cmd`` while a bare one stays bare,
  so the spelling to match is the POST-re-rooting one, not the raw relative
  one;
* make members are SHORT bare names, so ``d.o`` is a substring of ``dl.o`` —
  a substring replace corrupts the token it sits in.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from alcorpora.onboard.make_extract import extract_make_protocol

_PH = '@{objects}'


def _root(tmp_path: Path) -> Path:
    """A minimal two-directory make build: an archive and an executable.

    ``mis`` archives bare members (``lib.o d.o dl.o`` — ``d.o`` inside
    ``dl.o`` is the collision).  ``mds`` links a source, a bare object and a
    CROSS-directory object (``../mis/d.o``), which is the spelling
    ``in_tree_space_cmd`` re-roots but a bare one does not.
    """
    root = tmp_path / 'proj'
    (root / 'mis').mkdir(parents=True)
    (root / 'mds').mkdir(parents=True)
    (root / 'mds' / 'main.f').write_text('      PROGRAM P\n      END\n')
    (root / 'mds' / 'da.f').write_text('      END\n')
    for name in ('lib', 'd', 'dl'):
        (root / 'mis' / f'{name}.f').write_text('      END\n')
    (root / 'mis' / 'Makefile').write_text(
        'FC = gfortran\n'
        'all: libnastran.a\n'
        'libnastran.a: lib.o d.o dl.o\n'
        '\tar crs $@ $^\n'
        '%.o: %.f\n'
        '\t$(FC) -c -o $@ $<\n')
    (root / 'mds' / 'Makefile').write_text(
        'FC = gfortran\n'
        'all: main.exe\n'
        'main.exe: main.f da.o ../mis/d.o\n'
        '\t$(FC) -o $@ $^\n'
        'da.o: da.f\n'
        '\t$(FC) -c -o $@ $<\n'
        '../mis/d.o: ../mis/d.f\n'
        '\t$(FC) -c -o $@ $<\n')
    return root


def _products(root: Path):
    proto = extract_make_protocol(root, tree_root=root)
    return {Path(p.output).name: p for p in proto.products}


def test_archive_members_collapse_to_one_placeholder(tmp_path):
    prod = _products(_root(tmp_path))
    arch = prod.get('libnastran.a')
    assert arch is not None, list(prod)
    cmd = arch.command or ''
    assert cmd.count(_PH) == 1, cmd
    assert cmd.endswith(_PH + ' '), cmd


def test_a_member_that_is_a_substring_of_another_is_not_corrupted(tmp_path):
    """``d.o`` sits inside ``dl.o``; a substring replace would break the token.

    The old `replace(spell, …)` collapsed ``dl.o`` into ``d@{objects}``-style
    garbage.  Whole-token matching is what keeps ``dl.o`` a member of its own.
    """
    cmd = _products(_root(tmp_path))['libnastran.a'].command or ''
    assert _PH in cmd
    # No half-token anywhere: every token either IS the placeholder or holds
    # no fragment of it.
    for tok in cmd.split():
        assert tok == _PH or '@' not in tok, tok


def test_a_cross_directory_member_is_abstracted_too(tmp_path):
    """``../mis/d.o`` is re-spelled to ``${TREE}/mis/d.o`` before matching.

    Matching the raw relative spelling leaves it behind as an operand of a
    file the replay never made — the half-abstracted link line measured on
    NASTRAN-95.
    """
    exe = _products(_root(tmp_path)).get('main.exe')
    assert exe is not None, 'no main.exe product'
    cmd = exe.command or ''
    assert cmd.count(_PH) == 1, cmd
    leftovers = [t for t in cmd.split()
                 if t.endswith('.o') and not t.startswith('-')]
    assert not leftovers, (leftovers, cmd)


def test_a_make_compile_names_its_source_by_an_absolute_path(tmp_path):
    """`gfortran -c -o d.o d.f` (cwd ``mis/``) is re-spelled to the SOURCE.

    A make build compiles a source it names RELATIVELY, in the directory the
    Makefile runs in.  A generated build of any tree that is not that
    directory finds no ``d.f`` there — the sources live in the checkout the
    entry's own ``file`` already names.  The ninja backend re-spells the
    operand for exactly this reason; the make backend must too.

    Measured: NASTRAN-95's origin build (a Fortran tree built from the same
    protocol), ``f951: Fatal Error: Cannot open file 'adri.f'`` on every unit.
    """
    root = _root(tmp_path)
    proto = extract_make_protocol(root, tree_root=root)
    checked = 0
    for e in proto.compilation:
        for tok in shlex.split(e.command):
            if tok.endswith(('.f', '.f90', '.c', '.cpp')):
                assert tok.startswith('/'), (
                    f'{e.stem}: source operand {tok!r} is relative — a build '
                    f'in another tree cannot open it\n  {e.command}')
                checked += 1
    assert checked, 'no compile source operand was checked — empty assertion'
