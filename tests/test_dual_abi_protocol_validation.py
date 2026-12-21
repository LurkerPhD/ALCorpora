"""Dual-ABI C++ shard validation in Protocol.problems()."""
from __future__ import annotations

from alcorpora.private_protocol import CompileEntry, Protocol


def test_dual_abi_cpp_shards_with_distinct_objects_are_valid() -> None:
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/_abi_i4_r4/src/fparser.cpp',
                command='g++ -c ${TREE}/cpp_candidates/_abi_i4_r4/src/fparser.cpp -o ${TREE}/obj/_abi_i4_r4/src/fparser.cpp.o',
                output='${TREE}/obj/_abi_i4_r4/src/fparser.cpp.o',
                stem='src/fparser',
                language='cpp',
            ),
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/_abi_i4_r8/src/fparser.cpp',
                command='g++ -c ${TREE}/cpp_candidates/_abi_i4_r8/src/fparser.cpp -o ${TREE}/obj/_abi_i4_r8/src/fparser.cpp.o',
                output='${TREE}/obj/_abi_i4_r8/src/fparser.cpp.o',
                stem='src/fparser',
                language='cpp',
            ),
        ]
    )
    assert proto.problems() == []


def test_dual_abi_cpp_shards_sharing_one_object_are_rejected() -> None:
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/_abi_i4_r4/src/fparser.cpp',
                command='g++ -c a.cpp -o obj/fparser.cpp.o',
                output='obj/fparser.cpp.o',
                stem='src/fparser',
                language='cpp',
            ),
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/_abi_i4_r8/src/fparser.cpp',
                command='g++ -c b.cpp -o obj/fparser.cpp.o',
                output='obj/fparser.cpp.o',
                stem='src/fparser',
                language='cpp',
            ),
        ]
    )
    probs = proto.problems()
    assert len(probs) == 1
    assert 'ONE object' in probs[0]


def test_distinct_cpp_sources_claiming_one_stem_are_still_rejected() -> None:
    proto = Protocol(
        compilation=[
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/dir_a/foo.cpp',
                command='g++ -c a.cpp -o obj/dir_a/foo.cpp.o',
                output='obj/dir_a/foo.cpp.o',
                stem='foo',
                language='cpp',
            ),
            CompileEntry(
                directory='${TREE}/build',
                file='${TREE}/cpp_candidates/dir_b/foo.cpp',
                command='g++ -c b.cpp -o obj/dir_b/foo.cpp.o',
                output='obj/dir_b/foo.cpp.o',
                stem='foo',
                language='cpp',
            ),
        ]
    )
    probs = proto.problems()
    assert len(probs) == 1
    assert 'two sources claiming one stem' in probs[0]
