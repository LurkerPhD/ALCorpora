"""A corpus's own units exclude a vendored library's BUILD copy too.

`own_roots` says which units the corpus owns; everything else belongs to a
library it vendored.  The vendored set is read from `.gitmodules` (the
provenance authority) UNIONED with the build's cache.  The cache matters for
the half `.gitmodules` cannot state: a library built OUT of its source tree
has the sources it SHIPS under `<X>_SOURCE_DIR` and the sources it GENERATES
under `<X>_BINARY_DIR`, and only the cache names the latter.

Measured: MYSTRAN checks out LAPACK at `submodules/lapack` and builds it into
`Binaries/lapack`, which generates `Binaries/lapack/SRC/lapack_64_obj/*.f`.
Reading only `.gitmodules` left all 572 of those reading as MYSTRAN's own, so
the conversion produced C++ for them while the module they `USE`
(`la_xisnan`, vendored) was never converted — the link then failed on an
undeclared `__la_xisnan_MOD_disnan`.
"""

from __future__ import annotations

from pathlib import Path

from alcorpora.onboard.extract import subproject_roots


def _cache(tmp_path: Path, **entries: str) -> Path:
    build = tmp_path / 'proj'
    build.mkdir()
    lines = ['CMAKE_HOME_DIRECTORY:INTERNAL=' + str(build)]
    for k, v in entries.items():
        lines.append(f'{k}:STATIC={v}')
    (build / 'CMakeCache.txt').write_text('\n'.join(lines) + '\n')
    return build


def test_a_subprojects_build_dir_is_vendored_too(tmp_path: Path):
    """The library's `_BINARY_DIR` is as much its own as its `_SOURCE_DIR`."""
    build = _cache(
        tmp_path,
        LAPACK_SOURCE_DIR=str(tmp_path / 'proj' / 'submodules' / 'lapack'),
        LAPACK_BINARY_DIR=str(tmp_path / 'proj' / 'Binaries' / 'lapack'),
        Mystran_SOURCE_DIR=str(tmp_path / 'proj'),
        Mystran_BINARY_DIR=str(tmp_path / 'proj'),
    )
    roots = {Path(r).name for r in subproject_roots(build, build)}
    assert 'lapack' in roots
    # BOTH the checkout and the build output are named.
    got = {str(Path(r).relative_to(build)) for r in subproject_roots(build, build)}
    assert 'Binaries/lapack' in got, (
        f'the library build dir is not vendored; roots were {sorted(got)}')
    assert 'submodules/lapack' in got


def test_the_home_directory_is_not_a_subproject(tmp_path: Path):
    """The project's own source/binary dirs are not vendored."""
    build = _cache(tmp_path,
                   Proj_SOURCE_DIR=str(tmp_path / 'proj'),
                   Proj_BINARY_DIR=str(tmp_path / 'proj'))
    assert subproject_roots(build, build) == ()


def test_the_homes_OWN_out_of_source_build_dir_is_not_vendored(tmp_path: Path):
    """A corpus whose binary dir differs from its source dir still owns it.

    Reference-LAPACK is out-of-source: ``LAPACK_SOURCE_DIR`` is the checkout
    and ``LAPACK_BINARY_DIR`` is ``<checkout>/build``.  The binary dir is not
    equal to the home, but it is the SAME project's — LAPACK's own generated
    sources live there — so it must NOT be read as a vendored library.  The
    distinction is the project NAME, not the path.
    """
    proj = tmp_path / 'proj'
    build = _cache(tmp_path,
                   LAPACK_SOURCE_DIR=str(proj),
                   LAPACK_BINARY_DIR=str(proj / 'build'))
    assert subproject_roots(build, build) == ()

