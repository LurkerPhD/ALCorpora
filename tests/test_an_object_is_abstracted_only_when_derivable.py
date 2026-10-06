"""A link operand is abstracted to `@{objects}` ONLY when it is derivable.

`@{objects}` expands from the units the build SELECTED — one object per stem,
the object the stem's own compile entry writes.  That is what makes a
converted unit's `.f.o` become its `.cpp.o` at link time, which is the whole
point of the placeholder.

But a build may compile ONE source into SEVERAL objects.  Two cases, and they
are NOT the same:

* the copies differ in a FLAG — fmt compiles `src/os.cc` into the library's
  object AND, with `-DFMT_HEADER_ONLY`, into one per test target.  Those are
  DIFFERENT translation units, so a link operand naming the other one is NOT
  derivable and stays verbatim.  Measured: fmt's `format-impl-test` links the
  header-only build (which defines `report_system_error`); abstracting it to
  the library's object dropped the symbol.  The same shape made a library
  whose PIC object was a per-target build link a non-PIC object instead
  (`relocation ... can not be used when making a shared object`).
* the copies differ ONLY in a PATH — LAPACK compiles 72 TESTING helpers once
  per driver (c/d/s/z) with identical flags, and the output and the scanned
  source's preprocessed intermediate are the only difference.  Those ARE the
  same translation unit, so any of them may be abstracted; leaving them
  verbatim pinned the link to objects the replay does not build.

So derivability compares the two commands with their PATH operands removed —
the FLAGS are what decide it.
"""

from __future__ import annotations

from alcorpora.onboard.extract import _is_derivable_object, _norm_cmd


def _one(stem: str, cmd: str) -> dict[str, str]:
    return {stem: _norm_cmd(cmd)}


def test_an_operand_built_like_its_entry_is_derivable():
    entry = _one('src/os', 'c++ -I${CORPUS}/include -O2 -c ${CORPUS}/src/os.cc '
                           '-o CMakeFiles/fmt.dir/src/os.cc.o')
    obj = {'/b/CMakeFiles/fmt.dir/src/os.cc.o':
           _norm_cmd('c++ -I${CORPUS}/include -O2 -c ${CORPUS}/src/os.cc '
                     '-o CMakeFiles/fmt.dir/src/os.cc.o')}
    assert _is_derivable_object('/b/CMakeFiles/fmt.dir/src/os.cc.o',
                                'src/os', entry, obj) is True


def test_a_per_target_object_with_DIFFERENT_flags_is_not_derivable():
    """Same stem, a different translation unit (a flag differs)."""
    entry = _one('src/os', 'c++ -I${CORPUS}/include -c ${CORPUS}/src/os.cc '
                           '-o CMakeFiles/fmt.dir/src/os.cc.o')
    obj = {'/b/test/CMakeFiles/x.dir/__/src/os.cc.o':
           _norm_cmd('c++ -I${CORPUS}/include -DFMT_HEADER_ONLY '
                     '-c ${CORPUS}/src/os.cc '
                     '-o test/CMakeFiles/x.dir/__/src/os.cc.o')}
    assert _is_derivable_object('/b/test/CMakeFiles/x.dir/__/src/os.cc.o',
                                'src/os', entry, obj) is False, (
        'a per-target object built with different flags is a different '
        'translation unit; abstracting it would drop a symbol')


def test_a_per_target_object_with_SAME_flags_is_derivable():
    """Same stem, the SAME translation unit — only where the object is
    written, and the preprocessed intermediate it reads, differ.  LAPACK's
    per-driver copies are this case, and abstracting any of them is faithful.

    The paths are spelled the way the extractor's own transform leaves them
    (`${TREE}/...`), because that is what `_norm_cmd` is handed in the flow:
    a bare path operand is dropped, flag VALUES (`-J...`) are kept.
    """
    entry = _one('TESTING/EIG/alahdg',
                 'gfortran -I. -O2 -JTESTING/EIG -c '
                 '${TREE}/TESTING/EIG/CMakeFiles/xdmdeigtstc.dir/alahdg.f-pp.f '
                 '-o TESTING/EIG/CMakeFiles/xdmdeigtstc.dir/alahdg.f.o')
    obj = {'/b/TESTING/EIG/CMakeFiles/xdmdeigtstd.dir/alahdg.f.o':
           _norm_cmd('gfortran -I. -O2 -JTESTING/EIG -c '
                     '${TREE}/TESTING/EIG/CMakeFiles/xdmdeigtstd.dir/'
                     'alahdg.f-pp.f '
                     '-o TESTING/EIG/CMakeFiles/xdmdeigtstd.dir/alahdg.f.o')}
    assert _is_derivable_object(
        '/b/TESTING/EIG/CMakeFiles/xdmdeigtstd.dir/alahdg.f.o',
        'TESTING/EIG/alahdg', entry, obj) is True


def test_a_stem_with_no_entry_is_not_derivable():
    assert _is_derivable_object('/b/x.o', 'nope', {}, {}) is False


def test_an_operand_with_no_known_compile_is_not_derivable():
    """The stem has an entry, but this OBJECT was never itself compiled in
    the records — nothing to compare, so it is not assumed derivable."""
    entry = _one('src/os', 'c++ -c src/os.cc -o CMakeFiles/fmt.dir/src/os.cc.o')
    assert _is_derivable_object('/b/mystery.o', 'src/os', entry, {}) is False
