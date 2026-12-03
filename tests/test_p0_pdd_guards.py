"""Regression guards for P0 PDD defects:
1. Degenerate volatile shapes (pure `#`/`@` with no literal anchor) must not
   become ``drop`` regexes that swallow arbitrary numeric or path lines.
2. ``VerificationPlan.problems()`` rejects invalid or overbroad ``drop`` and
   invalid ``forbid`` regexes.
3. ``artifact`` assertions with ``forbid`` reject outputs containing fatal
   error markers (including during reference capture).
"""

from __future__ import annotations

from pathlib import Path

from alcorpora import volatiles
from alcorpora.verification_plan import (
    Golden,
    Run,
    Target,
    VerificationPlan,
)
from alcorpora.verify.suite import Case, Env, _check_assertions


def test_is_degenerate_shape():
    assert volatiles.is_degenerate_shape('#')
    assert volatiles.is_degenerate_shape('@')
    assert volatiles.is_degenerate_shape('# #')
    assert volatiles.is_degenerate_shape('   ')
    assert not volatiles.is_degenerate_shape('END TIME: #')
    assert not volatiles.is_degenerate_shape('PATH: @')


def _sample_plan(assertions: tuple[dict, ...]) -> VerificationPlan:
    return VerificationPlan(
        target=Target(kind='product', product='prog', dirs=('{tree}',)),
        cases={'kind': 'one_per_dir', 'root': '${TREE}/cases'},
        inputs={'from': 'case_dir'},
        run=Run(kind='process', argv=('{target}', '{input.name}'),
                    exit_accept=(0,), case_timeout_s=30),
        produced=({'name': '{work}/{input.stem}.out', 'as': 'out'},),
        golden=Golden(source='reference_run', root='{origin}',
                      path='{case_id}/{input.stem}.out'),
        assertions=assertions,
        summary={'require_zero': ('diff', 'crash', 'timeout'),
                 'require_min': {'pass': 1}},
    )


def test_verification_plan_rejects_overbroad_and_invalid_drop_regex():
    bad_float = _sample_plan((
        {'kind': 'text_lockstep', 'produced': '{out}', 'reference': '{golden}',
         'drop': [r'^\s*\s*[\d.]+(?:[eEdD][-+]?\d+)?\s*\s*$']},
    ))
    assert any('too broad' in p for p in bad_float.problems())

    bad_path = _sample_plan((
        {'kind': 'text_lockstep', 'produced': '{out}', 'reference': '{golden}',
         'drop': [r'^\s*\s*/[^\s]*\s*\s*$']},
    ))
    assert any('too broad' in p for p in bad_path.problems())

    bad_syntax = _sample_plan((
        {'kind': 'text_lockstep', 'produced': '{out}', 'reference': '{golden}',
         'drop': [r'[unclosed']},
    ))
    assert any('invalid regex' in p for p in bad_syntax.problems())

    good = _sample_plan((
        {'kind': 'artifact', 'path': '{out}', 'exists': True,
         'forbid': ['SYSTEM FATAL MESSAGE']},
        {'kind': 'text_lockstep', 'produced': '{out}', 'reference': '{golden}',
         'drop': [r'^\s*\d+\s*$', r'^\s*DATE:']},
    ))
    assert good.problems() == []


def test_artifact_forbid_rejects_fatal_output(tmp_path: Path):
    out_file = tmp_path / 'case1.out'
    out_file.write_text('UNABLE TO OPEN THE FOLLOWING NASINFO FILE\n')

    plan = _sample_plan((
        {'kind': 'artifact', 'path': '{out}', 'exists': True,
         'forbid': ['UNABLE TO OPEN THE FOLLOWING NASINFO FILE']},
    ))
    env = Env(tree=tmp_path, target=tmp_path / 'prog', origin=tmp_path,
              results=tmp_path, corpus=tmp_path)
    case = Case(id='c1', work=tmp_path, input=tmp_path / 'c1.inp',
                produced={'out': str(out_file)})

    res = _check_assertions(plan, env, case)
    assert res is not None and res.verdict == 'diff'
    assert 'matched forbid' in res.detail

    out_file.write_text('NORMAL COMPLETION\n')
    assert _check_assertions(plan, env, case) is None
