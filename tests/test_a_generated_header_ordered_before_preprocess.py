"""Tests that generated include headers are ordered before preprocessing and compilation."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import CompileEntry, Protocol


def test_generated_header_is_ordered_before_preprocess_and_compile(tmp_path: Path):
    gen_inc = '${TREE}/build/generated/config.inc'
    proto = Protocol(
        generated_inputs=[{
            'output': gen_inc,
            'command': 'touch config.inc',
            'depends': [],
        }],
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -c unit_pp.pp.f90 -o unit_pp.o',
                file='${CORPUS}/src/unit_pp.F90',
                output='${TREE}/build/unit_pp.o',
                stem='src/unit_pp',
                language='fortran',
                preprocess='gfortran -E ${CORPUS}/src/unit_pp.F90 -o ${TREE}/build/unit_pp.pp.f90',
            ),
            CompileEntry(
                directory='${TREE}/build',
                command='gfortran -c ${CORPUS}/src/unit_plain.f90 -o ${TREE}/build/unit_plain.o',
                file='${CORPUS}/src/unit_plain.f90',
                output='${TREE}/build/unit_plain.o',
                stem='src/unit_plain',
                language='fortran',
            ),
        ],
    )

    tree = tmp_path / 'replay'
    corpus = tmp_path / 'corpus'
    cmake_path = flat_cmake(proto, tree=tree, corpus=corpus)
    cmake = Path(cmake_path).read_text(encoding='utf-8')

    inc_abs = str(tree / 'build' / 'generated' / 'config.inc')
    pp_block = cmake.split(f'OUTPUT "{tree}/build/unit_pp.pp.f90"')[1].split('VERBATIM)')[0]
    assert f'DEPENDS "{corpus}/src/unit_pp.F90"' in pp_block
    assert f'DEPENDS "{inc_abs}"' in pp_block

    plain_block = cmake.split(f'OUTPUT "{tree}/build/unit_plain.o"')[1].split('VERBATIM)')[0]
    assert f'DEPENDS "{corpus}/src/unit_plain.f90"' in plain_block
    assert f'"{inc_abs}"' in plain_block
