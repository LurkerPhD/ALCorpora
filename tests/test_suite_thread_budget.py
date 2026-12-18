"""Parallel suite runs budget OpenMP/BLAS threads per job."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from alcorpora.verify import suite
from alcorpora.verify.suite import _THREAD_BUDGET_VARS, Env, _suite_env


def test_parallel_jobs_split_the_cores_between_them():
    out = _suite_env(8, base_env={}, cpu_count=24)
    assert {v: out[v] for v in _THREAD_BUDGET_VARS} == dict.fromkeys(_THREAD_BUDGET_VARS, '3')


def test_more_jobs_than_cores_still_leaves_one_thread_each():
    out = _suite_env(8, base_env={}, cpu_count=4)
    assert {v: out[v] for v in _THREAD_BUDGET_VARS} == dict.fromkeys(_THREAD_BUDGET_VARS, '1')


def test_a_single_job_is_left_alone():
    out = _suite_env(1, base_env={}, cpu_count=24)
    assert not set(_THREAD_BUDGET_VARS) & set(out)


def test_a_caller_supplied_thread_count_is_kept():
    out = _suite_env(8, base_env={'OMP_NUM_THREADS': '5'}, cpu_count=24)
    assert out['OMP_NUM_THREADS'] == '5'
    for var in _THREAD_BUDGET_VARS:
        if var != 'OMP_NUM_THREADS':
            assert out[var] == '3'


def test_run_suite_hands_the_budgeted_env_to_the_runner(monkeypatch, tmp_path: Path):
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(stdout='', stderr='', returncode=0)

    monkeypatch.setattr(subprocess, 'run', fake_run)
    monkeypatch.setattr(suite.os, 'cpu_count', lambda: 24)
    for var in _THREAD_BUDGET_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(suite, '_parse_suite', lambda *a, **k: [])
    plan = SimpleNamespace(run=SimpleNamespace(
        argv=['ctest'], cwd='', case_timeout_s=60))
    env = Env(target=tmp_path, tree=tmp_path, origin=tmp_path,
              results=tmp_path, jobs=8)

    suite._run_suite(plan, env, [])

    assert seen['env']['OMP_NUM_THREADS'] == '3'
