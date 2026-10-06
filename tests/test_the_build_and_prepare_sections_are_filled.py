"""The `build` and `prepare` sections have ONE shape, filled from the tree.

Two sections a compile database cannot carry, and both are filled by the
extractor so that a project does not hand-keep them a second time.  Three
properties are pinned here, each of which was a way this could be wrong while
still looking well-formed:

* the SHAPE is fixed at the protocol boundary — the same project could
  otherwise spell its optimization map two ways and a consumer would have to
  branch on which;
* the DIRECTORIES are OBSERVED from the recorded commands, not declared, so
  the value cannot drift from the build it describes;
* `prepare` carries only what a READER of the project declared — nothing is
  derived, because a portability patch is a delta between the shipped source
  and a buildable one that nothing in the shipped source states.
"""

from __future__ import annotations

import json

from alcorpora.onboard.extract import capture_build, capture_prepare
from alcorpora.private_protocol import (CompileEntry, Protocol,
                                        normalise_build)


def _entry(stem: str, command: str) -> CompileEntry:
    return CompileEntry.from_json(
        {'directory': '${TREE}/build', 'command': command,
         'file': '${TREE}/SRC/x.f', 'output': 'x.o', 'stem': stem,
         'language': 'fortran'})


# ── build: one shape, whatever a producer spells ──────────────

def test_the_shape_is_the_same_however_a_producer_spells_it():
    """`flags.optimize` and a top-level `optimize` are one fact, one shape."""
    nested = normalise_build({'flags': {'optimize': {'-O2': '-O3'},
                                        'policy': ['-falign-functions=64']}})
    flat = normalise_build({'optimize': {'-O2': '-O3'},
                            'flags': {'policy': ['-falign-functions=64']}})
    assert nested == flat, (nested, flat)
    assert nested['flags']['optimize'] == {'-O2': '-O3'}
    assert nested['flags']['policy'] == ['-falign-functions=64']
    assert set(nested) == {'flags'}


def test_an_empty_build_is_exactly_an_empty_dict():
    """Absent and empty are one thing: a project that declares nothing.

    The fields are toolchain-specific extras, and a general project has none
    of them — so an unused field is OMITTED, not present-and-empty.  Spelling
    it `{'flags': {'optimize': {}, 'policy': []}, 'module_dirs': []}` would
    put a Fortran-shaped skeleton in every C project's protocol.
    """
    assert normalise_build(None) == {}
    assert normalise_build({'flags': {'policy': []}, 'module_dirs': []}) == {}


def test_the_directories_are_observed_from_the_recorded_commands(tmp_path):
    """`-I`/`-J` on the commands are the authority; both spellings count.

    A declaration kept beside the build could disagree with it, and the
    disagreement is silent — the modules are found where the command says,
    not where a config says.
    """
    tree = tmp_path / 'tree'
    (tree / 'sub' / 'mod').mkdir(parents=True)
    proto = Protocol(compilation=[
        # `-J dir` and `-Jdir` are one fact told two ways.
        _entry('a', f'gfortran -J{tree}/sub/mod -I {tree}/sub/inc -c x.f'),
        _entry('b', f'gfortran -J {tree}/sub/mod -I{tree}/sub/inc -c y.f'),
    ])
    b = capture_build(proto, tree)
    assert b['module_dirs'] == ['${TREE}/sub/mod'], b
    assert b['include_dirs'] == ['${TREE}/sub/inc'], b


def test_a_declared_policy_flag_travels_because_nothing_observes_it():
    """`-falign-functions=64` is on no command, so it must come from config."""
    proto = Protocol(compilation=[_entry('a', 'gfortran -c x.f')])
    b = capture_build(proto, '/nowhere',
                      cfg={'policy_flags': ['-falign-functions=64'],
                           'optimize': {'-O2': '-O3'}})
    assert b['flags']['policy'] == ['-falign-functions=64']
    assert b['flags']['optimize'] == {'-O2': '-O3'}


def test_a_protocol_written_without_build_still_round_trips_the_shape():
    """A file from before the section existed must load to the full shape."""
    d = Protocol(compilation=[_entry('a', 'gfortran -c x.f')]).to_json()
    d.pop('build')
    again = Protocol.from_json(json.loads(json.dumps(d)))
    assert again.to_json()['build'] == {}


# ── prepare: declared, never derived ──────────────────────────

def test_the_prepare_section_is_exactly_what_was_declared():
    """Nothing is derived — a portability patch is not in the shipped source.

    What can be DERIVED is not a prepare op.  Submodules used to be one here,
    derived as a fixed `git submodule update`; that was the wrong place on
    both counts (the fetch has already run by the time this is called, so the
    op could only report "already done", and its check existed only because
    the op might not have run).  Fetching is part of fetching.  So `prepare`
    returns the caller's ops unchanged, and nothing when it declares none.
    """
    assert capture_prepare() == []

    patch = {'op': 'patch', 'check': {'path': 'marker'},
             'run': 'patch -p1 < fix.patch'}
    assert capture_prepare(declared=[patch]) == [patch]


def test_a_declared_prepare_op_keeps_its_place():
    """A patch that must land before another op is not sorted away."""
    first = {'op': 'patch', 'check': {'path': 'a'}, 'run': 'patch -p1 < a'}
    second = {'op': 'patch', 'check': {'path': 'b'}, 'run': 'patch -p1 < b'}
    ops = capture_prepare(declared=[first, second])
    assert ops == [first, second]


def test_the_ops_are_copies_not_the_callers_objects():
    """A caller that keeps its list is not affected by what comes out."""
    op = {'op': 'patch', 'check': {'path': 'm'}, 'run': 'patch -p1'}
    got = capture_prepare(declared=[op])
    got[0]['run'] = 'something else'
    assert op['run'] == 'patch -p1'


def test_a_prepare_op_that_is_not_idempotent_is_refused():
    """No `check` means it runs on every build; no `run` means it can never
    satisfy its own check.  Both are `problems()`, not warnings."""
    bad = Protocol(compilation=[_entry('a', 'gfortran -c x.f')],
                   prepare=[{'op': 'patch', 'run': 'patch -p1'}])
    assert any('check' in w for w in bad.problems())
    worse = Protocol(compilation=[_entry('a', 'gfortran -c x.f')],
                     prepare=[{'op': 'patch', 'check': {'path': 'm'}}])
    assert any('run' in w for w in worse.problems())
    ok = Protocol(compilation=[_entry('a', 'gfortran -c x.f')],
                  prepare=[{'op': 'patch', 'check': {'path': 'm'},
                            'run': 'patch -p1'}])
    assert ok.problems() == []
