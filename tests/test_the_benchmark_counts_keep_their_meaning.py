"""The benchmark counts keep their meaning.

``BenchCounts`` is the shape a verification run's results take inside the
tool: which kinds are counted, how a tag reads back, and how a zero renders.
The counts' own reading rules (a comma, a colour escape, "nothing seen is not
a pass") are tested next to the parser in ALForce's flow tests; what is here
is the type's own contract, in the package that defines it.
"""
from __future__ import annotations

from alcorpora.verify.counts import BenchCounts

_SAMPLE = """PASS: 131
        CRASHED(exit=-11)   D11-01-1A       0.5s
        FAIL        D11-01-1B       10 diffs
        TIMEOUT     T03-13-1A       10.0s
        SLOW        S01-01-1A       99.9s
        PASS: 128
    """


def test_the_sample_output_parses_to_its_kinds():
    c = BenchCounts.parse(_SAMPLE)
    assert c.p == 128          # the last PASS: line is the verdict
    assert c.crash == 1
    assert c.timeout == 2      # TIMEOUT + SLOW share the slow/timeout kind
    assert c.diff == 1


def test_empty_output_parses_to_nothing():
    c = BenchCounts.parse('')
    assert (c.p, c.crash, c.timeout, c.diff) == (0, 0, 0, 0)


def test_clean_needs_no_failures():
    assert BenchCounts(p=10).is_clean()
    assert not BenchCounts(p=9, diff=1).is_clean()
    assert not BenchCounts(p=9, crash=1).is_clean()
    assert not BenchCounts(p=9, timeout=1).is_clean()


def test_a_tag_reads_back_its_count():
    c = BenchCounts(p=5, crash=1, timeout=2, diff=3)
    assert c.tag_count('PASS') == 5
    assert c.tag_count('BUILD_FAIL') == 1
    assert c.tag_count('CRASHED') == 1
    assert c.tag_count('DIFF') == 3
    assert c.tag_count('TIMEOUT') == 2
    assert c.tag_count('SLOW') == 2
    assert c.tag_count('F2C_FAIL') == 0


def test_a_zero_count_renders_as_a_bare_status():
    out = BenchCounts().format('PASS')
    assert '(0)' not in out
    assert 'PASS' in out
