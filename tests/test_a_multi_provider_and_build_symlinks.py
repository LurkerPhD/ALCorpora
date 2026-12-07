"""Tests for multi-provider module disambiguation and build-tree corpus symlinks."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.onboard.extract import capture_support_files
from alcorpora.private_protocol import TREE, CompileEntry, Product, Protocol


def test_duplicate_module_provider_picks_matching_search_dir(tmp_path: Path):
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -J${TREE}/build/v1/mod -c ${CORPUS}/v1/vec.F90 -o ${TREE}/build/v1/vec.o',
                file='${CORPUS}/v1/vec.F90',
                output='${TREE}/build/v1/vec.o',
                stem='v1/vec',
                provides=('vector_mod',),
                language='fortran',
            ),
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -J${TREE}/build/v2/mod -c ${CORPUS}/v2/vec.F90 -o ${TREE}/build/v2/vec.o',
                file='${CORPUS}/v2/vec.F90',
                output='${TREE}/build/v2/vec.o',
                stem='v2/vec',
                provides=('vector_mod',),
                language='fortran',
            ),
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -I${TREE}/build/v2/mod -c ${CORPUS}/v2/test_vec.F90 -o ${TREE}/build/v2/test_vec.o',
                file='${CORPUS}/v2/test_vec.F90',
                output='${TREE}/build/v2/test_vec.o',
                stem='v2/test_vec',
                uses=('vector_mod',),
                language='fortran',
            ),
        ],
    )
    tree = tmp_path / 'replay'
    corpus = tmp_path / 'corpus'
    cmake = Path(flat_cmake(proto, tree=tree, corpus=corpus)).read_text(encoding='utf-8')
    block = cmake.split(f'OUTPUT "{tree}/build/v2/test_vec.o"')[1].split('VERBATIM)')[0]
    assert f'DEPENDS "{tree}/build/v2/vec.o"' in block
    assert f'DEPENDS "{tree}/build/v1/vec.o"' not in block


def test_build_tree_symlink_to_corpus_is_captured(tmp_path: Path):
    corpus = tmp_path / 'corpus'
    tbl = corpus / 'tables' / 'tab1'
    tbl.parent.mkdir(parents=True)
    tbl.write_text('data\n', encoding='utf-8')

    tree = tmp_path / 'tree'
    build = tree / 'build'
    (build / 'tables').mkdir(parents=True)
    (build / 'test').mkdir(parents=True)
    link = build / 'tables' / 'tab1'
    link.symlink_to(tbl)

    got = capture_support_files(
        [{'name': 't1', 'command': [f'{TREE}/build/test/t1.x'], 'working_directory': f'{TREE}/build/test'}],
        build, tree, corpus_root=corpus,
        pre_test_files={link.resolve(), (build / 'tables').resolve()},
    )
    assert any(
        f == {'path': 'build/tables/tab1', 'symlink': '${CORPUS}/tables/tab1'}
        for f in got
    ), got


def test_shared_library_product_depends_on_linked_shared_libs(tmp_path: Path):
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -fPIC -c ${CORPUS}/a.f90 -o ${TREE}/build/a.o',
                file='${CORPUS}/a.f90',
                output='${TREE}/build/a.o',
                stem='a',
                language='fortran',
            ),
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -fPIC -c ${CORPUS}/b.f90 -o ${TREE}/build/b.o',
                file='${CORPUS}/b.f90',
                output='${TREE}/build/b.o',
                stem='b',
                language='fortran',
            ),
        ],
        products=[
            Product(
                output='${TREE}/build/liba.so',
                kind='archive',
                shared=True,
                stems=('a',),
                command='gfortran -shared ${TREE}/build/a.o -o ${TREE}/build/liba.so',
            ),
            Product(
                output='${TREE}/build/libb.so',
                kind='archive',
                shared=True,
                stems=('b',),
                libs=('${TREE}/build/liba.so',),
                command='gfortran -shared ${TREE}/build/b.o ${TREE}/build/liba.so -o ${TREE}/build/libb.so',
            ),
        ],
    )
    tree = tmp_path / 'replay'
    cmake = Path(flat_cmake(proto, tree=tree, corpus=tmp_path / 'corpus')).read_text(encoding='utf-8')
    block = cmake.split(f'OUTPUT "{tree}/build/libb.so"')[1].split('VERBATIM)')[0]
    assert f'DEPENDS "{tree}/build/liba.so"' in block


def test_self_provided_module_does_not_depend_on_other_provider(tmp_path: Path):
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -c ${CORPUS}/a_driver.F90 -o ${TREE}/build/a_driver.o',
                file='${CORPUS}/a_driver.F90',
                output='${TREE}/build/a_driver.o',
                stem='a_driver',
                provides=('test_suites',),
                uses=('test_suites',),
                language='fortran',
            ),
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -c ${CORPUS}/b_driver.F90 -o ${TREE}/build/b_driver.o',
                file='${CORPUS}/b_driver.F90',
                output='${TREE}/build/b_driver.o',
                stem='b_driver',
                provides=('test_suites',),
                uses=('test_suites',),
                language='fortran',
            ),
        ],
    )
    tree = tmp_path / 'replay'
    cmake = Path(flat_cmake(proto, tree=tree, corpus=tmp_path / 'corpus')).read_text(encoding='utf-8')
    block_a = cmake.split(f'OUTPUT "{tree}/build/a_driver.o"')[1].split('VERBATIM)')[0]
    block_b = cmake.split(f'OUTPUT "{tree}/build/b_driver.o"')[1].split('VERBATIM)')[0]
    assert 'b_driver.o' not in block_a
    assert 'a_driver.o' not in block_b


def test_product_dir_corpus_copy_is_captured(tmp_path: Path):
    corpus = tmp_path / 'corpus'
    src_def = corpus / 'src' / 'elements.def'
    src_def.parent.mkdir(parents=True)
    src_def.write_text('elem 1\n', encoding='utf-8')

    tree = tmp_path / 'tree'
    build = tree / 'build'
    prod_dir = build / 'fem' / 'src'
    prod_dir.mkdir(parents=True)
    copied_def = prod_dir / 'elements.def'
    copied_def.write_text('elem 1\n', encoding='utf-8')

    got = capture_support_files(
        [], build, tree, corpus_root=corpus,
        pre_test_files={copied_def.resolve()},
        product_dirs=[prod_dir],
    )
    assert got == [{
        'path': 'build/fem/src/elements.def',
        'copy_from': '${CORPUS}/src/elements.def',
    }]


def test_command_line_escapes_embedded_double_quotes(tmp_path: Path):
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                command=r'gfortran -cpp -DGIT_VERSION_INFO=\"v5.0.0\" -c ${CORPUS}/ver.f90 -o ${TREE}/build/ver.o',
                file='${CORPUS}/ver.f90',
                output='${TREE}/build/ver.o',
                stem='ver',
                language='fortran',
            ),
        ],
    )
    cmake = Path(flat_cmake(proto, tree=tmp_path / 'replay', corpus=tmp_path / 'corpus')).read_text(encoding='utf-8')
    assert r'"-DGIT_VERSION_INFO=\"v5.0.0\""' in cmake
