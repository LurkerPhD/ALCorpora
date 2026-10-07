"""An install the protocol records is an install the build system PERFORMS.

A build has two ways to put a file where a later step looks for it: it LINKS
it (a product) or it INSTALLS it.  Only the first is an edge of the graph, so
only the first survives a replay — and a suite whose registrations REQUIRE an
installed tree (the runner's FIXTURE mechanism) then reads an empty prefix.

The protocol carries the install edges (`Protocol.installs`, read from the
build tree's own install script — see `_installs`).  This checks the other
half: that the generated build turns a recorded edge into an install the
install DRIVER really performs, at the prefix the driver is invoked with.

The driver is the authority here rather than a pattern in the generated text:
"is this a declared install rule" is answered by running the driver and
looking at what it wrote.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import TREE, CompileEntry, Product, Protocol


def _protocol(installs: list[dict]) -> Protocol:
    return Protocol(
        compilation=[CompileEntry(directory=TREE,
                                  command=f'gcc -c -o u.o {TREE}/u.c',
                                  file=f'{TREE}/u.c', output='u.o',
                                  stem='u', language='c')],
        # A file the protocol itself hands the build: the replay writes it at
        # its tree-relative place at configure time, which is what makes it a
        # source the install step can be asked for.
        support_files=[{'path': 'build/made.txt', 'content': 'made\n'}],
        installs=installs,
        comment='install fixture')


def _tree(tmp_path: Path, installs: list[dict], corpus: Path) -> Path:
    tree = tmp_path / 'tree'
    tree.mkdir(parents=True)
    (tree / 'u.c').write_text('int u(void) { return 0; }\n')
    flat_cmake(_protocol(installs), tree=tree, corpus=corpus)
    return tree


def test_the_driver_writes_what_the_protocol_declares(tmp_path: Path):
    """Two sources, one the build MAKES and one the corpus ships."""
    corpus = tmp_path / 'corpus'
    (corpus / 'sub').mkdir(parents=True)
    (corpus / 'sub' / 'shipped.h').write_text('#define X 1\n')
    installs = [
        {'source': '${TREE}/build/made.txt', 'dst': 'share/doc/made.txt'},
        {'source': '${CORPUS}/sub/shipped.h', 'dst': 'include/sub/shipped.h'},
    ]
    tree = _tree(tmp_path, installs, corpus)
    build = tree / 'b'
    r = subprocess.run(['cmake', '-S', str(tree), '-B', str(build),
                        '-G', 'Ninja'], capture_output=True, text=True)
    assert r.returncode == 0, (
        'the generated build must configure; it did not:\n'
        + r.stdout + r.stderr)
    prefix = tmp_path / 'prefix'
    r = subprocess.run(['cmake', '--install', str(build),
                        '--prefix', str(prefix)], capture_output=True,
                       text=True)
    assert r.returncode == 0, (
        'the install driver must succeed; it did not:\n' + r.stdout + r.stderr)
    assert (prefix / 'share/doc/made.txt').read_text() == 'made\n'
    assert (prefix / 'include/sub/shipped.h').read_text() == '#define X 1\n'


def test_a_name_the_product_is_reachable_by_reads_the_product(tmp_path: Path):
    """The versioned file is the one an EDGE declares; its other names are
    created as side effects of that edge, so an install of one of them has to
    read the product rather than a path no rule makes."""
    tree = tmp_path / 'tree'
    tree.mkdir(parents=True)
    flat_cmake(
        Protocol(
            compilation=[CompileEntry(directory=TREE,
                                      command=f'gcc -c -o u.o {TREE}/u.c',
                                      file=f'{TREE}/u.c', output='u.o',
                                      stem='u', language='c')],
            products=[Product(output='${TREE}/libu.so.1.2',
                              kind='archive', shared=True, stems=('u',),
                              command=f'cc -shared -o {TREE}/libu.so.1.2 u.o',
                              links=('${TREE}/libu.so',))],
            installs=[{'source': '${TREE}/libu.so', 'dst': 'lib/libu.so'}],
            comment='link fixture'),
        tree=tree, corpus=tmp_path)
    text = (tree / 'CMakeLists.txt').read_text()
    assert 'install(FILES "' in text, 'the install rule was not emitted'
    line = next(ln for ln in text.splitlines() if ln.startswith('install('))
    assert 'libu.so.1.2' in line, (
        'an install of a name the product is reachable by must read the '
        f'product itself; the rule reads:\n{line}')
    assert 'RENAME "libu.so"' in line, (
        f'the destination keeps the recorded name; the rule reads:\n{line}')
