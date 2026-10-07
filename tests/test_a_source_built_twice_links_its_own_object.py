"""A source the build compiles TWICE is two units, and each product links its own.

One source compiled into two objects with DIFFERENT flags is two translation
units.  The shape every build system has is PIC/non-PIC: the object that goes
into a STATIC library and the object, built with ``-fPIC``, that goes into a
SHARED one.  They cannot be substituted for each other — linking the static
object into a shared library is
``relocation R_X86_64_PC32 ... can not be used when making a shared object``
— so the protocol must carry both, and a product must expand to the object its
own command names.

Keeping only one of them is not a cosmetic loss.  The product's recorded
command still names the object the CAPTURE build made, and the generated build
has no rule that makes it:

    ar: .../dualfork_static.dir/x.c.o: No such file or directory

while the object it DOES make (the shared one) is never asked for.  Measured
on a project that builds one library static and shared from the same sources
(the same shape as a corpus building ``lib.a`` and ``lib.so`` from one tree).

The two cases that must stay DISTINCT are pinned by
``test_an_object_is_abstracted_only_when_derivable``:

* same flags, copied into several products (one translation unit built many
  times) — ONE unit, and any copy may be linked;
* a flag differs — two units, one entry each, one object each.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import extract_protocol
from alcorpora.private_protocol import TREE

#: The object each product must end up linking.  A CMake build names an object
#: after the target that compiles it, which is what makes these two different
#: files for one source.
_STATIC_OBJ = 'CMakeFiles/dualfork_static.dir/x.c.o'
_SHARED_OBJ = 'CMakeFiles/dualfork_shared.dir/x.c.o'


def _fixture(tmp_path: Path) -> Path:
    """A build that makes a static and a shared library from ONE source."""
    root = tmp_path / 'proj'
    root.mkdir()
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\n'
        'project(dualfork C)\n'
        'add_library(dualfork_static STATIC x.c)\n'
        'add_library(dualfork_shared SHARED x.c)\n',
        encoding='utf-8')
    (root / 'x.c').write_text('int x_inc(int a) { return a + 1; }\n',
                              encoding='utf-8')
    for argv in (['cmake', '-S', str(root), '-B', str(root / 'build'),
                  '-G', 'Ninja'],
                 ['cmake', '--build', str(root / 'build')]):
        r = subprocess.run(argv, capture_output=True, text=True)
        assert r.returncode == 0, f'{argv} failed:\n{r.stdout}\n{r.stderr}'
    return root


def _products(tmp_path: Path) -> dict:
    """The protocol of the fixture's OWN build, keyed by product name."""
    root = _fixture(tmp_path)
    proto = extract_protocol(root / 'build', tree_root=root, project_root=root,
                             corpus_folder=root)
    return {Path(p.output).name: p for p in proto.products}


def test_the_two_builds_of_one_source_are_two_units(tmp_path: Path):
    root = _fixture(tmp_path)
    proto = extract_protocol(root / 'build', tree_root=root, project_root=root,
                             corpus_folder=root)
    entries = [e for e in proto.compilation if e.stem == 'x']
    assert len(entries) == 2, (
        f'one source built with two flag sets is two units; got '
        f'{[e.command for e in entries]}')
    assert len({e.output for e in entries}) == 2, (
        'the two units must write two DIFFERENT objects')
    assert proto.problems() == [], proto.problems()


def test_each_product_carries_the_object_it_links(tmp_path: Path):
    """The member is a specific OBJECT, not just the stem they share."""
    prod = _products(tmp_path)
    arch = prod['libdualfork_static.a']
    so = prod['libdualfork_shared.so']
    assert arch.stems == so.stems == ('x',), (
        'both products name one stem, which is why the stem alone cannot say '
        'which of the two objects each one links')
    got = {
        'archive': [_short(i) for i in arch.object_ids],
        'shared': [_short(i) for i in so.object_ids],
    }
    assert got['archive'] == [_STATIC_OBJ], got
    assert got['shared'] == [_SHARED_OBJ], got


def test_the_generated_build_makes_both_objects_and_links_them(tmp_path: Path):
    """Both objects get a rule, and each product links its own.

    This is the whole point: a replay of the protocol cannot link an object
    nothing makes.  The generated build is RUN, because a link line that
    names a file no rule produces is exactly the failure a text-only check
    would happily pass.
    """
    root = _fixture(tmp_path)
    proto = extract_protocol(root / 'build', tree_root=root, project_root=root,
                             corpus_folder=root)
    gen = tmp_path / 'gen'
    flat_cmake(proto, tree=gen, corpus=root)
    text = (gen / 'CMakeLists.txt').read_text(encoding='utf-8')
    rules = [line for line in text.splitlines()
             if 'add_custom_command(OUTPUT' in line
             and line.rstrip().endswith('.o"')]
    assert len(rules) == 2, (
        'one compile rule per unit — the two objects of x.c need two:\n'
        + '\n'.join(rules))
    r = subprocess.run(['cmake', '-S', str(gen), '-B', str(gen / 'build'),
                        '-G', 'Ninja'], capture_output=True, text=True)
    assert r.returncode == 0, f'{r.stdout}\n{r.stderr}'
    r = subprocess.run(['cmake', '--build', str(gen / 'build')],
                       capture_output=True, text=True)
    assert r.returncode == 0, f'{r.stdout}\n{r.stderr}'
    for obj in (_STATIC_OBJ, _SHARED_OBJ):
        assert (gen / 'build' / obj).is_file(), (
            f'{obj} was not made, so a product naming it cannot link')
    assert (gen / 'build' / 'libdualfork_static.a').is_file()
    assert list((gen / 'build').glob('libdualfork_shared.so*')), (
        'the shared library was not linked')


