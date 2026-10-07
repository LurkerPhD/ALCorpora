"""Prove a protocol by rebuilding from it.

A protocol that has not been rebuilt from is not a product.  `problems()`
being empty says the file is well FORMED; it says nothing about whether the
build it describes can actually be run, and the two are very different
things — a protocol can be perfectly well formed and name a source nothing
produces, a link member nobody compiles, or a flag list that reaches the
compiler as one argument.

So the extractor does not get to hand over a protocol.  It hands over a
protocol that has been replayed: the pure-Fortran build is generated from it
alone, compiled, and compared against the build the project's own toolchain
made.  Nothing else in this package has that authority, and nothing outside
it does either — the proof travels WITH the artifact, because proof done
elsewhere is not proof of what was handed over.

Pure Fortran, deliberately.  The protocol was captured from a build that
compiled these units in their Fortran form, so replaying that same form is
the comparison that has a right answer.  Converting units to C++ is a
different question, asked later by the flow, against a state table this has
no business knowing about.

What is compared, and why this much
-----------------------------------
**Products, by the symbols they define.**  An archive's or an executable's
set of defined symbols is what makes it the thing it is, and it is
independent of everything that would make a byte comparison meaningless here
— object order inside an archive, timestamps, and the source path each object
embeds.  Measured: a Fortran object embeds the source path AS SPELLED ON THE
COMMAND LINE, so two builds that spell it differently (make names it
relatively, CMake absolutely) cannot produce identical objects however
correct both are.  Symbols are the honest common denominator.

**A product that does not exist is reported, not skipped.**  A protocol that
names a product nothing builds is the failure this exists to catch, and a
comparison that quietly drops it would report success for a build that is
missing a piece.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import Protocol, expand_tree

__all__ = ['CheckReport', 'SelfCheckError', 'self_check']


class SelfCheckError(RuntimeError):
    """The protocol could not be put to the test at all."""


@dataclass
class CheckReport:
    """What the replay did, and what it found.

    ``ok`` is the only judgement; everything else is evidence for it.
    """

    ok: bool = False
    units: int = 0
    products: int = 0
    #: Products found in the replayed build and compared by symbols.
    compared: int = 0
    #: The names behind ``compared``, for a caller that needs to know WHICH
    #: products were checked rather than only how many.
    compared_names: list[str] = field(default_factory=list)
    #: Products the protocol names that the replay did not produce.
    missed: list[str] = field(default_factory=list)
    #: Products whose defined symbols differ from the project's own build.
    differing: list[str] = field(default_factory=list)
    #: Products with no counterpart in the project's own build, so nothing
    #: could be compared.  Not a failure of the protocol, but it must be
    #: visible: a check that compared nothing is not a passing check.
    uncompared: list[str] = field(default_factory=list)
    built: bool = False
    build_output: str = ''

    def summary(self) -> str:
        if not self.built:
            return (f'SELF-CHECK FAILED: the replayed build did not compile '
                    f'({self.units} units)\n{self.build_output[-4000:]}')
        lines = [
            f'self-check: {self.units} units replayed, {self.products} '
            f'products, {self.compared} compared by defined symbols',
        ]
        if self.missed:
            lines.append(f'  NOT BUILT  : {len(self.missed)} — '
                         f'{", ".join(sorted(self.missed)[:5])}')
        if self.differing:
            lines.append(f'  DIFFERING  : {len(self.differing)} — '
                         f'{", ".join(sorted(self.differing)[:5])}')
        if self.uncompared:
            lines.append(f'  UNCOMPARED : {len(self.uncompared)} — no '
                         f'counterpart in the project\'s own build')
        if self.ok:
            lines.append('  OK: the protocol rebuilt the project.')
        else:
            lines.append('  FAILED: the protocol does not rebuild the '
                         'project.')
        return '\n'.join(lines)


def _defined_symbols(artifact: Path) -> set[str]:
    """The symbols *artifact* DEFINES ITSELF.  ``nm`` is the authority.

    VERSIONED symbols are left out, and that is not tidiness.  They are the
    ones a link INHERITS rather than the ones the project defines —
    ``stdout@GLIBC_2.2.5`` is the example that was measured: whether an
    executable re-exports it depends on the linker and the C library, not on
    anything the protocol says, so keeping it makes the comparison a report
    on the linker.  Measured on MYSTRAN: 3564 common symbols and one
    difference, `stdout@GLIBC_2.2.5`; without versioned symbols, 3563 and
    none.
    """
    r = subprocess.run(['nm', '-g', '--defined-only', '--format=posix',
                        str(artifact)], capture_output=True, text=True)
    if r.returncode != 0:
        # A binary nm cannot read (stripped, or a foreign format) yields no
        # symbols rather than an exception; an EMPTY set is then reported as
        # a difference, which is the honest outcome.
        return set()
    out = set()
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0]
        # A MEMBER HEADER, not a symbol: `nm` on an archive prints one line
        # per member naming the archive and the member — `path/lib.a[x.o]:`.
        # Taken as a symbol it embeds the ARTIFACT'S PATH in the comparison,
        # so two archives holding the same symbols always "differ" whenever
        # they sit in different directories — which is every replay. Measured
        # on LAPACK: 334 phantom symbols on each side, all 65 products
        # reported DIFFERING while their real symbol sets were identical.
        if name.endswith(':') or '[' in name or name.endswith('.a'):
            continue
        if '@' in name:
            continue
        out.add(name)
    return out


def _has_cmake() -> bool:
    return bool(shutil.which('cmake') and shutil.which('ninja'))


def _binary_directory(protocol: Protocol, scratch: Path,
                      corpus: Path | str | None) -> Path:
    """Where a CMake replay of *protocol* should configure its build.

    The directory the protocol's OWN commands run in, when they name exactly
    one.  A build system keeps one binary directory, and every command it
    runs records it as ``directory`` — a CMake build puts its units and its
    registrations under that one place, and the verification plan resolves
    ``{target}`` from it.  Reproducing it is what makes the replay's registry
    findable.

    Falls back to the tree root when the units do NOT agree on one directory
    (a hand-written build with a directory per Makefile), or when the
    directory they name lies outside the replay's tree — a build that ran
    out of source would otherwise write its configure output into the capture
    tree, which the replay only READS.
    """
    named = {expand_tree(e.directory, scratch, corpus)
             for e in protocol.compilation if e.directory}
    if len(named) != 1:
        return scratch
    where = Path(named.pop()).resolve()
    try:
        where.relative_to(scratch)
    except ValueError:
        return scratch
    return where


def self_check(protocol: Protocol, *, tree: Path | str,
               reference_tree: Path | str, work_root: Path | str,
               corpus: Path | str | None = None,
               jobs: int = 8) -> CheckReport:
    """Rebuild *protocol* from scratch and compare it to the real build.

    *tree* is what the protocol was captured from — the tree ``${TREE}``
    denoted at capture time.  It is NOT where the replay builds: that tree is
    EMPTY, and it has to be, because that is the only tree whose shape a
    consumer has.  See the note below.

    *reference_tree* is where that build's own products are, which is usually
    the same place; they are separate parameters because a project may build
    out of source and keep its artifacts in the build tree.

    *work_root* is a scratch directory this owns and may delete.

    THE REPLAY'S TREE STARTS EMPTY
    ------------------------------
    ``${TREE}`` is the half of a protocol that says what the build PRODUCES;
    ``${CORPUS}`` is the half it READS.  A consumer gets a clean tree and the
    corpus checkout, and makes the produced half for itself, so the replay
    must be generated into exactly that: an empty directory plus the corpus.

    Mirroring the capture tree into the replay's tree — which is what this
    used to do — is not equivalent, and the difference is a whole class of
    protocol defect that the self-check then cannot see.  A mirror carries
    the capture's own build output (generated sources, ``.mod`` files, build
    trees) and the corpus's shipped files, so a protocol that anchors a READ
    as ``${TREE}``, or names a source nothing generates, still RESOLVES in
    the mirror — it compiles against a copy of the very tree it was captured
    from — and passes.  Measured: a protocol whose source spelled
    ``${TREE}/files/...`` replays green under the mirror and dies the moment
    the tree is clean, which is where every real consumer meets it.

    So the question this answers is the consumer's question — "can this
    protocol rebuild the project in a tree that holds nothing but what the
    protocol itself puts there" — and not the weaker one a mirror answers.
    """
    if not _has_cmake():
        raise SelfCheckError('cmake and ninja are both needed to replay')
    src_tree = Path(tree).resolve()
    ref_tree = Path(reference_tree).resolve()
    if not src_tree.is_dir():
        raise SelfCheckError(f'{src_tree} is not a directory')

    work = Path(work_root).resolve()
    scratch = work / 'tree'
    # EMPTY, and made empty rather than merely created: a `work_root` a
    # previous run left behind must not seed this one, or the check would be
    # answering about that run's leftovers.
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True)

    report = CheckReport(units=len(protocol.compilation),
                         products=len(protocol.products))
    # Everything the replay compiles or links it must make for itself, so
    # nothing has to be pre-deleted here: the tree holds only what this call
    # writes (the generated build, its response files, the support files),
    # and a generated source or a product left in it would be a file the
    # capture tree has and this one cannot.
    #
    # No extra declarations either: a pure replay of the protocol needs no
    # include directory and no extra link — the protocol records what the
    # build does.  Only the corpus is supplied, because a path under it is
    # read rather than remade.
    flat_cmake(protocol, tree=scratch, corpus=corpus)

    # The build system's BINARY directory, which is where its own bookkeeping
    # goes: the cache, and the CTest registry a verification plan finds by
    # looking under `${TREE}` at the directory the products were built into.
    # The replay must configure its build THERE, in the same `${TREE}`-relative
    # place the corpus's own build put it, or the plan resolves `{target}` to a
    # directory holding no registry.
    #
    # Not a cosmetic choice.  Measured on the minimal samples: with the mirror
    # this directory still held the CAPTURE's `CTestTestfile.cmake` (an
    # absolute path to the capture's own executable), so §B on the replay ran
    # the capture's binary and judged the capture against itself — a green
    # check that could not fail.  With a clean tree the registry has to be the
    # REPLAY's, which means the replay has to write it where the plan looks.
    build = _binary_directory(protocol, scratch, corpus)
    build.mkdir(parents=True, exist_ok=True)
    for argv in (
        ['cmake', '-S', str(scratch), '-B', str(build), '-G', 'Ninja'],
        ['cmake', '--build', str(build)],   # no -j: the generator
                                             # picks its own width
    ):
        r = subprocess.run(argv, capture_output=True, text=True)
        report.build_output = (report.build_output + '\n' +
                               f'$ {" ".join(argv)}\n' + r.stdout + r.stderr)
        if r.returncode != 0:
            return report
    report.built = True

    for product in protocol.products:
        name = Path(product.output).name
        mine = _find_artifact((build, scratch), name)
        theirs = _find_artifact((ref_tree,), name)
        if mine is None:
            report.missed.append(name)
            continue
        if theirs is None:
            report.uncompared.append(name)
            continue
        if _defined_symbols(mine) == _defined_symbols(theirs):
            report.compared += 1
            report.compared_names.append(name)
        else:
            report.differing.append(name)

    report.ok = (report.built and not report.missed
                 and not report.differing and report.compared > 0)
    return report


def _find_artifact(roots: Sequence[Path], name: str) -> Path | None:
    """The first file called *name*, searching each root in turn.

    By name rather than by the protocol's recorded path, because that path
    is the PROJECT's layout and the replay is under no obligation to
    reproduce it — the flat build decides where its own artifacts go.
    """
    for root in roots:
        for p in root.rglob(name):
            if p.is_file():
                return p
    return None
