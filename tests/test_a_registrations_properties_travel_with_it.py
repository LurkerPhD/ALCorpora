"""A test registration's PROPERTIES travel with the protocol.

A registration is not only a command.  Properties beside it decide what its
exit status MEANS (``WILL_FAIL``), what it can find at run time
(``ENVIRONMENT``, ``ENVIRONMENT_MODIFICATION``), what must run before or
beside it (``FIXTURES_*``, ``PROCESSORS``) and how long it may take
(``TIMEOUT``).  A generated build that registers the command and drops the
rest registers a DIFFERENT test — one whose passing means something else.

Keeping only ``WORKING_DIRECTORY``/``DEPENDS`` was invisible while a replay
ran in a copy of the capture tree: the registry it read was the CAPTURE's
own ``CTestTestfile.cmake``, with everything in it, so the replay's
registrations were never the ones under test.  Measured once the replay's
tree became empty, across two corpora: a dump-and-restore example whose
expected exit-1 was registered ``WILL_FAIL`` failed as a real failure, and a
python suite whose just-built library was put on ``PYTHONPATH`` /
``LD_LIBRARY_PATH`` by ``ENVIRONMENT_MODIFICATION`` died importing it.

The fixture is a real cmake+ninja build, because the properties are read
through CTest's own JSON interface — the thing being pinned is what that
interface hands back and what the generator puts back, not a literal.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not (shutil.which('cmake') and shutil.which('ninja')),
    reason='needs cmake and ninja')


def _corpus(root: Path) -> Path:
    (root / 'source').mkdir(parents=True)
    (root / 'source' / 'main.f90').write_text(
        '      program main\n'
        '        write(*,*) 7\n'
        '      end program main\n')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\n'
        'project(regprops LANGUAGES Fortran)\n'
        'enable_testing()\n'
        f'add_executable(demo "{root}/source/main.f90")\n'
        # A test that is EXPECTED to fail: without WILL_FAIL the same exit
        # status is a failure, so this is the property that decides the
        # verdict rather than the command.
        'add_test(NAME expected_failure COMMAND '
        f'"{shutil.which("cmake")}" -E false)\n'
        'set_tests_properties(expected_failure PROPERTIES WILL_FAIL TRUE)\n'
        # and one that needs its environment set, listing a path
        'add_test(NAME env_test COMMAND '
        f'"{shutil.which("cmake")}" -E true)\n'
        'set_tests_properties(env_test PROPERTIES '
        f'ENVIRONMENT "REGPROPS_ROOT={root}" '
        f'ENVIRONMENT_MODIFICATION "LD_LIBRARY_PATH=path_list_prepend:{root}/lib")\n')
    return root


@pytest.fixture(scope='module')
def proto(tmp_path_factory):
    root = tmp_path_factory.mktemp('regprops')
    _corpus(root)
    build = root / 'build'
    subprocess.run(['cmake', '-S', str(root), '-B', str(build), '-G', 'Ninja',
                    '-DCMAKE_Fortran_COMPILER=gfortran'],
                   check=True, capture_output=True)
    subprocess.run(['cmake', '--build', str(build)],
                   check=True, capture_output=True)
    from alcorpora.onboard.extract import _read_and_fill
    return _read_and_fill(build, root, '', root, root), build, root


def _test(proto, name):
    return next(t for t in proto.tests if t['name'] == name)


def test_an_expected_failure_keeps_the_property_that_makes_it_one(proto):
    p, _b, _r = proto
    assert _test(p, 'expected_failure').get('properties', {}).get(
        'WILL_FAIL') is not None, (
        'the registration that says this test is SUPPOSED to fail was '
        'dropped, so its exit 1 is read as a real failure')


def test_an_environment_property_keeps_its_value_and_its_path(proto):
    p, _b, root = proto
    props = _test(p, 'env_test').get('properties', {})
    assert 'ENVIRONMENT' in props and 'ENVIRONMENT_MODIFICATION' in props, props
    mods = props['ENVIRONMENT_MODIFICATION']
    assert isinstance(mods, list), mods
    # The path is re-rooted; the runner's own `NAME=op:` syntax is not.
    joined = ';'.join(mods)
    assert 'path_list_prepend:' in joined, joined
    assert str(root) not in joined, (
        'the capture tree is still named absolutely, so the replay would '
        f'point its own run at a tree it does not have: {joined}')


def test_a_property_reaches_the_generated_build(proto, tmp_path: Path):
    """The generator puts every property back — the round trip, not the read."""
    p, _b, _r = proto
    from alcorpora.flat_cmake import flat_cmake
    out = flat_cmake(p, tree=tmp_path / 'tree', corpus=tmp_path / 'corpus')
    text = Path(out).read_text(encoding='utf-8')
    assert 'WILL_FAIL' in text, text
    assert 'ENVIRONMENT_MODIFICATION' in text, text
    assert '_BACKTRACE' not in text, (
        'CMake\'s own bookkeeping came along, and CMake refuses it')