def _short(spelled: str) -> str:
    """A recorded object identity, as the fixture's own relative spelling."""
    text = spelled.replace(f'{TREE}/', '')
    return text.split('build/', 1)[1] if 'build/' in text else text


def test_the_object_identities_survive_a_round_trip(tmp_path: Path):
    root = _fixture(tmp_path)
    proto = extract_protocol(root / 'build', tree_root=root, project_root=root,
                             corpus_folder=root)
    path = tmp_path / 'protocol.json'
    proto.save(path)
    from alcorpora.private_protocol import Protocol
    before = {Path(p.output).name: p for p in proto.products}
    back = {Path(p.output).name: p for p in Protocol.load(path).products}
    shared = before['libdualfork_shared.so'].object_ids
    assert shared, 'the fixture recorded no object identities to round-trip'
    assert back['libdualfork_shared.so'].object_ids == shared


def test_a_protocol_without_object_ids_falls_back_to_its_stems(tmp_path: Path):
    """The field is ADDITIVE: a protocol that never carried it behaves as before.

    An older protocol records one object per stem, which is what such a build
    had — a stem with two objects is exactly what it could not express.  The
    fallback is therefore its own ``stems``, and it must not become an error.
    """
    from alcorpora.private_protocol import CompileEntry, Product, Protocol
    proto = Protocol(
        compilation=[
            CompileEntry(directory='/t', command='gcc -c -fPIC /t/x.c -o a.o',
                         file='/t/x.c', output='a.o', stem='x', language='cpp'),
            CompileEntry(directory='/t', command='gcc -c /t/x.c -o b.o',
                         file='/t/x.c', output='b.o', stem='x', language='cpp'),
        ],
        products=[Product(output=f'{TREE}/lib/app.so', kind='archive',
                          shared=True, stems=('x',), command='',
                          directory='/t')])
    proto.save(tmp_path / 'p.json')
    from alcorpora.private_protocol import Protocol
    again = Protocol.load(tmp_path / 'p.json')
    assert again.products[0].object_ids == ()
    assert 'object_ids' not in again.to_json()['products'][0]


def test_a_converted_unit_still_contributes_the_object_it_now_writes(
        tmp_path: Path):
    """A language change must not pin the link line to the captured object.

    The recorded identity names the object the CAPTURE build made.  When the
    stem is converted, the selection holds the C++ form instead, no unit
    writes that recorded object any more, and the resolution falls back to
    the product's stems — which is the object the unit NOW writes.  Falling
    back is the point: a link line still naming ``x.F90.o`` would ask for a
    file the converted build never makes.
    """
    from alcorpora.private_protocol import CompileEntry, Product, Protocol
    fortran = f'{TREE}/build/CMakeFiles/x.dir/x.F90.o'
    proto = Protocol(
        compilation=[
            CompileEntry(directory=f'{TREE}/build',
                         command=f'gfortran -c {TREE}/src/x.F90 -o {fortran}',
                         file=f'{TREE}/src/x.F90', output=fortran, stem='x',
                         language='fortran'),
            CompileEntry(directory=f'{TREE}/build',
                         command=f'g++ -c {TREE}/cpp/x.cpp -o {TREE}/obj/x.cpp.o',
                         file=f'{TREE}/cpp/x.cpp', output=f'{TREE}/obj/x.cpp.o',
                         stem='x', language='cpp'),
        ],
        products=[Product(output=f'{TREE}/bin/app', kind='exe', stems=('x',),
                          object_ids=(fortran,),
                          command=f'g++ @{{objects}} -o {TREE}/bin/app',
                          directory=f'{TREE}/build')])
    # The selection holds ONE form of the stem — the C++ one — as a flip
    # hands it over.
    proto.compilation = [proto.compilation[1]]
    gen = tmp_path / 'gen'
    flat_cmake(proto, tree=gen)
    text = (gen / 'CMakeLists.txt').read_text(encoding='utf-8')
    assert f'{gen}/obj/x.cpp.o' in text, (
        'the link line must name the object the SELECTED unit writes, not\n'
        'the captured .F90.o — a link to a file this build never makes')
