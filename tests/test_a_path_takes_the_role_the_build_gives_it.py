"""A path is spelled by its ROLE, and every record point asks the same rule.

Three spellings exist and only three: a path the build makes travels with
``${TREE}``; a path the corpus ships travels with ``${CORPUS}``; anything
else stays absolute.  WHICH one a path gets is a question about the path
(filesystem and build graph), not about the record point it was seen at —
and until this was one rule, three record points answered it differently:

* a build directory reached through a ``cd`` inside a recorded command was
  read as a corpus file, so a replay aimed the ``cd`` at the capture tree's
  build directory and wrote its outputs into the corpus it was supposed to
  be proving something about;
* a corpus-shipped directory or file a test READS was spelled ``${TREE}``
  (the writer of tests re-rooted every path under the tree, tree first and
  blind), so the replay looked for it in its own build tree, where the
  corpus had never put it;
* a support file the corpus ships was recorded by its bare name and written
  into the BUILD directory, while the test that reads it looks for it in the
  corpus.

The fixture below is one CMake/Ninja build carrying all three shapes at
once — a unit command, a product command and a test registration — so a
speller that answers one of them correctly and the others from a different
precedence is caught rather than accommodated.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import Toolchain, extract_protocol
from alcorpora.private_protocol import CORPUS, TREE

#: Objects the fixture's own build produced, for the "still the tree" checks.
_BUILD = 'build'


def _fixture(tmp_path: Path) -> Path:
    """A build whose records carry a corpus read, a build dir, and a product."""
    root = tmp_path / 'rolecheck'
    (root / 'assets').mkdir(parents=True)
    (root / 'assets' / 'input.txt').write_text('input\n', encoding='utf-8')
    (root / 'config.toml').write_text('[cfg]\nx = 1\n', encoding='utf-8')
    (root / 'data.mtx').write_text('1 1 1\n', encoding='utf-8')
    (root / 'mods').mkdir()
    (root / 'lib.c').write_text('int rl_inc(int a) { return a + 1; }\n',
                                encoding='utf-8')
    (root / 'main.c').write_text(
        'int rl_inc(int); int main(void) { return rl_inc(0); }\n',
        encoding='utf-8')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\n'
        'project(rolecheck C)\n'
        'add_library(rolecheck STATIC lib.c)\n'
        'target_include_directories(rolecheck PUBLIC '
        '${CMAKE_CURRENT_BINARY_DIR}/mods)\n'
        'add_executable(prog main.c)\n'
        'target_link_libraries(prog rolecheck)\n'
        # A product command that changes INTO the build directory and writes
        # a relative output there — the shape a corpus's own `cd <build> &&`
        # copy has.
        'add_custom_command(TARGET prog POST_BUILD\n'
        '  COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_BINARY_DIR}/prog '
        '${CMAKE_CURRENT_BINARY_DIR}/prog.copy)\n'
        'enable_testing()\n'
        # Reads a SHIPPED directory and a SHIPPED file, writing into the
        # build tree.
        'add_test(NAME shipped-dir COMMAND ${CMAKE_COMMAND} '
        '-E copy_directory ${CMAKE_CURRENT_SOURCE_DIR}/assets '
        '${CMAKE_CURRENT_BINARY_DIR}/assets)\n'
        'add_test(NAME shipped-file COMMAND ${CMAKE_COMMAND} -E copy '
        '${CMAKE_CURRENT_SOURCE_DIR}/config.toml '
        '${CMAKE_CURRENT_BINARY_DIR}/config.toml)\n'
        # A nested shell line whose `cd` target is the BUILD directory.
        'add_test(NAME cd-into-build COMMAND sh -c "cd '
        '${CMAKE_CURRENT_BINARY_DIR} && ${CMAKE_COMMAND} -E copy '
        '${CMAKE_CURRENT_SOURCE_DIR}/data.mtx copied.mtx")\n',
        encoding='utf-8')
    build = root / _BUILD
    for argv in (['cmake', '-S', str(root), '-B', str(build), '-G', 'Ninja'],
                 ['cmake', '--build', str(build)]):
        r = subprocess.run(argv, capture_output=True, text=True)
        assert r.returncode == 0, f'{argv} failed:\n{r.stdout}\n{r.stderr}'
    return root


def _protocol(tmp_path: Path):
    """The protocol of the fixture, captured the way the flow captures one.

    The corpus anchor is the fixture's PARENT, which is what makes the two
    roles distinguishable: the checkout itself is a directory the corpus
    SHIPS, and a speller that cannot see the difference answers both with
    ``${TREE}``.
    """
    root = _fixture(tmp_path)
    return extract_protocol(root / _BUILD, tree_root=root, project_root=root,
                            corpus_folder=root.parent, verify=False)


def _test(proto, name: str) -> dict:
    for t in proto.tests:
        if t['name'] == name:
            return t
    raise AssertionError(f'no test registration named {name!r}')


# ── role (b): a build directory the build RUNS in ─────────────

def test_a_build_directory_a_command_changes_into_is_the_tree(tmp_path: Path):
    """The `cd` target names the BUILD directory, not the corpus.

    Spelled against the corpus, a replay changes into the CAPTURE tree's
    build directory — so its outputs land in the corpus and its own build
    tree stays empty.  Measured on a corpus whose product command ends in
    `cd <build> && cmake -E copy ... testA.mtx`.
    """
    proto = _protocol(tmp_path)
    cmd = ' '.join(_test(proto, 'cd-into-build')['command'])
    assert f'cd {TREE}/{_BUILD} &&' in cmd, cmd
    assert f'cd {CORPUS}/rolecheck/{_BUILD}' not in cmd, cmd


def test_a_product_command_writes_into_its_own_tree(tmp_path: Path):
    """The operand the product writes is the tree's, whichever record.

    Both halves of the same recorded command: the ``cd`` target (a
    DIRECTORY the build runs in) and the product it copies.  Spelled against
    the corpus, a replay writes both into the corpus.
    """
    proto = _protocol(tmp_path)
    cmd = ' '.join(p.command for p in proto.products if 'prog' in p.output)
    assert f'cd \'{TREE}/{_BUILD}\' &&' in cmd, cmd
    assert f'\'{TREE}/{_BUILD}/prog\'' in cmd, cmd
    assert f'\'{CORPUS}/rolecheck/{_BUILD}/prog\'' not in cmd, cmd


# ── role (c): what the corpus ships and the build READS ───────

def test_a_shipped_directory_a_test_reads_travels_with_the_corpus(
        tmp_path: Path):
    proto = _protocol(tmp_path)
    cmd = _test(proto, 'shipped-dir')['command']
    assert f'{CORPUS}/rolecheck/assets' in cmd, cmd
    # The DESTINATION is the tree's: it is written into the build.
    assert f'{TREE}/{_BUILD}/assets' in cmd, cmd


def test_a_shipped_file_a_test_reads_travels_with_the_corpus(tmp_path: Path):
    proto = _protocol(tmp_path)
    cmd = _test(proto, 'shipped-file')['command']
    assert f'{CORPUS}/rolecheck/config.toml' in cmd, cmd
    assert f'{TREE}/{_BUILD}/config.toml' in cmd, cmd


def test_a_corpus_file_is_not_captured_as_a_support_file(tmp_path: Path):
    """Nothing has to be materialised: the corpus already ships the file.

    Writing it would put a file INTO the corpus for no gain, and the
    recorded bare name put it in the build directory, where the test that
    reads it never looked.
    """
    proto = _protocol(tmp_path)
    assert [s['path'] for s in proto.support_files] == [], \
        [s['path'] for s in proto.support_files]


# ── role (a): what the build MAKES ────────────────────────────

def test_a_directory_a_unit_compiles_against_under_the_build_is_the_tree(
        tmp_path: Path):
    """A `-I<build>/mods` names a directory the replay makes for itself."""
    proto = _protocol(tmp_path)
    cmds = [e.command for e in proto.compilation]
    assert cmds, 'the fixture compiles at least one unit'
    for cmd in cmds:
        assert f'-I{TREE}/{_BUILD}/mods' in cmd, cmd
        assert f'-I{CORPUS}/rolecheck/{_BUILD}/mods' not in cmd, cmd


def test_the_recorded_objects_are_still_the_tree(tmp_path: Path):
    proto = _protocol(tmp_path)
    for e in proto.compilation:
        assert f'-o \'{TREE}/{_BUILD}/CMakeFiles/' in e.command, e.command
    for p in proto.products:
        assert p.output.startswith(f'{TREE}/{_BUILD}/'), p.output


# ── an IN-SOURCE build is answered by the lower steps ─────────

def test_an_in_source_build_keeps_its_sources_with_the_corpus(tmp_path: Path):
    """Where the build tree IS the checkout, step 1 must not fire.

    An in-source build has one directory for both, so every shipped source
    is "under the build directory" — and answering step 1 for it would send
    a replay looking for the corpus's own sources in a tree nothing put them
    in.  The two roles are still distinguishable there, which is why step 1
    is guarded rather than unconditional.
    """
    root = (tmp_path / 'insource').resolve()
    (root / 'src').mkdir(parents=True)
    src = root / 'src' / 'a.f'
    src.write_text('      end\n', encoding='utf-8')
    obj = root / 'src' / 'a.o'
    obj.write_text('', encoding='utf-8')
    tc = Toolchain(build=root, root=root)          # the same directory
    tc.produced = frozenset({str(obj)})
    tc.corpus_root = root.parent
    assert tc.in_tree_space(src) == f'{CORPUS}/insource/src/a.f'
    assert tc.in_tree_space(obj) == f'{TREE}/src/a.o'


# ── the generated build agrees with the protocol ──────────────

def test_the_generated_build_registers_the_role_spelled_paths(tmp_path: Path):
    """What the replayer emits is the protocol's spelling, expanded."""
    proto = _protocol(tmp_path)
    root = (tmp_path / 'rolecheck').resolve()
    gen = tmp_path / 'replay'
    # The corpus anchor the capture used, which is the checkout's parent.
    flat_cmake(proto, tree=gen, corpus=root.parent)
    text = (gen / 'CMakeLists.txt').read_text(encoding='utf-8')
    assert 'add_test(NAME "shipped-file" COMMAND' in text
    assert f'"{root}/config.toml"' in text, (
        'the shipped file is read from the CORPUS, not from the replay tree')
    assert f'cd {gen}/{_BUILD} &&' in text, (
        'the `cd` target is the REPLAY tree, not the capture tree')


