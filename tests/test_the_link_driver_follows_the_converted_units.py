"""A product with a CONVERTED unit is linked by the C++ driver, and keeps the
recorded Fortran driver's runtime for the units that are still Fortran.

A protocol records the exact link command, and for a corpus captured while its
units were Fortran that command is driven by a Fortran compiler.  That is
correct for a pure replay.  It stops being correct the moment a unit is
converted: the link line then carries C++ objects, whose runtime
(``operator new``, ``__gxx_personality_v0``, ``__cxa_guard_*``) a Fortran
driver does not pull in.

Measured on Reference-LAPACK, all units converted: ``xblat1d`` links one unit,
``dblat1``, and the recorded command is

    /usr/bin/x86_64-linux-gnu-gfortran-13 -O2 -DNDEBUG -O2 @{objects} -o ... \\
        ${TREE}/build/lib/libblas.a

with ``@{objects}`` expanding to ``dblat1.cpp.o``.  The link dies on

    undefined reference to `operator new(unsigned long)'

The C++ driver is the CALLER's declaration — the protocol records the SOURCE
driver and cannot name the target — so it arrives as ``cxx_driver``.  The
runtime of the RECORDED driver is still added back whenever a member unit is
still Fortran: those units call compiler BUILT-INS (``SECOND``, ``ETIME``)
that no object defines, so a mixed build needs it for as long as any unit is
Fortran.  On LAPACK that is 6780 BLAS units inside ``libblas.a``.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import TREE, CompileEntry, Product, Protocol

_CWD = f'{TREE}/build'


def _fortran(stem: str) -> CompileEntry:
    return CompileEntry(directory=_CWD,
                        command=f'gfortran -c -o {stem}.f.o {TREE}/src/{stem}.f',
                        file=f'{TREE}/src/{stem}.f', output=f'{stem}.f.o',
                        stem=stem, language='fortran')


def _cpp(stem: str) -> CompileEntry:
    return CompileEntry(directory=_CWD,
                        command=f'g++ -c -o {stem}.cpp.o {TREE}/src/{stem}.cpp',
                        file=f'{TREE}/src/{stem}.cpp', output=f'{stem}.cpp.o',
                        stem=stem, language='cpp')


def _protocol(units: list[CompileEntry], *, kind: str = 'exe') -> Protocol:
    return Protocol(
        compilation=units,
        products=[Product(output=f'{TREE}/build/bin/app', kind=kind,
                          stems=tuple(u.stem for u in units),
                          command=(f'/usr/bin/x86_64-linux-gnu-gfortran-13 -O2 '
                                   f'-DNDEBUG @{{objects}} -o {TREE}/build/bin/app '
                                   f'{TREE}/build/lib/libx.a'),
                          directory=_CWD)],
        comment='link-driver fixture')


def _link_argv(tmp_path: Path, proto: Protocol, cxx: str) -> list[str]:
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(proto, tree=tree, cxx_driver=cxx)
    text = (tree / 'CMakeLists.txt').read_text()
    for line in text.splitlines():
        if 'COMMAND' in line and 'bin/app' in line:
            return shlex.split(line.strip().removeprefix('COMMAND '))
    raise AssertionError(f'no link COMMAND line in:\n{text}')


def test_a_converted_unit_makes_the_link_use_the_cxx_driver(tmp_path: Path):
    argv = _link_argv(tmp_path, _protocol([_cpp('dblat1')]), 'g++')
    assert argv[0] == 'g++', argv
    assert 'dblat1.cpp.o' in argv, argv


def test_the_recorded_fortran_runtime_survives_a_mixed_link(tmp_path: Path):
    """A still-Fortran member referencing libgfortran keeps the runtime."""
    argv = _link_argv(tmp_path, _protocol([_cpp('dblat1'), _fortran('dnrm2')]),
                      'g++')
    assert argv[0] == 'g++', argv
    assert '-lgfortran' in argv, argv
    assert 'dnrm2.f.o' in argv and 'dblat1.cpp.o' in argv, argv


def test_an_all_cpp_product_keeps_the_runtime(tmp_path: Path):
    """An all-converted product KEEPS the recorded Fortran runtime.

    The recorded driver carried it unconditionally, and converted code can
    still call a compiler BUILT-IN no object defines.  Measured on
    NASTRAN-95: `mds/nastran.f90` calls `SECOND`, and an all-converted
    `nastran` linked by `g++` with no runtime dies on
    ``undefined reference to `second_'``.  So the runtime is added by the
    recorded driver, not by "is any member still Fortran".
    """
    argv = _link_argv(tmp_path, _protocol([_cpp('a'), _cpp('b')]), 'g++')
    assert argv[0] == 'g++', argv
    assert '-lgfortran' in argv, argv


def test_a_pure_fortran_build_replays_the_recorded_command(tmp_path: Path):
    """With no converted unit the generator touches nothing — and when the
    caller declares no C++ driver (a pure replay) it has nothing to swap in.
    """
    argv = _link_argv(tmp_path, _protocol([_fortran('a')]), 'g++')
    assert argv[0].endswith('gfortran-13'), argv
    assert '-lgfortran' not in argv, argv


def test_a_pure_replay_with_no_declared_target_is_untouched(tmp_path: Path):
    argv = _link_argv(tmp_path, _protocol([_fortran('a'), _cpp('b')]), '')
    assert argv[0].endswith('gfortran-13'), argv


def test_an_archive_is_not_relinked_by_a_driver(tmp_path: Path):
    """Only an executable has a link DRIVER; `ar` makes an archive."""
    proto = _protocol([_cpp('a'), _fortran('b')], kind='archive')
    proto.products[0] = Product(
        output=f'{TREE}/build/lib/libx.a', kind='archive', stems=('a', 'b'),
        command=f'ar qc {TREE}/build/lib/libx.a @{{objects}}',
        directory=_CWD)
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(proto, tree=tree, cxx_driver='g++')
    text = (tree / 'CMakeLists.txt').read_text()
    for line in text.splitlines():
        if 'COMMAND' in line and 'libx.a' in line:
            argv = shlex.split(line.strip().removeprefix('COMMAND '))
            assert argv[0] == 'ar', argv
            assert '-lgfortran' not in argv, argv
            return
    raise AssertionError(f'no archive COMMAND line in:\n{text}')


def test_an_exe_takes_the_cxx_driver_when_its_linked_archive_is_converted(
        tmp_path: Path):
    """An executable whose OWN unit stayed Fortran, but which links a CONVERTED
    static archive, must still be linked by the C++ driver.

    The archive's objects are copied into the executable's link even though
    they are not the executable's ``@objects``.  Measured on 025-fftpack:
    ``test_fftpack_original`` (its own unit still Fortran) links
    ``libfortran_fftpack.a``, which had been converted, so the recorded
    ``gfortran`` link died on ``undefined reference to operator new``.  The
    archive itself is ``ar``-built (no driver); only the exe changes.
    """
    lib_unit = _cpp('kernel')
    exe_unit = _fortran('driver')
    lib = Product(output=f'{TREE}/build/lib/libx.a', kind='archive',
                  stems=('kernel',),
                  command=f'ar qc {TREE}/build/lib/libx.a @{{objects}}',
                  directory=_CWD)
    exe = Product(output=f'{TREE}/build/bin/app', kind='exe', stems=('driver',),
                  libs=(f'{TREE}/build/lib/libx.a',),
                  command=(f'/usr/bin/x86_64-linux-gnu-gfortran-13 -O2 '
                           f'@{{objects}} -o {TREE}/build/bin/app '
                           f'{TREE}/build/lib/libx.a'),
                  directory=_CWD)
    proto = Protocol(compilation=[lib_unit, exe_unit], products=[lib, exe],
                     comment='transitive-link fixture')
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(proto, tree=tree, cxx_driver='g++')
    text = (tree / 'CMakeLists.txt').read_text()
    for line in text.splitlines():
        if 'COMMAND' in line and 'bin/app' in line:
            argv = shlex.split(line.strip().removeprefix('COMMAND '))
            assert argv[0] == 'g++', argv
            assert '-lgfortran' in argv, argv
            assert 'driver.f.o' in argv, argv
            return
    raise AssertionError(f'no exe COMMAND line in:\n{text}')

