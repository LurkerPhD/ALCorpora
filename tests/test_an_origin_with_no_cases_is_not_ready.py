"""An origin with NO cases is NOT ready — an empty discovery is not agreement.

`origin_ready` answers "can this origin judge a run", and a golden-file corpus
answers it by checking every declared case's golden is present.  The check ran
over `discover(plan, env)`, which finds the cases under `${TREE}/verification`.
On a tree where that has not been deployed yet, `discover` returns NOTHING, the
loop body never runs, and the function answered **True** about an origin with no
goldens at all.  The caller then skipped the reference run and every case failed
with "no golden".

Measured: NASTRAN-95 on a clean `build_nastran` — `origin_ready` said ready,
`origin_release` was never built, and the baseline reported 132/132
`no golden for <case>`.

An empty discovery is the chicken-and-egg state (the reference run is what
would populate the cases root), so it must read as "not ready" — which is what
makes the caller build the origin.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.verify import suite
from alcorpora.verification_plan import (
    Golden, Run, Target, VerificationPlan,
)


def _plan() -> VerificationPlan:
    return VerificationPlan(
        plan_version=1,
        target=Target(kind='product', product='x'),
        cases={'kind': 'one_per_dir', 'root': '${TREE}/verification',
               'id': {'from': 'dirname'}, 'input': {'name': '{id}.inp'}},
        inputs={'from': 'case_dir'},
        staging=(),
        run=Run(kind='process', argv=('{target}', '{input.name}'),
                cwd='{work}', exit_accept=(0,), case_timeout_s=60),
        produced=({'name': '{input.stem}.out', 'as': 'out'},),
        golden=Golden(source='reference_run', root='{origin}',
                      path='{case_id}/{input.stem}.out'),
        assertions=({'kind': 'artifact', 'path': '{out}', 'exists': True},),
        report={'repeats': 1},
        summary={'require_zero': ('diff', 'crash', 'timeout'),
                 'require_min': {'pass': 1}},
    )


def _env(tmp: Path):
    return suite.Env(target=tmp / 'tree' / 'x', tree=tmp / 'tree',
                     origin=tmp / 'origin', results=tmp / 'results')


def _deploy_case(tmp: Path) -> None:
    d = tmp / 'tree' / 'verification' / 'D01'
    d.mkdir(parents=True)
    (d / 'D01.inp').write_text('deck\n')


def test_no_cases_discovered_is_not_ready(tmp_path):
    """The cases root is absent ⇒ nothing discovered ⇒ MUST be not-ready."""
    (tmp_path / 'tree').mkdir()
    assert suite.origin_ready(_plan(), _env(tmp_path)) is False, (
        'an origin with no cases was called ready — the caller would skip the '
        'reference run and every case would fail "no golden"')


def test_cases_without_goldens_is_not_ready(tmp_path):
    _deploy_case(tmp_path)
    (tmp_path / 'origin').mkdir()
    assert suite.origin_ready(_plan(), _env(tmp_path)) is False


def test_cases_with_goldens_is_ready(tmp_path):
    _deploy_case(tmp_path)
    g = tmp_path / 'origin' / 'D01'
    g.mkdir(parents=True)
    (g / 'D01.out').write_text('result\n')
    assert suite.origin_ready(_plan(), _env(tmp_path)) is True
