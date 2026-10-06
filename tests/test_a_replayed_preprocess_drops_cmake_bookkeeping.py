"""A replayed Fortran PREPROCESS step drops CMAKE'S OWN dependency bookkeeping.

A CMake build records a Fortran unit's preprocess step as two commands joined
by ``&&``:

    gfortran -E <src> -o <pp> && cmake -E cmake_ninja_depends --tdi=... --ddi=...

The second reads a ``FortranDependInfo.json`` that CMake's Fortran TARGETS
write at configure time, and records the module/`include` edges it finds.  A
flat replay has no targets — every unit is an ``add_custom_command`` — so that
file is never written and the step dies:

    CMake Error: -E cmake_ninja_depends failed to parse
    FortranDependInfo.json*  Syntax error: value, object or array expected

The replay declares its dependency edges explicitly (``deps``, from ``uses``)
and never reads the ``.ddi``, so the bookkeeping half is dropped and the
preprocess half is kept VERBATIM — the reason `preprocess` is replayed at all
is the defines and flags that live on that edge alone.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake, _replay_step
from alcorpora.private_protocol import TREE, CompileEntry, Protocol

_CWD = f'{TREE}/obj'

_GFORTRAN = ("/usr/bin/x86_64-linux-gnu-gfortran-13 -cpp -O2 -E "
             f"'{TREE}/src/caxpby.f' -o '{TREE}/obj/caxpby.f-pp.f'")
_BOOKKEEPING = ("/usr/bin/cmake -E cmake_ninja_depends "
                "--tdi=BLAS/SRC/CMakeFiles/blas_obj.dir/FortranDependInfo.json "
                "--lang=Fortran --src=a --out=a --dep=a --obj=a --ddi=a")


def _protocol(preprocess: str) -> Protocol:
    return Protocol(
        compilation=[CompileEntry(
            directory=_CWD, file=f'{TREE}/src/caxpby.f', output='caxpby.f.o',
            stem='caxpby', language='fortran', preprocess=preprocess,
            command=f'gfortran -fpreprocessed -c caxpby.f-pp.f -o caxpby.f.o')],
        comment='replay-step fixture')


def test_the_bookkeeping_step_is_dropped():
    out = _replay_step(f'{_GFORTRAN} && {_BOOKKEEPING}', '/tmp/tree')
    assert 'cmake_ninja_depends' not in out, out
    assert 'gfortran' in out and '-E' in out, out


def test_a_preprocess_without_bookkeeping_is_untouched():
    cmd = 'gfortran -cpp -E a.f -o a.f-pp.f'
    assert _replay_step(cmd, '/tmp/tree') == cmd


def test_the_emitted_command_has_no_bookkeeping(tmp_path: Path):
    """The generated CMakeLists carries the preprocessor, not the parse error."""
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(_protocol(f'{_GFORTRAN} && {_BOOKKEEPING}'), tree=tree)
    text = (tree / 'CMakeLists.txt').read_text()
    assert 'cmake_ninja_depends' not in text, text
    assert '-E' in text, text
