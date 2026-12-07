"""A submodule's dependency on its ancestor must be in the module graph.

The graph is what ORDERS a generated build.  A flat build compiles every unit
as a custom command with no edge of its own, so the only thing that can put a
provider before its consumer is this graph — and the compiler's own scan
cannot help, because the build system never sees the sources as targets.

The relation has two spellings and only one was read. ``use foo`` was; being
an EXTENSION of ``foo`` was not, so a unit starting ``submodule (foo) bar``
had no edge to the unit that defines ``foo`` and the build was free to
compile it first:

    Fatal Error: Module file 'foo.smod' has not been generated

Measured on a corpus that decomposes its modules into submodules.  It went
unnoticed while the replay compiled in a MIRROR of the capture tree, which
already held every ``.smod`` the capture's own build had written — an empty
tree is what makes the ordering the only thing that can supply them.

The LAST name in the ancestor list is the one that matters: ``submodule
(a:b) c`` extends ``b``, and ``b`` is what ``c`` needs compiled first.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import _module_edges


def _edges(tmp_path: Path, text: str):
    src = tmp_path / 'u.f90'
    src.write_text(text, encoding='utf-8')
    return _module_edges(src)


def test_a_submodule_needs_the_module_it_extends(tmp_path: Path):
    _provides, uses = _edges(tmp_path, 'submodule (ancestor) part\nendsubmodule\n')
    assert uses == ('ancestor',), uses


def test_a_nested_submodule_needs_its_immediate_ancestor(tmp_path: Path):
    """`submodule (a:b) c` extends `b`, not `a`."""
    _provides, uses = _edges(tmp_path, 'submodule (top:mid) leaf\nend\n')
    assert uses == ('mid',), uses


def test_use_edges_are_unchanged(tmp_path: Path):
    """The relation that was already read keeps its answer, and the two are
    one list: a unit that does both needs both providers."""
    _provides, uses = _edges(
        tmp_path,
        'submodule (ancestor) part\n  use helper\n  use, intrinsic :: iso_c_binding\nend\n')
    assert set(uses) == {'ancestor', 'helper'}, uses


def test_non_intrinsic_use_edges_are_recorded(tmp_path: Path):
    """`use, non_intrinsic :: mod` names a project module dependency."""
    _provides, uses = _edges(
        tmp_path,
        'module consumer\n  use, non_intrinsic :: consts_mod, only : RP\n'
        '  use, intrinsic :: iso_c_binding\nend\n')
    assert uses == ('consts_mod',), uses
