"""Post-product staging edges and pre-test support-file preservation."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import Toolchain, _generated, capture_support_files
from alcorpora.private_protocol import CompileEntry, Product, Protocol
from alcorpora.tree_anchor import CORPUS, TREE


def test_generated_captures_post_product_staging_under_tree(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``CUSTOM_COMMAND`` reachable from ``all`` whose inputs are linked
    products is captured with ``always: True`` and stages into ``${TREE}``."""
    corpus = tmp_path / 'corpus'
    proj = corpus / 'proj'
    build = proj / 'build'
    staged_dir = build / 'stage'
    staged_dir.mkdir(parents=True)
    lib_out = build / 'libmod.so'
    lib_out.write_bytes(b'\x7fELF')
    staged_copy = staged_dir / 'libmod-alias.so'
    staged_copy.write_bytes(b'\x7fELF')

    tc = Toolchain(build=build, root=proj, corpus_root=corpus)
    tc.produced = frozenset({str(lib_out.resolve())})

    target_name = 'CMakeFiles/stage_plugins'
    cmd_str = (
        f'cd {build} && /usr/bin/cmake -E copy {lib_out} {staged_copy}'
    )

    def fake_run(*args: str) -> str:
        if args[:2] == ('-t', 'targets'):
            return (
                f'libmod.so: C_SHARED_LIBRARY_LINKER__mod_Release\n'
                f'{target_name}: CUSTOM_COMMAND\n'
            )
        if args[:3] == ('-t', 'inputs', 'all'):
            return f'libmod.so\n{target_name}\n'
        if args[:3] == ('-t', 'commands', '-s'):
            return cmd_str + '\n'
        raise AssertionError(f'unexpected ninja call: {args}')

    monkeypatch.setattr(tc, 'targets', lambda: [
        ('libmod.so', 'C_SHARED_LIBRARY_LINKER__mod_Release'),
        (target_name, 'CUSTOM_COMMAND'),
    ])
    monkeypatch.setattr(tc, 'run', fake_run)
    monkeypatch.setattr(tc, 'inputs_many', lambda _ts: [([str(lib_out)], [])])

    generated, cfg_sources = _generated(tc)
    assert cfg_sources == []
    assert len(generated) == 1
    entry = generated[0]
    assert entry['always'] is True
    assert entry['output'] == f'{TREE}/build/{target_name}'
    assert entry['depends'] == [f'{TREE}/build/libmod.so']
    assert f'{CORPUS}/proj/build' not in entry['command']
    assert f'{TREE}/build/stage/libmod-alias.so' in entry['command']


def test_flat_cmake_runs_always_post_product_rule(tmp_path: Path) -> None:
    """``write_cmakelists`` emits ``add_custom_target(_replay_post_0 ALL ...)``
    for an ``always: True`` rule and executes it after building the product."""
    if shutil.which('cmake') is None or shutil.which('gcc') is None:
        pytest.skip('cmake or gcc not available')

    tree = tmp_path / 'tree'
    tree.mkdir()
    src = tree / 'tool.c'
    src.write_text('int main(void) { return 0; }\n', encoding='utf-8')
    build = tree / 'build'

    proto = Protocol(
        compilation=[
            CompileEntry(
                file=f'{TREE}/tool.c',
                directory=f'{TREE}/build',
                command=f'gcc -c {TREE}/tool.c -o {TREE}/build/tool.c.o',
                output=f'{TREE}/build/tool.c.o',
                stem='tool',
                language='C',
            )
        ],
        products=[
            Product(
                output=f'{TREE}/build/tool',
                kind='exe',
                stems=['tool'],
                command=f'gcc {TREE}/build/tool.c.o -o {TREE}/build/tool',
                directory=f'{TREE}/build',
            )
        ],
        generated_inputs=[
            {
                'output': f'{TREE}/build/CMakeFiles/stage_tool',
                'command': (
                    f'cd {TREE}/build && "${{CMAKE_COMMAND}}" -E copy '
                    f'{TREE}/build/tool {TREE}/build/staged/tool_copy'
                ),
                'depends': [f'{TREE}/build/tool'],
                'always': True,
            }
        ],
    )
    # Use literal cmake executable path since generated CMakeLists runs in sh -c.
    cmake_exe = shutil.which('cmake')
    assert cmake_exe is not None
    proto.generated_inputs[0]['command'] = (
        f'cd {TREE}/build && {cmake_exe} -E make_directory {TREE}/build/staged '
        f'&& {cmake_exe} -E copy {TREE}/build/tool {TREE}/build/staged/tool_copy'
    )

    cm_path = Path(flat_cmake(proto, tree=tree))
    cm_text = cm_path.read_text(encoding='utf-8')
    assert 'add_custom_target(_replay_post_0 ALL' in cm_text

    replay_bin = tmp_path / 'replay_bin'
    subprocess.run(
        [cmake_exe, '-S', str(tree), '-B', str(replay_bin)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        [cmake_exe, '--build', str(replay_bin)],
        check=True, capture_output=True, text=True,
    )
    assert (build / 'tool').is_file()
    assert (build / 'staged' / 'tool_copy').is_file()


def test_pretest_support_files_preserve_corpus_copies_and_skip_artifacts(
        tmp_path: Path) -> None:
    """When ``pre_test_files`` is supplied, configure-time corpus copies under
    a directory also named with ``${CORPUS}`` are kept, while ``.dll`` artifacts
    are skipped before ``_match_corpus_copy``."""
    corpus = tmp_path / 'corpus'
    proj = corpus / 'proj'
    build = proj / 'build'
    data_dir = proj / 'data'
    data_dir.mkdir(parents=True)
    input_txt = data_dir / 'case.inp'
    input_txt.write_text('input data\n', encoding='utf-8')

    test_dir = build / 'tests'
    copied_dir = test_dir / 'copied'
    copied_dir.mkdir(parents=True)
    copied_inp = copied_dir / 'case.inp'
    copied_inp.write_text('input data\n', encoding='utf-8')

    # An identical .dll in both corpus and build must still be skipped.
    corpus_dll = data_dir / 'plugin.dll'
    corpus_dll.write_bytes(b'\x00DLL')
    copied_dll = copied_dir / 'plugin.dll'
    copied_dll.write_bytes(b'\x00DLL')

    tests = [
        {
            'name': 'case1',
            'command': ['runner', f'{CORPUS}/proj/data', f'{TREE}/build/tests/copied'],
            'working_directory': f'{TREE}/build/tests',
        }
    ]
    pre_test_files = {copied_inp.resolve(), copied_dll.resolve()}
    got = capture_support_files(
        tests, build, proj, corpus_root=corpus, pre_test_files=pre_test_files,
    )
    by_path = {entry['path']: entry for entry in got}
    assert 'build/tests/copied/case.inp' in by_path
    assert by_path['build/tests/copied/case.inp']['copy_from'] == (
        f'{CORPUS}/proj/data/case.inp'
    )
    assert 'build/tests/copied/plugin.dll' not in by_path
