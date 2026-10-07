"""Our own scratch must be invisible to the search that reads the project.

The samples keep their `CMakeLists.txt` at the benchmark directory's TOP, so
their source root IS the benchmark directory — and that is what used to put
`.work/` inside the tree the self-check mirrored:

* `_mirror` copied the tree to `${tree}/.work/tree`, so the destination was
  INSIDE the source.  Copying then copied the copy, which contains the copy:
  measured, `shutil.copytree` recursed until the interpreter's stack ran out
  (the traceback surfaced inside `fnmatch.filter`).  The mirror is GONE —
  the replay now builds in an empty tree (see `selfcheck.self_check`), so
  there is no copy to recurse and no second copy of the project to find.
* `.work/tree` was a mirror of the WHOLE project, so an unfiltered case
  search found the project's declaration twice.  `_locate` then refused —
  correctly, by its own rule — as ambiguous, over a file that was ours, not
  the project's.  This half is about the SEARCH, not the mirror, and it
  still holds: a `.work` a previous run left must not read as a declaration.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import _find_case_dirs, _find_case_lists


def test_the_case_search_skips_our_own_scratch(tmp_path: Path):
    """The mirrored copy must not read as a second declaration."""
    tree = tmp_path / 'proj'
    (tree / 'verification' / 'c1').mkdir(parents=True)
    (tree / 'verification' / 'c1' / 'c1.in').write_text('deck\n')
    # What a previous capture of THIS project left: a mirror under `.work`.
    (tree / '.work' / 'tree' / 'verification' / 'c1').mkdir(parents=True)
    (tree / '.work' / 'tree' / 'verification' / 'c1' / 'c1.in').write_text('deck\n')

    found = _find_case_dirs(tree)
    assert found == [tree / 'verification'], found


def test_the_case_list_search_skips_our_own_scratch(tmp_path: Path):
    tree = tmp_path / 'proj'
    tree.mkdir()
    (tree / 'cases.txt').write_text('c1.in\n')
    (tree / '.work' / 'tree').mkdir(parents=True)
    (tree / '.work' / 'tree' / 'cases.txt').write_text('c1.in\n')

    assert _find_case_lists(tree) == [tree / 'cases.txt']