# ── the product is reachable by MORE than its file name ───────

def _shared_fixture(tmp_path: Path) -> Path:
    """A build whose shared library has a versioned SONAME."""
    root = tmp_path / 'soname'
    root.mkdir(parents=True)
    (root / 'lib.c').write_text('int sn_inc(int a) { return a + 1; }\n',
                                encoding='utf-8')
    (root / 'main.c').write_text(
        'int sn_inc(int);\n'
        'int main(void) { return sn_inc(41) == 42 ? 0 : 1; }\n',
        encoding='utf-8')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\n'
        'project(soname C)\n'
        'add_library(snlib SHARED lib.c)\n'
        'set_target_properties(snlib PROPERTIES VERSION 2.4.1 SOVERSION 2)\n'
        'add_executable(snmain main.c)\n'
        'target_link_libraries(snmain snlib)\n',
        encoding='utf-8')
    build = root / _BUILD
    for argv in (['cmake', '-S', str(root), '-B', str(build), '-G', 'Ninja'],
                 ['cmake', '--build', str(build)]):
        r = subprocess.run(argv, capture_output=True, text=True)
        assert r.returncode == 0, f'{argv} failed:\n{r.stdout}\n{r.stderr}'
    return root


def test_a_shared_librarys_other_names_are_recorded(tmp_path: Path):
    """The SONAME the loader looks up is a NAME of the product, not a file.

    The build makes `libsnlib.so.2.4.1` and links TWO other names to it.  A
    protocol that records only the file it wrote leaves a replay with one
    name, and the executable — which asks the loader for the SONAME — dies
    with `cannot open shared object file` on a library that is right there.
    """
    root = _shared_fixture(tmp_path)
    proto = extract_protocol(root / _BUILD, tree_root=root, project_root=root,
                             corpus_folder=root.parent, verify=False)
    shared = [p for p in proto.products if p.output.endswith('.so.2.4.1')]
    assert shared, [p.output for p in proto.products]
    links = {Path(x).name for x in shared[0].links}
    assert 'libsnlib.so.2' in links, links
    assert 'libsnlib.so' in links, links


