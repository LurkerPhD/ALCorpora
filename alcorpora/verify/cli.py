"""Run a project's verification protocol, from the command line.

A project is described by its verification protocol, so there is ONE command
and it takes the build tree holding that plan:

    # the whole plan
    python3 -m alcorpora.verify.cli <build tree>

    # one case, and whatever it restarts from
    python3 -m alcorpora.verify.cli <build tree> --case <id>

    # what the plan would discover and run, without running it
    python3 -m alcorpora.verify.cli <build tree> --list

Exit status is the plan's verdict: 0 when the plan's own summary is met, 1
otherwise, 2 when something crashed.  A caller can branch on it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import reference, suite

#: Where a corpus's plan lives, under its build directory.
PLAN_NAME = 'verification_plan.json'


def _target(plan, build_dir: Path, exe: Path | None) -> Path | None:
    """Where the product under test is, from the plan's declared candidates.

    The plan says which product is under test AND the directories it may be
    in (`target.dirs`); the mechanism resolves by name, taking the one that
    is there.  `--exe` overrides, for an experiment against some other build.
    """
    if exe is not None:
        return Path(exe)
    if plan.target.kind != 'product':
        return reference.resolve_tree(plan, build_dir)
    return reference.resolve_product(plan, build_dir)


def _plan_and_env(build_dir: Path, origin: Path | None,
                  exe: Path | None = None,
                  protocol: Path | None = None,
                  tree: Path | None = None,
                  corpus: Path | None = None):
    from alcorpora.verification_plan import VerificationPlan
    plan = VerificationPlan.load(build_dir / PLAN_NAME)
    # WHERE the protocol is, and where the run's roots are, are the PLAN's to
    # declare (with the CLI able to override), never a name baked in here: a
    # file called `protocol_fortran.json` or a directory called `curr` is a
    # fact about one project's old harness, and a mechanism that assumes
    # either is coupled to that project.
    proto = protocol or (build_dir / plan.protocol if plan.protocol
                         else build_dir / 'protocol.json')
    # THE TREE the plan's `${TREE}` denotes — the tree the run happens in.  It
    # is NOT the place the plan's file sits: a plan is written once and run
    # against a build somewhere (the reference tree, or a replay), so which
    # tree that is belongs to the RUN, exactly as the origin and the target
    # do.  `--tree` names it; the default is the build directory, which is
    # right for a plan run in the tree it was captured from.
    tree_dir = Path(tree).resolve() if tree else build_dir
    # `${CORPUS}` is the corpus checkout the plan/protocol sit beside -- what
    # a shipped resource is spelled against.  Like `--tree` it belongs to the
    # RUN, because the same plan is run against a different checkout.
    corpus_dir = Path(corpus).resolve() if corpus else None
    cfg = {'target_dir': str(build_dir), 'tree_root': str(tree_dir),
           'protocol': str(proto), '_config_dir': build_dir,
           'corpus_root': str(corpus_dir) if corpus_dir else None}
    env = reference.plan_env(plan, build_dir, cfg,
                         origin_dir=origin or build_dir / 'origin_release',
                         exe_path=_target(plan, tree_dir, exe))
    env.tree = tree_dir
    return plan, env


def _resolve_selectors(selectors: list[str], cases: list) -> list[str]:
    """Turn each ``--case`` selector into the case ids it names.

    A selector is a case id, or the DECK's own relative path — the spelling
    the flow that attributes a single symptom has, because it is looking at
    one deck's output (``vic/7/S30``).  A prefix matches, as the flag this
    replaces did.

    It is resolved HERE rather than in the runner so that the runner's
    contract stays "a set of case ids", and it is refused when it names
    nothing: a selector that matched no case would run an empty suite and
    report it clean, which is the one failure attribution cannot survive.
    """
    picked: list[str] = []
    for sel in selectors:
        exact = [c.id for c in cases if c.id == sel]
        if exact:
            hits = exact
        else:
            low = sel.lower().rstrip('/')
            hits = [c.id for c in cases
                    if str(c.deck_rel or '').lower().startswith(low)
                    or c.id.lower().startswith(low)]
        if not hits:
            raise SystemExit(
                f'ERROR: --case {sel!r} names no case this plan discovers.\n'
                f'       A case id looks like {cases[0].id!r}; a deck prefix '
                f'like a deck_rel, e.g. {next((str(c.deck_rel) for c in cases if c.deck_rel), "<<none>>")!r}')
        if len(hits) > 1:
            print(f'[bench] {sel!r} matched {len(hits)} cases: '
                  f'{", ".join(sorted(hits)[:6])}'
                  f'{" ..." if len(hits) > 6 else ""}', file=sys.stderr)
        picked.extend(hits)
    return picked


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description='Run a verification protocol (verification_plan.json)')
    p.add_argument('build_dir',
                   help='the build tree holding verification_plan.json')
    p.add_argument('--case', '-t', action='append', default=[],
                   metavar='ID',
                   help='run only this case (repeatable); its restart '
                        'prerequisites are included automatically')
    p.add_argument('--origin', '-b', type=Path, default=None,
                   help='the golden origin (default: <build>/origin_release)')
    p.add_argument('--protocol', type=Path, default=None,
                   help='the build protocol this plan belongs to (default: '
                        'the plan\'s own `protocol`, or <build>/protocol.json)')
    p.add_argument('--tree', type=Path, default=None,
                   help='the tree the plan runs in — what its ${TREE} means. '
                        'A plan is written once and run against a build '
                        'somewhere, so this belongs to the run (default: the '
                        'build directory)')
    p.add_argument('--corpus', type=Path, default=None,
                   help='the corpus checkout the plan sits beside — what its '
                        '${CORPUS} means. A shipped resource is spelled '
                        'against it, so it belongs to the RUN (default: none, '
                        'which refuses a plan that carries ${CORPUS})')
    p.add_argument('--exe', '-x', type=Path, default=None,
                   help='the binary under test (default: <build>/curr/bin/'
                        '<product>, then <build>/bin/<product>)')
    p.add_argument('--jobs', '-j', type=int, default=None,
                   help='parallelism for a suite run (default: all cores)')
    p.add_argument('--list', action='store_true',
                   help='print the cases the plan discovers, and stop')
    args = p.parse_args(argv)

    build_dir = Path(args.build_dir).resolve()
    if not (build_dir / PLAN_NAME).is_file() and \
            not (build_dir / (PLAN_NAME + '.gz')).is_file():
        print(f'ERROR: no {PLAN_NAME} under {build_dir}', file=sys.stderr)
        return 1

    plan, env = _plan_and_env(build_dir, args.origin, args.exe, args.protocol,
                              args.tree, args.corpus)
    # `-j` is a DELIBERATE override for an experiment.  Without it the width
    # stays whatever the plan declares, because a suite's width is part of its
    # measurement — re-deriving it from the core count here would discard the
    # declared value a second time, after `reference.plan_env` had already
    # honoured it.
    if args.jobs:
        env.jobs = args.jobs

    cases = suite.discover(plan, env)
    if args.list:
        for case in cases:
            print(case.id)
        return 0

    only = _resolve_selectors(args.case, cases) if args.case else None
    result = suite.run(plan, env, only=only)
    print(result.output, end='')
    if not result.ok and result.counts.crash:
        # A crash is not a difference: say so in the status too, so a caller
        # branching on the exit code does not read "it ran and differed".
        return 2
    return 0 if result.ok else 1


if __name__ == '__main__':
    sys.exit(main())
