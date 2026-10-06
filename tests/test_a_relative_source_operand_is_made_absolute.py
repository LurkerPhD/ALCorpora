"""A command's relative SOURCE operand is re-spelled to the unit's own source.

A make build runs each command in its own directory and names its sources
RELATIVELY:

    gfortran -g -c -o bldpk.o bldpk.f        (cwd: source/mds)

A replay that runs that command in a generated tree finds no ``bldpk.f`` there
— the sources live in the checkout, whose absolute paths are already in the
corpus's own ``file`` field.  Left relative, the command depends on the
sources being staged into the replay tree, which is staging nobody declared
(measured: NASTRAN-95, 1831 units, every source operand relative).

So the capture re-spells the operand to the RESOLVED source — the unit's own
``file`` — the same way it already re-spells a ``-J``/``-I`` operand.  A bare
token that does NOT resolve to the source (a flag value, a name) is left
alone.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import _absolutise_paths


def test_a_relative_source_operand_is_made_absolute():
    src = Path('/checkout/source/mds/bldpk.f')
    out = _absolutise_paths(
        'gfortran -g -c -o bldpk.o bldpk.f', '/checkout/source/mds', src)
    assert '/checkout/source/mds/bldpk.f' in out, out
    assert ' bldpk.f' not in out, out


def test_a_source_named_the_same_but_elsewhere_is_left_to_the_caller():
    """Only a bare token that resolves to THIS unit's source is rewritten.

    A different unit's source (or any other bare name) is not this unit's
    business, and rewriting it would link the wrong file.
    """
    src = Path('/checkout/source/mds/bldpk.f')
    out = _absolutise_paths(
        'gfortran -c -o a.o other.f', '/checkout/source/mds', src)
    assert out == 'gfortran -c -o a.o other.f', out


def test_flag_operands_still_resolve_against_the_directory():
    """The existing rule is unchanged: a relative -J/-I operand is re-spelled."""
    out = _absolutise_paths(
        'gfortran -Jmods -c -o a.o a.f', '/checkout/src',
        Path('/checkout/src/a.f'))
    assert '/checkout/src/mods' in out, out


def test_a_command_without_a_source_is_untouched():
    out = _absolutise_paths('ar qc lib.a a.o', '/checkout/lib', None)
    assert out == 'ar qc lib.a a.o', out