def test_the_generated_build_makes_the_other_names(tmp_path: Path):
    """And the replayed executable actually RUNS against them."""
    root = _shared_fixture(tmp_path)
    proto = extract_protocol(root / _BUILD, tree_root=root, project_root=root,
                             corpus_folder=root.parent, verify=False)
    gen = tmp_path / 'replay'
    flat_cmake(proto, tree=gen, corpus=root.parent)
    for argv in (['cmake', '-S', str(gen), '-B', str(gen / _BUILD),
                  '-G', 'Ninja'],
                 ['cmake', '--build', str(gen / _BUILD)]):
        r = subprocess.run(argv, capture_output=True, text=True)
        assert r.returncode == 0, f'{argv} failed:\n{r.stdout}\n{r.stderr}'
    exe = gen / _BUILD / 'snmain'
    assert exe.is_file(), f'the replay did not build {exe}'
    run = subprocess.run([str(exe)], capture_output=True, text=True)
    assert run.returncode == 0, (
        f'the replayed executable could not find its library:\n'
        f'{run.stdout}{run.stderr}')



# ── a file in the tree that no edge makes ─────────────────────

def test_a_configure_time_header_reaches_the_protocol(tmp_path: Path):
    """A header in a build-dir include dir that no edge produces.

    It is carried as CONTENT — the mechanism the test inputs already use —
    because there is no command to replay: a `configure_file` runs in the
    project's own CMakeLists, and reimplementing it here would be a second
    and worse implementation.  Measured: a replayed build died with
    `Fatal Error: arpackicb.h: No such file or directory`.
    """
    from alcorpora.onboard.extract import capture_support_files

    root = tmp_path / 'proj'
    build = root / 'build'
    build.mkdir(parents=True)
    (build / 'config.h').write_text('#define X 1\n', encoding='utf-8')
    (build / 'a.mod').write_bytes(b'\x00binary')
    (build / 'build.ninja').write_text('rule cc\n', encoding='utf-8')

    got = capture_support_files([], build, root,
                                include_dirs=[f'{TREE}/build'])
    assert {f['path'] for f in got} == {'build/config.h'}, got


def test_a_corpus_include_directory_is_not_swept(tmp_path: Path):
    """Only a TREE-spelled directory: the corpus is already anchored.

    A header under the corpus is named `${CORPUS}/...` wherever a command
    reads it, so embedding it again would duplicate the corpus inside the
    protocol.  The role of the DIRECTORY is the boundary, and it is the
    same role rule every other path gets.
    """
    from alcorpora.onboard.extract import capture_support_files

    root = tmp_path / 'proj'
    build = root / 'build'
    (root / 'include').mkdir(parents=True)
    build.mkdir()
    (root / 'include' / 'shipped.h').write_text('#define Y 1\n',
                                                encoding='utf-8')

    got = capture_support_files([], build, root,
                                include_dirs=[f'{CORPUS}/proj/include'])
    assert got == [], got
