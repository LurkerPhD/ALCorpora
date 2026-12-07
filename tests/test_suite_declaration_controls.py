"""Tests for declared suite controls (`case_timeout_s`, `suite_exclude`)."""

from __future__ import annotations

import json
from pathlib import Path

from alcorpora.onboard.extract import _corpus_rules, _verification_from_registry
from alcorpora.private_protocol import Protocol
from alcorpora.verification_plan import VerificationPlan
from alcorpora.verify.suite import Env, discover


def _proto_with_tests(*names: str) -> Protocol:
    return Protocol(tests=[{'name': n} for n in names])


def test_default_suite_controls_keep_60s_and_no_exclude(tmp_path: Path):
    plan_data = _verification_from_registry(_proto_with_tests('t1'), tmp_path, tmp_path)
    assert plan_data['run']['case_timeout_s'] == 60
    assert '--timeout' in plan_data['run']['argv']
    idx = plan_data['run']['argv'].index('--timeout')
    assert plan_data['run']['argv'][idx + 1] == '60'
    assert '-E' not in plan_data['run']['argv']
    assert 'exclude_pattern' not in plan_data['cases']


def test_declared_case_timeout_and_suite_exclude_propagate(tmp_path: Path):
    decl = tmp_path / 'declaration.json'
    decl.write_text(json.dumps({
        'suite_jobs': 4,
        'case_timeout_s': 240,
        'suite_exclude': 'stress|slow',
    }))
    rules = _corpus_rules(decl)
    assert rules['suite_jobs'] == 4
    assert rules['case_timeout_s'] == 240
    assert rules['suite_exclude'] == 'stress|slow'

    proto = _proto_with_tests('unit_a', 'bobyqa_stress_c', 'unit_b', 'slow_case')
    plan_data = _verification_from_registry(proto, tmp_path, tmp_path, rules=rules)
    plan = VerificationPlan.from_json(plan_data)
    assert plan.problems() == []
    assert plan.run.case_timeout_s == 240
    assert plan.run.jobs == 4
    assert '-E' in plan.run.argv
    e_idx = plan.run.argv.index('-E')
    assert plan.run.argv[e_idx + 1] == 'stress|slow'
    t_idx = plan.run.argv.index('--timeout')
    assert plan.run.argv[t_idx + 1] == '240'
    assert plan.cases['exclude_pattern'] == 'stress|slow'

    env = Env(
        target=tmp_path,
        tree=tmp_path,
        origin=tmp_path,
        results=tmp_path,
        protocol_tests=proto.tests,
    )
    cases = discover(plan, env)
    assert [c.id for c in cases] == ['unit_a', 'unit_b']
