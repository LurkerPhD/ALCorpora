"""Tests for unique CTest ID assignment and strict 1-to-1 suite reconciliation."""

from __future__ import annotations

from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import Protocol
from alcorpora.verification_plan import Golden, Run, Target, VerificationPlan
from alcorpora.verify.suite import Case, Env, _discover_registered, _finish, _parse_suite


def _plan() -> VerificationPlan:
    return VerificationPlan(
        target=Target(kind='tree'),
        cases={'kind': 'build_system_tests'},
        run=Run(kind='suite', argv=('ctest', '-V'), exit_accept=(0,),
                case_timeout_s=60),
        golden=Golden(source='none', root='{origin}', stamp='x'),
        summary={'require_zero': ['diff', 'crash', 'timeout'],
                 'require_min': {'pass': 1}})


def _cases(ids: list[str]) -> list[Case]:
    return [Case(id=i, input=Path(), work=Path()) for i in ids]


def test_duplicate_names_with_different_commands_register_and_discover_both(tmp_path: Path):
    tests = [
        {'name': 'model', 'command': ['${TREE}/build/multicharge-tester', 'model']},
        {'name': 'model', 'command': ['${TREE}/build/dftd4-tester', 'model']},
        {'name': 'extra', 'command': ['${TREE}/build/extra-tester']},
    ]
    proto = Protocol(tests=tests)
    cmake_path = flat_cmake(proto, tree=tmp_path / 'replay')
    cmake_text = Path(cmake_path).read_text(encoding='utf-8')
    assert 'add_test(NAME "model" COMMAND' in cmake_text
    assert 'multicharge-tester" "model")' in cmake_text
    assert 'add_test(NAME "model__dup2" COMMAND' in cmake_text
    assert 'dftd4-tester" "model")' in cmake_text
    assert 'add_test(NAME "extra" COMMAND' in cmake_text

    env = Env(
        target=tmp_path / 'replay',
        tree=tmp_path / 'replay',
        origin=tmp_path / 'origin',
        results=tmp_path / 'results',
        corpus=tmp_path,
        protocol_tests=tests,
    )
    discovered = [c.id for c in _discover_registered({}, env, _plan())]
    assert discovered == ['model', 'model__dup2', 'extra']


def test_summary_only_fewer_ran_is_rejected():
    out = '100% tests passed, 0 tests failed out of 1\n'
    cases = _cases(['model', 'model__dup2'])
    res = _parse_suite(_plan(), out, 0, 0.0, cases)
    suite = _finish(
        _plan(),
        res,
        Env(target=Path(), tree=Path(), origin=Path(), results=Path(), corpus=Path()),
    )
    assert not suite.ok
    assert all(r.verdict == 'diff' for r in res)


def test_partial_ctest_ledger_missing_declared_test_fails():
    out = (
        '1/1 Test #1: model ............................   Passed    0.10 sec\n'
        '100% tests passed, 0 tests failed out of 1\n'
    )
    cases = _cases(['model', 'extra'])
    res = _parse_suite(_plan(), out, 0, 0.0, cases)
    verdicts = {r.id: r.verdict for r in res}
    assert verdicts['model'] == 'pass'
    assert verdicts['extra'] == 'diff'
    assert 'not executed' in next(r.detail for r in res if r.id == 'extra')


def test_same_count_substituted_test_fails():
    out = (
        '1/2 Test #1: a ................................   Passed    0.10 sec\n'
        '2/2 Test #2: x ................................   Passed    0.10 sec\n'
        '100% tests passed, 0 tests failed out of 2\n'
    )
    cases = _cases(['a', 'b'])
    res = _parse_suite(_plan(), out, 0, 0.0, cases)
    verdicts = {r.id: r.verdict for r in res}
    assert verdicts['a'] == 'pass'
    assert verdicts['b'] == 'diff'
    assert verdicts['x'] == 'diff'
    assert 'unexpected' in next(r.detail for r in res if r.id == 'x')


def test_duplicate_execution_of_one_test_fails():
    out = (
        '1/2 Test #1: a ................................   Passed    0.10 sec\n'
        '2/2 Test #2: a ................................   Passed    0.10 sec\n'
        '100% tests passed, 0 tests failed out of 2\n'
    )
    cases = _cases(['a', 'b'])
    res = _parse_suite(_plan(), out, 0, 0.0, cases)
    verdicts = {r.id: r.verdict for r in res}
    assert verdicts['a'] == 'diff'
    assert 'duplicate' in next(r.detail for r in res if r.id == 'a')
    assert verdicts['b'] == 'diff'


def test_exact_one_to_one_match_passes():
    out = (
        '1/2 Test #1: model ............................   Passed    0.10 sec\n'
        '2/2 Test #2: model__dup2 ......................   Passed    0.20 sec\n'
        '100% tests passed, 0 tests failed out of 2\n'
    )
    cases = _cases(['model', 'model__dup2'])
    res = _parse_suite(_plan(), out, 0, 0.0, cases)
    suite = _finish(
        _plan(),
        res,
        Env(target=Path(), tree=Path(), origin=Path(), results=Path(), corpus=Path()),
    )
    assert suite.ok
    assert [r.verdict for r in res] == ['pass', 'pass']
