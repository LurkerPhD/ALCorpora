"""A product's link line takes its objects from the UNITS THE BUILD SELECTED.

A protocol's product carries the recorded link command, and the objects it
names are the units that went into it.  A build that converts its units one at
a time — the reason this generator exists — changes which OBJECT each unit
produces: a flipped stem's `.f.o` is not the `.cpp.o` it now writes.  A command
spelling its objects as literal paths would therefore keep naming the Fortran
objects of units that no longer compile as Fortran, and the link would fail on
a file the build never made.

So the command spells them `@{objects}` and the generator expands that from the
SELECTED protocol: the units the build under generation actually contains, each
contributing the object its own chosen form's command writes.  The expansion is
`${TREE}`-relative where the command's working directory owns the path and
absolute otherwise, matching how CMake hands a command its operands.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import TREE, CompileEntry, Product, Protocol

_CWD = f'{TREE}/build'


def _protocol(*, cpp_second: bool = False) -> Protocol:
    """Two units, a link command that names its objects by placeholder.

    With *cpp_second* the second unit is already the C++ form of the same stem
    (as a flipped build hands it over), so its object is `s1.cpp.o`.
    """
    units = [
        CompileEntry(directory=_CWD, command=f'gcc -c -o s0.o {TREE}/src/s0.c',
                     file=f'{TREE}/src/s0.c', output='s0.o', stem='s0',
                     language='c'),
        CompileEntry(directory=_CWD,
                     command=f'gcc -c -o s1.o {TREE}/src/s1.c',
                     file=f'{TREE}/src/s1.c', output='s1.o', stem='s1',
                     language='c'),
    ]
    if cpp_second:
        units[1] = CompileEntry(directory=_CWD,
                                command=f'g++ -c -o s1.cpp.o {TREE}/src/s1.cpp',
                                file=f'{TREE}/src/s1.cpp', output='s1.cpp.o',
                                stem='s1', language='cpp')
    return Protocol(
        compilation=units,
        products=[Product(output=f'{TREE}/bin/app', kind='exe',
                          stems=('s0', 's1'),
                          command=f'gcc @{{objects}} -o {TREE}/bin/app',
                          directory=_CWD)],
        comment='object-placeholder fixture')


def _cmake(tmp_path: Path, proto: Protocol) -> str:
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(proto, tree=tree)
    return (tree / 'CMakeLists.txt').read_text()


def _link_line(text: str) -> str:
    for line in text.splitlines():
        if 'COMMAND' in line and 'gcc' in line and 'bin/app' in line:
            return line
    raise AssertionError(f'no link COMMAND line in:\n{text}')


def test_the_placeholder_reaches_the_object_files(tmp_path: Path):
    proto = _protocol()
    assert proto.products[0].command.startswith('gcc @{objects}')

    line = _link_line(_cmake(tmp_path, proto))
    assert 's0.o' in line and 's1.o' in line, line
    assert '@{objects}' not in line, 'the placeholder must be expanded'


def test_the_objects_are_the_SELECTED_forms(tmp_path: Path):
    """A flipped unit contributes its C++ object, not the Fortran one."""
    line = _link_line(_cmake(tmp_path, _protocol(cpp_second=True)))
    assert 's1.cpp.o' in line, line
    assert 's1.o' not in line.replace('s1.cpp.o', ''), line


def test_the_objects_are_spelled_relative_to_the_working_directory(tmp_path: Path):
    """The link runs in `directory`; a relative operand is spelled from there.

    The output path stays `${TREE}`-absolute (its own `-o` operand), but the
    OBJECT operands the placeholder stands for are relative to the working
    directory — a bare `s0.o`, exactly what the generator's own link line
    carries and what the recorded command's relative operands resolve against.
    """
    import shlex
    line = _link_line(_cmake(tmp_path, _protocol()))
    argv = shlex.split(line.strip().removeprefix('COMMAND '))
    objs = [a for a in argv if a.endswith('.o')]
    assert objs == ['s0.o', 's1.o'], argv
    assert not any(a.startswith(str(tmp_path)) for a in objs), objs


def test_a_command_without_the_placeholder_passes_through(tmp_path: Path):
    proto = _protocol()
    proto.products[0] = Product(
        output=f'{TREE}/bin/app', kind='exe', stems=('s0', 's1'),
        command=f'gcc {TREE}/build/s0.o -o {TREE}/bin/app', directory=_CWD)
    line = _link_line(_cmake(tmp_path, proto))
    assert 's0.o' in line and '@{objects}' not in line, line
