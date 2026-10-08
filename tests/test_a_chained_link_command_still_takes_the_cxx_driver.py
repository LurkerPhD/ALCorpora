"""A link command that is ONE SEGMENT of a shell chain is still relinked.

A build system does not always record a link as a bare command.  CMake wraps
it in the shell's no-op and appends the target's own post-link steps to the
same line, so the recorded command is a CHAIN:

    : && /usr/bin/x86_64-linux-gnu-gfortran-15 -O3 @{objects} -o .../dnsimp \\
        ... && cd .../build && /usr/bin/cmake -E copy .../testA.mtx testA.mtx

Measured on a real corpus's `TESTS/dnsimp` target.  The first segment is the
LINK; the rest is post-link work that has nothing to do with the compiler.

`_relink_with_cxx_driver` used to answer "does this command need a shell?" and
treat a YES as "leave it alone", which conflates HOW a command is delivered
(the shell reads it) with WHAT it contains (one segment of it is the link).
The chain therefore kept its Fortran driver, the link got C++ objects and no
C++ runtime, and the build died:

    dnsimp.cpp.o: undefined reference to symbol
        '_ZSt20__throw_length_errorPKc@@GLIBCXX_3.4'
    /usr/lib/.../libstdc++.so.6: error adding symbols:
        DSO missing from command line

The neighbouring single-command link of the same corpus WAS rewritten (it is
one command, so the whole-command path applies) — which is what made this
look like a corpus quirk rather than a shape the rewrite never handled.

The post-link steps must survive the rewrite: they are the product's own
commands, and a rewrite that kept only the first segment would build the
executable and silently stop doing the rest.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import TREE, CompileEntry, Product, Protocol

_CWD = f'{TREE}/build'
_GCC = '/usr/bin/x86_64-linux-gnu-gfortran-15'


def _cpp(stem: str) -> CompileEntry:
    return CompileEntry(directory=_CWD,
                        command=f'g++ -c -o {stem}.cpp.o {TREE}/src/{stem}.cpp',
                        file=f'{TREE}/src/{stem}.cpp', output=f'{stem}.cpp.o',
                        stem=stem, language='cpp')


def _fortran(stem: str) -> CompileEntry:
    return CompileEntry(
        directory=_CWD,
        command=f'{_GCC} -c -o {stem}.f.o {TREE}/src/{stem}.f',
        file=f'{TREE}/src/{stem}.f', output=f'{stem}.f.o', stem=stem,
        language='fortran')


#: The recorded link command, as a CHAIN: the shell's no-op, the link, the
#: target's post-link copy, and the closing no-op.
_CHAIN = (f': && {_GCC} -O3 @{{objects}} -o {TREE}/build/bin/app '
          f'{TREE}/build/lib/libx.a && cd {_CWD} '
          f'&& /usr/bin/cmake -E copy {TREE}/testA.mtx testA.mtx && :')


def _protocol(units: list[CompileEntry]) -> Protocol:
    return Protocol(
        compilation=units,
        products=[Product(output=f'{TREE}/build/bin/app', kind='exe',
                          stems=tuple(u.stem for u in units),
                          command=_CHAIN, directory=_CWD)],
        comment='chained-link fixture')


def _emitted_command(tmp_path: Path, proto: Protocol, cxx: str) -> str:
    """The CMakeLists line that runs *proto*'s product, as the shell sees it."""
    tree = tmp_path / 'tree'
    tree.mkdir()
    flat_cmake(proto, tree=tree, cxx_driver=cxx)
    text = (tree / 'CMakeLists.txt').read_text()
    for line in text.splitlines():
        if 'COMMAND' in line and 'bin/app' in line:
            argv = shlex.split(line.strip().removeprefix('COMMAND '))
            if argv[0] == 'sh':
                return argv[2]          # `sh -c <command>`
            return line.strip().removeprefix('COMMAND ')
    raise AssertionError(f'no link COMMAND line in:\n{text}')


def _segments(command: str) -> list[list[str]]:
    """The chain's segments, as argv — split at the chaining operators."""
    out: list[list[str]] = [[]]
    for tok in shlex.split(command):
        if tok in ('&&', '||', ';'):
            out.append([])
        else:
            out[-1].append(tok)
    return [seg for seg in out if seg]


def test_a_chained_link_still_gets_the_cxx_driver(tmp_path: Path):
    """The link SEGMENT is rewritten even though the whole line needs a shell."""
    command = _emitted_command(tmp_path, _protocol([_cpp('dnsimp')]), 'g++')
    link = _segments(command)[0]
    assert link[0] == 'g++', (
        f'the chained link kept the recorded Fortran driver and the link gets '
        f'C++ objects with no C++ runtime (libstdc++ "DSO missing from '
        f'command line"); whole line: {command!r}')
    assert '-lgfortran' in link, link
    assert 'dnsimp.cpp.o' in ' '.join(link), link


def test_the_post_link_steps_survive_the_rewrite(tmp_path: Path):
    """The chain's OTHER commands are the product's work, not ours to drop.

    A rewrite that took the link segment and left the rest behind would build
    the executable and silently stop running the post-link copy — a build that
    succeeds and does not do what the recorded command did.
    """
    command = _emitted_command(tmp_path, _protocol([_cpp('dnsimp')]), 'g++')
    segments = _segments(command)
    assert len(segments) == 3, segments
    assert segments[1][0] == 'cd', segments
    assert segments[2][:2] == ['/usr/bin/cmake', '-E'], segments
    assert 'testA.mtx' in segments[2], segments


def test_a_mixed_member_set_still_keeps_the_fortran_runtime(tmp_path: Path):
    command = _emitted_command(
        tmp_path, _protocol([_cpp('dnsimp'), _fortran('mmio')]), 'g++')
    link = _segments(command)[0]
    assert link[0] == 'g++', link
    assert '-lgfortran' in link, link
    assert 'mmio.f.o' in ' '.join(link), link


def test_a_pure_fortran_chain_is_replayed_verbatim(tmp_path: Path):
    """The control: with no converted unit the chain is left byte for byte."""
    command = _emitted_command(tmp_path, _protocol([_fortran('mmio')]), 'g++')
    expected = (_CHAIN.replace('@{objects}', 'mmio.f.o')
                .replace(TREE, str(tmp_path / 'tree')))
    assert command == expected, command
    assert _GCC in command, command
    assert '-lgfortran' not in command, command
