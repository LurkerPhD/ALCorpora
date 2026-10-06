"""A consumer may keep the corpora in a root of its own, disjoint from ours.

`admit.py --out-root` exists so a consumer (ALForce) can hold the corpora it
depends on OUTSIDE this repo, while this repo's own `benchmark/` stays what
its regression uses.  Two roots, two `benchmark.csv`s, and neither may
overwrite the other — which is why the two must be DISJOINT: a root nested
inside (or containing) the other would let one re-prove write the other's row.

The default is untouched: without `--out-root`, `M['BENCH']` is the repo's own
`benchmark/` and every existing caller behaves exactly as before.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_ADMIT = REPO / 'admit.py'


def _admit_module():
    spec = importlib.util.spec_from_file_location('admit_out_root', _ADMIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _namespace(admit) -> dict:
    """The mechanical half, with the build stubbed out.

    This test is about WHERE a project is admitted, not about building it, so
    the real namespace is taken and the functions `main` reaches before it
    writes anything are replaced: `fetch` lays down a folder, and `native`
    reports a build that did not work, so the flow stops at REFUSED and
    touches nothing.  The agent is made unreachable (`--agent-cmd false`) so
    no seam is ever asked.
    """
    M = admit.fetch_namespace()
    M['next_number'] = lambda bench: 7
    M['fetch'] = lambda source, dest: dest.mkdir(parents=True, exist_ok=True)
    M['native'] = lambda src, args: (False, 'stub: not built', [])
    return M


def _run(admit, M, *cli):
    return admit.main([*cli, '--agent-cmd', 'false'], namespace=M)


def test_out_root_is_refused_when_it_is_the_repo_benchmark(capsys):
    admit = _admit_module()
    M = _namespace(admit)
    rc = _run(admit, M, 'some/local/path', '--out-root', str(M['BENCH']))
    assert rc == 2
    assert 'disjoint' in capsys.readouterr().err


def test_out_root_is_refused_when_it_CONTAINS_the_repo_benchmark(capsys):
    """Nesting either way overlaps: the outer root's CSV would be shared."""
    admit = _admit_module()
    M = _namespace(admit)
    outer = Path(M['BENCH']).parents[1]
    rc = _run(admit, M, 'some/local/path', '--out-root', str(outer))
    assert rc == 2
    assert 'disjoint' in capsys.readouterr().err


def test_a_disjoint_out_root_rebinds_both_globals(tmp_path: Path):
    """The point of the flag: BENCH and BENCH_CSV follow the out-root."""
    admit = _admit_module()
    M = _namespace(admit)
    root = (tmp_path / 'their-benchmark').resolve()
    _run(admit, M, 'some/local/path', '--out-root', str(root), '--number', '901')
    assert Path(M['BENCH']) == root
    assert Path(M['BENCH_CSV']) == root / 'benchmark.csv'
    # ...and the repo's own benchmark/ was never pointed at.
    assert Path(M['BENCH_CSV']) != REPO / 'benchmark' / 'benchmark.csv'
