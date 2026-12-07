"""Read a protocol out of a build the corpus already has.

Onboarding a new corpus must cost as little as possible: the skill runs
once, produces a protocol, and everything after that is the flow's.  So this
reads what the BUILD SYSTEM already knows, through the build system's own
sub-tools, and never parses a manifest itself:

* ``ninja -t targets all`` — enumerate targets, and name each edge's rule
* ``ninja -t query``       — a target's inputs
* ``ninja -t commands``    — the command an edge runs
* ``ninja -t compdb``      — the compile database, as the build system
                             itself cleans it

(The archive's ``ar t`` is deliberately NOT consulted.  ``-t query`` already
names an archive's members — they are its explicit inputs — and asking two
tools for one fact is how two answers that disagree come to exist.)

Using the sub-tools rather than reading ``build.ninja`` is not a stylistic
choice.  A manifest is a build system's internal format: its escapes, its
variable expansion and its ordering rules are its own, and a parser written
here would be a second, worse implementation of something that already
exists and that the build system will keep correct.

Three of the four things below are shaped by what a CMake Fortran build
actually emits, and each one fails silently if it is guessed at:

**A unit is not a compdb entry.**  CMake compiles a scanned Fortran source
in two edges — a ``PREPROCESS`` edge whose ``file`` is the real source and
whose ``output`` is a ``<src>-pp.<ext>`` intermediate, and a ``COMPILER``
edge that consumes that intermediate.  A file loop over the database
therefore sees twice as many "sources" as there are units, half of them
files that exist only in the build tree.  The two are joined on the
intermediate, the one path both edges agree on.

**The preprocess edge carries the DEFINES.**  CMake puts a target's
``DEFINES`` property on the preprocess edge only, so a corpus can have an
empty ``-D`` set on every compile edge while the preprocessor was handed
nine.  ``preprocess`` is recorded per unit for that reason; a consumer that
re-runs only ``command`` drops every conditional block.

**A link edge's inputs are not its members.**  ``-t query`` separates the
node's own objects from what sits behind ``|``: an executable's own units
are the former and its libraries the latter, while an archive's members are
its explicit inputs.

For the small-corpus question — *why not just read the directory?* — see the
test: a source no target references is in the tree and not in the build, and
the protocol must describe the build.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from alcorpora.output_layout import _owning_root
from alcorpora.private_protocol import (TREE, CORPUS, CompileEntry, Product,
                                  Protocol, canonical_stem, escape_roots,
                                  escape_tree, expand_tree, normalise_build)

if TYPE_CHECKING:  # pragma: no cover
    from .selfcheck import CheckReport

__all__ = ['ExtractionError', 'Toolchain', 'extract_protocol']

#: Extensions that are a translation unit's source, by language.  The split
#: decides a unit's recorded ``language``.
FORTRAN_EXTS = frozenset({
    '.f', '.f77', '.for', '.f90', '.f95', '.f03', '.f08',
    '.F', '.F77', '.FOR', '.F90', '.F95', '.F03', '.F08',
})
CPP_EXTS = frozenset({'.c', '.cc', '.cpp', '.cxx', '.C', '.CPP'})
SOURCE_EXTS = FORTRAN_EXTS | CPP_EXTS

#: CMake's preprocessing intermediate: ``<src>-pp.<ext>``.  The extension is
#: the SOURCE's, so ``.f``, ``.f90`` and ``.F90`` all occur.  It is an
#: artifact of the dependency scan, not a translation unit.
_PP_INTERMEDIATE = re.compile(r'-pp(\.[A-Za-z][A-Za-z0-9]*)?$')

#: The object a preprocess edge feeds, as CMake spells it.
_PP_OBJ_ARG = re.compile(r'--obj=(\S+)')

#: A library a link edge names, and the rules that link.
_LIB_EXT = ('.a', '.so', '.dylib', '.lib')
_LINK_EXE = ('EXECUTABLE_LINKER',)
_LINK_LIB = ('STATIC_LIBRARY_LINKER', 'SHARED_LIBRARY_LINKER',
             'MODULE_LIBRARY_LINKER')

#: The `-Wl,` elements whose VALUE is a directory path, spelled as the link
#: editor receives them (leading `-` included: the element is `-rpath`, not
#: `rpath` — the failure to notice that left every rpath unspelled).
#: Everything else in a link-editor argument list (`--as-needed`, `-z,relro`,
#: `--build-id=sha1`) is an option and is left byte-for-byte.  Kept as an
#: explicit set rather than a "contains a slash" test: an option's value can
#: contain one, and what makes these paths is the LINKER's contract, not the
#: character.
_WL_PATH_ELEMENTS = frozenset({'-rpath', '-rpath-link'})

_MODULE_PROVIDES = re.compile(
    r'^\s*module\s+(?!procedure\b)([A-Za-z_]\w*)', re.I | re.M)
_MODULE_USES = re.compile(
    r'^\s*use(?:\s+|\s*,\s*non_intrinsic\s*::\s*)([A-Za-z_]\w*)',
    re.I | re.M)
#: The ANCESTOR a submodule extends: the LAST name in `submodule (a[:b:c])`.
#: That name is what the unit needs before it can be compiled — the ancestor's
#: `.smod` — so it is a dependency of the same kind `use` states, told a
#: different way.  The last name, not the first: `submodule (a:b) c` extends
#: `b` (which itself extends `a`), and reading `a` would order against the
#: wrong unit.
_MODULE_EXTENDS = re.compile(
    r'^\s*submodule\s*\(\s*([A-Za-z_]\w*(?:\s*:\s*[A-Za-z_]\w*)*)\s*\)',
    re.I | re.M)


class ExtractionError(RuntimeError):
    """The corpus's build cannot be expressed as a protocol.

    Raised with the specific gap rather than returning a protocol that looks
    complete.  An onboarding that produces a plausible-but-wrong protocol
    fails much later, in a build whose error names nothing related to the
    cause — which is the failure this module exists to prevent.
    """


# ── the toolchain ─────────────────────────────────────────────

@dataclass
class Toolchain:
    """The build system of an already-built tree, as a queryable interface.

    *root* is what :data:`alcorpora.private_protocol.TREE` will DENOTE: the tree
    the protocol is meant to be replayed in.  Everything below it is
    re-spelled with the placeholder, and everything else keeps its absolute
    path — a path outside the tree names a file the replay READS rather than
    one it recreates, and rewriting it would point at nothing.
    """

    build: Path
    root: Path
    ninja: str = 'ninja'
    #: Every tree a unit's identity may be measured from.  :attr:`root` is
    #: the primary — the one the placeholder denotes — and this is the wider
    #: set when the build spans two trees (LAPACK compiles
    #: `benchmarks/lapack/**` into `build_lapack/`).  Empty means "just
    #: :attr:`root`".
    roots: tuple[Path, ...] = ()
    _targets: list[tuple[str, str]] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        # ABSOLUTE, or refused.  The speller decides a path's spelling with
        # `absolute.relative_to(root)`, which against a RELATIVE root raises
        # for every path — and the speller then takes its "outside the tree"
        # branch, so the whole protocol comes out absolute and looks
        # perfectly well-formed.  Measured: 3489 generated sources and 65
        # products, none of them replayable, no error anywhere.
        for name in ('build', 'root'):
            value = getattr(self, name)
            if not Path(value).is_absolute():
                raise ExtractionError(
                    f'{name}={value!r} is relative; the tree root decides how '
                    f'every path in the protocol is spelled, and a relative '
                    f'one silently spells them ALL as absolute (a protocol '
                    f'that cannot be replayed). Pass an absolute path.')

    # ── the subtools ──
    def run(self, *args: str) -> str:
        r = subprocess.run([self.ninja, *args], cwd=str(self.build),
                           capture_output=True, text=True)
        if r.returncode:
            raise ExtractionError(
                f'`{self.ninja} {" ".join(args)}` failed in {self.build}: '
                f'{r.stderr.strip()[:400]}')
        return r.stdout

    def targets(self) -> list[tuple[str, str]]:
        """``(output, rule)`` for every edge, cached.

        ``-t targets all`` is the one subtool that enumerates what a build
        produces AND names the rule governing each, which is how the link
        products and the generated sources are found without reading the
        manifest.
        """
        if self._targets is None:
            out: list[tuple[str, str]] = []
            for line in self.run('-t', 'targets', 'all').splitlines():
                path, sep, rule = line.rpartition(': ')
                if sep and path and rule:
                    out.append((path, rule))
            self._targets = out
        return self._targets

    def default_inputs(self) -> frozenset[str]:
        """Target names reachable from the default ``all`` target."""
        try:
            text = self.run('-t', 'inputs', 'all')
        except ExtractionError:
            return frozenset()
        return frozenset(line for line in text.splitlines() if line)

    def rules_with(self, needle: str) -> list[str]:
        """The distinct rule names containing *needle*, sorted."""
        return sorted({r for _, r in self.targets() if needle in r})

    def compdb(self, rules: list[str]) -> list[dict]:
        """The compile database for *rules*, as the build system cleans it."""
        if not rules:
            return []
        text = self.run('-t', 'compdb', *rules)
        return json.loads(text) if text.strip() else []

    def commands_for(self, targets: list[str]) -> list[str]:
        """The command that produces each of *targets*, in order.

        ONE ninja invocation per target, run in parallel.  Not a single
        batched ``-t commands T1 .. Tn``, because that cannot be paired
        positionally: ninja prints the request's shared transitive closure
        (every edge the targets touch, dependencies AND dependents, deduped)
        interleaved with each target's own edge — measured on a real corpus,
        3489 targets produced 12243 lines with the owned commands scattered
        through them, so ``len(got) == len(targets)`` never held and nothing
        about the order was recoverable.

        For a SINGLE target the rule is exact and simple: the closure first,
        the target's OWN edge LAST.  So each is asked alone and its last line
        taken.  The fork cost is why it is threaded: ~90ms per process, so a
        few thousand targets serialize to minutes but parallelize to seconds,
        and onboarding runs once.

        The last line is also the guard: it must be the command that produces
        the target it is paired with, or the pairing is wrong and this says
        so rather than handing back a command for the wrong file.
        """
        if not targets:
            return []
        out: list[str | None] = [None] * len(targets)

        def _one(item: tuple[int, str]) -> None:
            i, t = item
            lines = [c for c in self.run('-t', 'commands', t).splitlines()
                     if c.strip()]
            if not lines or Path(t).name not in lines[-1]:
                single = self.run('-t', 'commands', '-s', t).strip()
                if not single and self.to_abs(t).is_file():
                    out[i] = ''
                    return
                raise ExtractionError(
                    f'ninja did not report a command producing {t}; the last '
                    f'line of its output does not name it, so the command '
                    f'cannot be paired with its output')
            out[i] = lines[-1]

        with ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 4))) as ex:
            # list() forces the map to run and re-raises the first failure.
            list(ex.map(_one, enumerate(targets)))
        return [c for c in out if c is not None]

    def inputs_many(self, targets: list[str]) -> list[tuple[list, list]]:
        """``(explicit, implicit)`` inputs of each target, in ONE call.

        Blocks are split first — a target line is one at column zero — and
        parsed afterwards, so the same code serves one target or all of them
        and a ``break`` cannot escape past the block it belongs to.

        ``explicit`` are the node's own sources and objects; ``implicit`` is
        everything behind a ``|`` or ``||``, which for a link is the
        libraries.  Ninja distinguishes ``|`` (implicit, still ordered) from
        ``||`` (order-only, not a rebuild trigger), but for reading a LINK
        LINE they are one thing — and both keep the order the build gave
        them, because ``ld`` is order-sensitive.
        """
        if not targets:
            return []
        text = self.run('-t', 'query', *targets)
        blocks: list[list[str]] = []
        for line in text.splitlines():
            if line and not line[0].isspace():
                blocks.append([])          # a new target's block
                continue
            if blocks:
                blocks[-1].append(line)
        if len(blocks) != len(targets):
            raise ExtractionError(
                f'asked for the inputs of {len(targets)} targets and got '
                f'{len(blocks)} blocks; the output cannot be matched to the '
                f'targets positionally')

        out: list[tuple[list, list]] = []
        for block in blocks:
            explicit: list[str] = []
            order: list[str] = []
            bucket = explicit
            for line in block:
                token = line.strip()
                if not token or token.startswith('input:'):
                    continue
                if token.startswith('outputs:'):
                    # Everything from `outputs:` on is what this node
                    # PRODUCES and what consumes it — a compile's `-pp.f`
                    # and `.ddi`.  None of it may re-run the rule, and
                    # taking it would make every generated build wait on
                    # artifacts only the ORIGINAL build system makes.
                    break
                if token.startswith(('||', '|')):
                    bucket = order
                    token = token.lstrip('|').strip()
                    if not token:
                        continue
                bucket.append(token)
            out.append((explicit, order))
        return out

    # ── path handling ──
    def to_abs(self, path: str | Path) -> Path:
        p = Path(path)
        return (p if p.is_absolute() else self.build / p).resolve()

    #: Absolute paths the BUILD produces.  Filled before the units are read,
    #: because what a path MEANS decides how it is spelled (see below).
    produced: frozenset = frozenset()

    #: The corpus's own checkout, when the caller knows it.  Paths under it
    #: that the build only READS (a shipped source, a resource) travel with
    #: the corpus, so they are spelled ``${CORPUS}/<rel>`` rather than
    #: absolute -- which is what keeps a protocol from pinning itself to the
    #: machine that captured it.  An IN-SOURCE build has this equal to
    #: :attr:`root`, and that is fine: produced paths are answered ``${TREE}``
    #: first, so only the read half is re-rooted here.
    corpus_root: 'Path | None' = None

    # ── the ONE role rule ──
    def _beneath(self, a: Path, root: Path) -> str | None:
        """*a* relative to *root*, or ``None`` when it is not below it."""
        try:
            return Path(a).relative_to(Path(root)).as_posix()
        except ValueError:
            return None

    def _is_build_scratch(self, a: Path) -> bool:
        """Whether *a* is a file the BUILD WRITES although nothing declares it.

        The dependency file a compile's scan drops beside an object
        (``-MF``/``--dep=``) is one: the build system names it as a rule's
        ``depfile``, not as an output, so the edge list does not carry it and
        the compiler writes it all the same.  A per-file test cannot tell it
        from a file the corpus shipped, which is why the extractor puts it
        into :attr:`produced` and every spelling question asks this one.

        It exists as its own name because it is the COMPLEMENT of
        :meth:`_shipped_under_the_build`: together they split "a file under
        the build directory that no edge produces" into the build's own
        scratch and the corpus's shipped file, which are the two things it
        can be.
        """
        return str(a) in self.produced

    def _shipped_under_the_build(self, a: Path) -> bool:
        """Whether *a* is a FILE the build tree merely CONTAINS.

        The one exception to "under the build directory is the tree's".  A
        hand-written file that sits in a build tree — because the build
        system runs where the sources are — is READ, not remade, and spelling
        it ``${TREE}`` names a file no replay will ever have (measured: a
        replayed build died on exactly that).

        A FILE that exists, is not produced and is not build scratch is the
        decidable form of "shipped": a DIRECTORY, or a path that does not
        exist yet, is something the build runs in or makes, and the scratch
        set is what the last sentence of :meth:`_is_build_scratch` covers.
        Both halves matter — a build directory the build will use need not
        exist at capture time (a test registration's destination directory is
        made by the command that copies into it), and treating "does not
        exist" as shipped would answer ``${CORPUS}`` for it.
        """
        if self._is_build_scratch(a):
            return False
        try:
            return Path(a).is_file()
        except OSError:
            return False

    def anchor_spelling(self, path: str | Path) -> str | None:
        """*path* in the spelling its ROLE gives it, or ``None`` for absolute.

        ONE question, asked wherever a path is recorded — a unit's command, a
        product's command, a test registration, a support file.  It was asked
        in three places with three different answers, and each disagreement
        wrote a protocol that replays wrong:

        * a build directory reached through a ``cd`` inside a command was
          read as a corpus file, so the replay changed into the CAPTURE
          tree's build directory and wrote there;
        * a shipped file a test READS was re-rooted onto the tree (tree
          first and blind), so the replay looked for it in a build tree the
          corpus never put it in.

        The rule, in order — the order IS the rule, and each step is a fact
        about the path rather than about the record point it was seen at:

        1. **under the BUILD directory** → ``${TREE}``, unless the path is a
           FILE the build tree merely contains and nothing writes.  That
           directory is the build's own workspace: a replay must run its
           commands there (a ``cd`` target), compile against it (``-I``/
           ``-J``), write its scratch there (an object's dependency file) and
           write its outputs there, or its outputs land in the tree it is
           proving something about.  The exception is the read half of the
           produced/read split: a hand-written file that happens to sit in a
           build tree is READ, not remade (measured — a replayed build died
           on ``${TREE}/common_blocks.cpp``), so step 3 answers it.
        2. **something the build PRODUCES** → ``${TREE}``.  A replay makes
           it again (an object, a generated source, a product).
        3. **under the CORPUS checkout** → ``${CORPUS}``.  Nothing
           regenerates it; it travels with the corpus the protocol sits
           beside.
        4. otherwise → ``None``: absolute, because it names something on
           this machine that neither tree owns (a system library, a header
           from a third-party prefix).

        Step 1 is guarded by ``build != root``, so an IN-SOURCE build — where
        the corpus and the build tree are one directory and every shipped
        source is inside it — is answered by steps 2-4, unchanged.
        """
        a = Path(self.to_abs(path))
        if str(self.build) != str(self.root) \
                and self._beneath(a, self.build) is not None \
                and not self._shipped_under_the_build(a):
            rel = self._beneath(a, self.root)
            if rel is not None:
                return TREE if rel == '.' else f'{TREE}/{escape_tree(rel)}'
        if str(a) in self.produced:
            rel = self._beneath(a, self.root)
            if rel is not None:
                # Outside the tree it cannot be re-rooted onto it: it is
                # spelled absolute, as every non-produced path outside is.
                return TREE if rel == '.' else f'{TREE}/{escape_tree(rel)}'
        c = self.corpus_root
        if c is not None:
            rel = self._beneath(a, c)
            if rel is not None:
                return CORPUS if rel == '.' else f'{CORPUS}/{escape_tree(rel)}'
        return None

    def in_tree_space(self, path: str | Path) -> str:
        """*path* in the protocol's spelling — the one role rule, plus escape.

        The ROLE is :meth:`anchor_spelling`'s answer; this method adds only
        the fallback for a path no tree owns, which is the path ESCAPED (a
        literal ``$`` in it must not come back as a placeholder nobody
        wrote).  Everything that records a path uses that one rule, so a
        path's spelling cannot depend on which record point saw it first.

        The work this method used to do on its own — "produced, else
        under-the-corpus, else absolute" — answered the TREE case with the
        build's PRODUCED set alone, so a directory the build works in (a
        product command's ``cd`` target) had no tree answer at all and was
        filed as a corpus path.  See :meth:`anchor_spelling` for the rule and
        for what each of the two disagreements cost.
        """
        a = self.to_abs(path)
        spelled = self.anchor_spelling(a)
        return spelled if spelled is not None else escape_tree(str(a))

    def dir_spelling(self, path: str | Path) -> str:
        """A DIRECTORY a command RUNS in: under the tree it travels.

        A command's working directory follows the tree, which is one step
        :meth:`anchor_spelling` does not take: an IN-SOURCE build has the
        corpus and the build tree at the same path, so a directory under the
        root is under the corpus too, and the corpus step would send a replay
        to run its commands in the corpus checkout instead of its own tree.
        A directory under the root is therefore ``${TREE}`` whatever else
        contains it; above the root the one role rule answers (the corpus
        step, then absolute).
        """
        a = self.to_abs(path)
        rel = self._beneath(a, self.root)
        if rel is not None:
            # Escape the RELATIVE part only: `${TREE}` must stay a placeholder.
            return TREE if rel == '.' else f'{TREE}/{escape_tree(rel)}'
        spelled = self.anchor_spelling(a)
        return spelled if spelled is not None else escape_tree(str(a))

    def stem_of(self, source: Path) -> str:
        """*source*'s extension-independent identity below ITS OWN tree.

        Below the LONGEST root that contains it, not below one root: a build
        spans two trees whenever the corpus's sources live outside the build
        tree, and each file's identity must be measured from its own.  With a
        single root the out-of-tree files fall back to their basename, and a
        corpus whose testing directories share helper names (LAPACK's
        ``TESTING/EIG/alareq.f`` and ``TESTING/LIN/alareq.f``) collapses them
        into one unit — 23 stems, measured.
        """
        return _stem_of(source, self.stem_roots)

    @property
    def stem_roots(self) -> list[Path]:
        """Every tree a unit's identity may be measured from."""
        return list(self.roots) if self.roots else [self.root]

    def _spell_token(self, tok: str, directory: Path | None = None) -> str:
        """One command token, re-rooted when the build produces it.

        *directory* is where the command RUNS: a token spelled relative is
        relative to it, and this method cannot answer without knowing that.
        Leaving a relative token alone was a silent hole — the intermediate
        `CMakeFiles/t/made.f90-pp.f90` is relative in the build's own record,
        so it travelled as a relative path and the replay resolved it against
        whatever directory it happened to run in.
        """
        # Separate the flag from its operand so `-I/tree/x` keeps its `-I`.
        #
        # `@` is the same kind of case, and it cost a whole corpus: `ar qc
        # lib.a @CMakeFiles/lapack.rsp` names a RESPONSE FILE, and treating
        # `@CMakeFiles/lapack.rsp` as one path spelled it `<build>/@CMakeFiles/
        # lapack.rsp` — the prefix glued on — which does not exist anywhere.
        # The replay then archived against a file nothing had made.  The `@`
        # belongs to the program's argument syntax, not to the path, so it is
        # held back and the PATH is re-spelled on its own.
        # A RESPONSE FILE, `@<path>`, is BY DEFINITION this build's scratch:
        # every tool that has the syntax (ar, ld, the compilers) takes a file
        # the build generator wrote just before the edge ran and removed
        # after, and no build declares one as an output.  So it is re-rooted
        # by where it SITS rather than by the `produced` set, which cannot see
        # it.
        #
        # Measured on a corpus whose archive edge alone used one: the path was
        # classified as "shipped under the build tree", spelled ABSOLUTE, and
        # pointed the replay at a file that existed in neither tree.  6,794
        # units compiled and the one library failed to archive.
        if tok.startswith('@') and len(tok) > 1:
            inner = tok[1:]
            if inner.startswith('${'):
                return tok
            resolved = Path(inner)
            if not resolved.is_absolute():
                resolved = (Path(directory) / inner) if directory \
                    else Path(inner)
            resolved = resolved.resolve()
            rel = None
            try:
                rel = resolved.relative_to(Path(self.root).resolve())
            except ValueError:
                return '@' + str(resolved)          # outside: not ours
            text = rel.as_posix()
            return '@' + (TREE if text == '.' else f'{TREE}/{text}')

        for prefix in ('-I', '-isystem', '-J', '-fmoddir', '-module'):
            if tok.startswith(prefix) and len(tok) > len(prefix):
                return prefix + self._spell_token(tok[len(prefix):], directory)
        # `-Wl,` carries the LINK EDITOR's own argument list, comma-joined, and
        # some elements of it are PATHS: `-Wl,-rpath,<dir>` and
        # `-Wl,-rpath-link,<dir>` name a directory the product loads from at
        # run time.  The flag is the linker's argument syntax, not part of the
        # path, so it is held back and the path is spelled on its own — the
        # same rule the `-I<dir>` prefixes above follow.  An element that is
        # NOT a path (`--as-needed`, `-z,relro`) is left byte-for-byte, which
        # is why this cannot simply spell every comma element.
        #
        # Measured: a CMake link edge spelled its `-o` and its library against
        # the placeholders on the SAME line while the rpath beside them kept
        # the corpus's absolute path (`-Wl,-rpath,/home/.../build/lib`), so a
        # corpus copied elsewhere would have loaded its shared library from a
        # directory it does not have.  016 kept 53 such paths, 018 kept 10,
        # 015 kept 4 — every corpus whose build writes an absolute rpath.
        if tok.startswith('-Wl,'):
            parts = tok[len('-Wl,'):].split(',')
            out = [parts[0]]
            for prev, part in zip(parts, parts[1:]):
                out.append(self._spell_token(part, directory)
                           if prev in _WL_PATH_ELEMENTS else part)
            return '-Wl,' + ','.join(out)
        # AN OPTION IS NOT A PATH, whatever it contains.  `--tdi=CMakeFiles/
        # x.json` has a slash in its VALUE, and the relative-path branch below
        # prefixed the WHOLE token with the build directory (`<build>/--tdi=…`),
        # turning a flag into a path that does not exist — the command then
        # neither ran nor compiled, and the replay died on the unit it was
        # for.  A `-D`/`-U` operand is the same case: MYSTRAN's generators are
        # driven by `-DOUTPUT_FILE=<generated>`, so its VALUE is re-rooted when
        # it names a produced path.
        #
        # Only an ABSOLUTE produced value is re-rooted; a relative one stays
        # relative, because the command runs in the same working directory in
        # the replay as it did in the capture.
        if tok.startswith('-'):
            if '=' in tok:
                flag, _, value = tok.partition('=')
                if value.startswith('/'):
                    try:
                        resolved = Path(value).resolve()
                    except OSError:
                        return tok
                    # A value is a PATH spelled by its role like any other:
                    # `--workdir=<build>/...` names the build's own scratch,
                    # while `--src-orig=<corpus>/.../dasum.f` is CMake's own
                    # record of where a shipped source came from.  Filing
                    # both as "read" wrote a machine path into the file for
                    # one and aimed the other at the corpus.
                    spelled = self.anchor_spelling(resolved)
                    if spelled is not None:
                        return f'{flag}={spelled}'
            return tok
        # A SHELL FRAGMENT — the inner script of a nested `sh -c "..."` — is
        # not a path, so it must never be resolved or prefixed as one.  It is
        # spelled token by token instead, so the paths INSIDE it are re-rooted
        # like any other.  Measured on a real corpus: treating the fragment as
        # a relative path prefixed the whole thing with the build directory
        # (`<build>/cd <tree>/build && cmake ...`), so `cd` executed a file
        # that does not exist, the nested generator wrote nothing, and the
        # replay died on a source nobody had made.
        if any(c.isspace() for c in tok):
            try:
                sub = shlex.split(tok)
            except ValueError:
                return tok
            if len(sub) > 1:
                return _join_command([self._spell_token(s, directory)
                                      for s in sub])
            return tok
        if '/' not in tok:
            return tok
        if not tok.startswith('/') and directory is not None:
            tok = str(Path(directory) / tok)
        # A PREPROCESSED INTERMEDIATE is not in `produced` — the build writes
        # `<src>-pp.f90` as a step of its own scan, and nothing records it as
        # an output.  It is always the replay's own: a `-pp` file is the
        # build system's scratch copy of a source, no corpus SHIPS one, and
        # the two need not share a directory (CMake puts the intermediate
        # under the target's `CMakeFiles/`).  A resource is never spelled
        # this way, so the answer needs no other evidence.
        if _PP_INTERMEDIATE.search(Path(tok).name):
            a = Path(tok).resolve()
            try:
                rel = a.relative_to(Path(self.root).resolve())
            except ValueError:
                return str(a)            # outside the tree: not ours to make
            text = rel.as_posix()
            return TREE if text == '.' else f'{TREE}/{text}'
        cand = Path(tok)
        try:
            resolved = cand.resolve()
        except OSError:
            return escape_tree(tok, self.root)
        if str(resolved) in self.produced:
            return self.in_tree_space(resolved)
        # Not produced: it is READ, so it travels with the corpus checkout
        # when one is known (``${CORPUS}/<rel>``) and otherwise keeps naming
        # the capture tree absolutely.
        spelled = self.anchor_spelling(resolved)
        return spelled if spelled is not None else str(resolved)

    def _spell_test_arg(self, tok: str, directory: Path | None = None) -> str:
        """One element of a recorded ARGV — a test registration's command.

        A test registration is an argument VECTOR, not a shell line, so an
        element is never re-joined from pieces: an element that carries a
        space is one argument (`sh -c "cd X && Y"` is the shape a build
        system registers), and re-quoting it here would hand the runner a
        different argument than the project registered.

        A ``${TREE}``/``${CORPUS}`` already in the text is left alone: the
        vector is spelled once, and spelling a spelled path again would
        re-anchor whatever the first pass decided.
        """
        if TREE in tok or CORPUS in tok:
            return tok
        root, c = str(self.root), self.corpus_root
        touched = root in tok or (c is not None and str(c) in tok)
        if not touched:
            return tok
        if any(ch.isspace() for ch in tok):
            try:
                sub = shlex.split(tok)
            except ValueError:
                return self._re_root_embedded(tok)
            if len(sub) > 1:
                return self._re_root_embedded(
                    ' '.join(self._spell_token(s, directory) for s in sub))
            return self._re_root_embedded(tok)
        return self._re_root_embedded(self._spell_token(tok, directory))

    def _re_root_embedded(self, text: str) -> str:
        """Re-root a capture path that is GLUED to something that is not a path.

        The whole-token rule answers a token that IS a path, and a capture
        path can also sit INSIDE one: a flag and its operand are written
        without a separator (`-B<dir>`, `-S<dir>`, `-DNAME=<dir>`,
        `LD_LIBRARY_PATH=<dir>`), and no list of which flags take an operand
        can be complete — it would be one toolchain's vocabulary.

        So a path that SURVIVED the whole-token spelling is re-rooted where
        it sits: the surviving root substring is the one embedded in
        something else, and replacing it cannot touch a path the whole-token
        rule already answered (those came back as placeholders).

        Measured: a corpus whose registrations drive nested builds spelled
        `-B<capture>/build/test/x -S<capture>/build/test/y` — a replay then
        configured and built the CAPTURE's tree, and its verdict was about a
        project it never built.  Nothing said so while the replay ran in a
        mirror of that tree, where the paths resolved.
        """
        root, c = str(self.root), self.corpus_root
        roots = [(root, TREE)]
        if c is not None:
            roots.append((str(c), CORPUS))
        if not any(r in text for r, _ph in roots):
            # Nothing survived: the whole token was a path and came back a
            # placeholder.  `escape_roots` would ESCAPE that placeholder's
            # own `$`, turning `${TREE}` into a literal `$${TREE}` — a path
            # nobody wrote.
            return text
        # The TREE root FIRST and only when it really matches: an
        # out-of-source corpus's build tree can sit INSIDE the checkout, and
        # `escape_roots` takes the pairs in order, so the more specific
        # anchor has to be the one that wins.
        return escape_roots(text, roots)

    def _spell_test_var(self, item: str, directory: Path | None = None) -> str:
        """One ``NAME=VALUE`` element of an environment property.

        An environment property carries its values as ``NAME=VALUE``, and the
        VALUE may itself be a path (``LD_LIBRARY_PATH=<build>``) or a
        path-list OPERATION on one (``PYTHONPATH=path_list_prepend:<dir>``).
        The name and the operation are the runner's syntax; the path is the
        only part that is this tool's to re-spell, and spelling the whole
        element as one path would resolve ``NAME=op:`` as a directory and
        send the replay looking for it.

        Which part is a path is answered by SHAPE (a ``/`` in it) rather than
        by a table of the runner's operations: a table would be one build
        system's vocabulary in a tool that must not know it, and an
        operation this list did not carry would silently keep a capture-tree
        path.
        """
        name, sep, rest = item.partition('=')
        if not sep:
            # Not an assignment: a scalar property, and the ones a corpus
            # spells as a path (a requirements list, a resource name) are
            # spelled by the ordinary rule.
            return self._spell_test_arg(item, directory)
        op, colon, value = rest.partition(':')
        if colon and '/' in value:
            return f'{name}={op}:{self._spell_test_arg(value, directory)}'
        if '/' in rest:
            return f'{name}={self._spell_test_arg(rest, directory)}'
        return item

    def in_tree_space_cmd(self, command: str,
                          directory: 'Path | None' = None) -> str:
        """*command* with the paths this build PRODUCES re-rooted.

        *directory* is where the command RUNS, and a token spelled relative is
        relative to it.  Omitted, it is the build directory — right for a
        build system that runs every command there.  A make build does not:
        each of its directories runs its own commands, so ``../mis/libmis.a``
        inside ``mds/`` names ``mds/../mis``, and resolving it against the
        build root instead left the archive spelled ABSOLUTE — the link then
        read the capture tree and a replay failed on a file it could not
        create (measured).

        TOKEN BY TOKEN, and only the produced ones.  Replacing the root as a
        substring rewrites every path that mentions it, which conflates two
        kinds of path a command carries:

        * what the build WRITES — a generated source, an object, a product.
          Those travel with the placeholder: a replay makes them again.
        * what it only READS — a header in a directory the build generates at
          CONFIGURE time, a third-party library, a resource.  Those stay
          ABSOLUTE, because they name the tree the protocol was captured from
          and that tree is the authority for everything that is not a stem.

        Rewriting the second kind is silent and expensive: MYSTRAN's
        `-I${TREE}/src_overlay/Binaries/METIS/include` sent the replay looking
        for a directory nothing recreates, and the build died on a missing
        `metis.h` — a header the capture tree had all along.

        A token the root appears inside of but that is not a whole path (a
        `-I` operand spelled relative, a shell fragment) still goes through
        the substring rewrite, because the two cases cannot be told apart
        without resolving it, and resolving loses the operands that are not
        whole paths.
        """
        try:
            argv = shlex.split(command)
        except ValueError:
            return escape_roots(command, [(self.root, TREE),
                                          (self.corpus_root, CORPUS)])
        out: list[str] = []
        where = Path(directory) if directory is not None else self.build
        for tok in argv:
            out.append(self._spell_token(tok, where))
        # Re-joined WITHOUT quoting the shell's own operators.  `shlex.join`
        # quotes every token it does not consider safe, and `&&` is one of
        # them — so a two-command line came back as
        #
        #     cd /tree '&&' cmake -E copy ...
        #
        # which the shell hands to `cd` as ARGUMENTS.  The command then never
        # runs, produces nothing, and the failure surfaces much later as a
        # missing file that has nothing to do with this line.  Every shipped
        # generator command is a shell line of this shape.
        return _join_command(out)


_SHELL_OPERATORS = frozenset({'&&', '||', ';', '|', '&', '>', '>>', '<',
                              '2>', '2>>', '<<'})


def _join_command(argv: list[str]) -> str:
    """*argv* as one shell line, leaving the shell's own operators alone."""
    return ' '.join(tok if tok in _SHELL_OPERATORS else shlex.quote(tok)
                    for tok in argv)


# ── the compile half ──────────────────────────────────────────

def _raw_entries(tc: Toolchain) -> list[dict]:
    """The build's own compile records, both edges of a scanned compile.

    The PREPROCESS edges are asked for whenever the build has that rule
    family, whether or not a compile database exists, and asked of the BUILD
    rather than of the database: the standard ``compile_commands.json``
    records the compile edge only, so reading defines off the database alone
    drops them.  Doing this only on the fallback path would make the
    protocol depend on whether a corpus happened to keep a database, which
    is a difference that has nothing to do with the build.
    """
    own = tc.build / 'compile_commands.json'
    rules = tc.rules_with('_COMPILER__')
    if rules:
        entries = tc.compdb(rules)
    elif own.is_file():
        entries = json.loads(own.read_text(encoding='utf-8'))
    else:
        raise ExtractionError(
            'the build has no compile rules: neither a '
            'compile_commands.json nor any `*_COMPILER__*` rule was found, '
            'so nothing here describes a translation unit')
    # A rule with no command is a phony edge that happens to share the rule
    # family (`cmake_object_order_depends_target_*` shows up this way); it
    # describes no compile and would become a unit with an empty command.
    entries = [e for e in entries if (e.get('command') or '').strip()]
    scans = tc.rules_with('PREPROCESS')
    if scans:
        entries += [e for e in tc.compdb(scans)
                    if (e.get('command') or '').strip()]
    return entries


@dataclass
class _Edges:
    """What the raw records say about one compiled object.

    Kept as one structure because the facts arrive on different edges and
    are useless apart: the object is what a link line names, the real source
    is what the unit IS, and only the preprocess edge knows the defines.
    """

    obj: Path
    real: Path | None = None
    command: str = ''
    preprocess: str = ''
    directory: str = ''


def _edges(tc: Toolchain, raw: list[dict]) -> dict[str, _Edges]:
    """``object -> its edges``, joining the compile and preprocess records.

    Joined on the INTERMEDIATE, which is the one path both edges agree on:
    the compile edge names it as ``file`` and the preprocess edge as
    ``output``.  Pairing them any other way — by stem, by basename — reads
    correctly on the simple case and mispairs the moment a corpus builds one
    source into several products, which is the common case.
    """
    out: dict[str, _Edges] = {}

    def slot(obj: str) -> _Edges | None:
        if not obj.endswith('.o'):
            return None
        key = str(tc.to_abs(obj))
        if key not in out:
            out[key] = _Edges(obj=tc.to_abs(obj))
        return out[key]

    for e in raw:
        command = (e.get('command') or '').strip()
        if not command:
            continue
        if ' -E ' in command:                      # a preprocess edge
            m = _PP_OBJ_ARG.search(command)
            got = slot(m.group(1) if m else (e.get('output') or ''))
            if got is None:
                continue
            got.preprocess = command
            # The preprocess edge's `file` IS the corpus's own source: this
            # is the edge that reads it.  (Its `output` is the intermediate.)
            src = tc.to_abs(e['file'])
            if not _PP_INTERMEDIATE.search(src.name):
                got.real = src
            continue
        got = slot(e.get('output') or '')
        if got is None:
            continue
        got.command = command
        got.directory = e.get('directory') or str(tc.build)
        src = tc.to_abs(e['file'])
        # The compile edge of a scanned source consumes the INTERMEDIATE.
        # Recording that as the unit's source would name a file no build
        # outside this build tree can compile, so it is only kept when the
        # preprocess edge never turned up to supply the real one.
        if not _PP_INTERMEDIATE.search(src.name):
            got.real = src
    return out


def _stem_roots(tc: Toolchain) -> tuple[Path, ...]:
    """Every tree this build's units belong to.

    The build tree first, then the common parent of the sources it compiles
    from OUTSIDE that tree — which is the corpus's own root.  Derived from
    the build's edge list rather than declared, for the same reason
    :func:`infer_tree_root` is: a declaration can drift from the build, and
    this one drifts silently into basename identities.

    A build whose sources are all inside it (an in-source build) gets one
    root, which is correct for it.
    """
    inside, outside = [], []
    for _, e in _edges(tc, _raw_entries(tc)).items():
        src = e.real
        if src is None:
            continue
        try:
            src.resolve().relative_to(tc.root)
        except ValueError:
            outside.append(src.resolve().parent)
        else:
            inside.append(src.resolve().parent)
    if not outside:
        return (tc.root,)
    common = os.path.commonpath([str(d) for d in outside])
    corpus = Path(common)
    return (tc.root,) if corpus == tc.root else (tc.root, corpus)


def _stem_collisions(tc: Toolchain) -> dict[str, list[str]]:
    """``{stem: [sources]}`` for every stem more than one source claims.

    A stem is a source's path BELOW the tree root, and it is what a product's
    member list and a state table's keys are written in.  Two sources that
    share one stem therefore collapse into one entry: one of them is built
    and the other is silently absent from the protocol, so a replay is
    missing a translation unit and dies at link time on a symbol nothing
    defines.

    The usual cause is a tree root one level too LOW — the sources then lie
    outside it, `stem_of` falls back to the basename, and the corpora's
    submodules collide on names as ordinary as `memory.c`, `mmd.c`, `util.c`
    (measured: MYSTRAN's metis / GKlib / superlu, 10 collisions, root set to
    the build directory instead of the tree above it).

    Reported rather than repaired: which source a stem SHOULD mean is a fact
    about the corpus, and a reader that invents an answer here produces a
    protocol that validates and cannot link.
    """
    by_stem: dict[str, list[str]] = {}
    for _, e in sorted(_edges(tc, _raw_entries(tc)).items()):
        src = e.real
        if src is None or src.suffix not in SOURCE_EXTS:
            continue
        by_stem.setdefault(tc.stem_of(src), []).append(str(src))
    # A collision is two sources of ONE LANGUAGE claiming a stem.  Two
    # LANGUAGES sharing a stem is LEGAL and occurs: a Fortran module and the C
    # function it binds (`stdlib_system.F90` + `stdlib_system.c`), linked by
    # `bind(c)`.  They are distinct translation units whose objects CMake
    # names after their sources (`.f90.o` vs `.c.o`), so they neither collide
    # nor overwrite each other.
    out: dict[str, list[str]] = {}
    for stem, sources in by_stem.items():
        by_lang: dict[str, list[str]] = {}
        for s in sorted(set(sources)):
            lang = 'fortran' if Path(s).suffix in FORTRAN_EXTS else 'cpp'
            by_lang.setdefault(lang, []).append(s)
        if any(len(v) > 1 for v in by_lang.values()):
            out[stem] = sorted(set(sources))
    return out


def _units(tc: Toolchain) -> tuple[list[CompileEntry], dict[str, str],
                                   dict[str, str]]:
    """``(entries, object -> stem, object -> the entry that owns it)``.

    Three things are returned because they answer different questions and
    must not be conflated.  The ENTRIES are the protocol's view: one per
    DISTINCT translation unit, because a unit is what a stem names and what
    a link member resolves to.  The FIRST MAP is the build's view: one entry
    per compiled OBJECT, because a source built into several products
    produces several objects and a link edge names whichever one it wants.
    The SECOND MAP says which entry an object belongs to, which is how a
    product records the object it links rather than just the stem it shares.

    Deriving the first map from the deduped entries loses all but one of
    those — which is a protocol that validates and then cannot link.

    WHAT FOLDS INTO ONE UNIT, and what does not: two objects of one source
    are ONE translation unit when their commands differ only in the paths
    the invocation writes, and TWO when a flag differs.  The build's own
    first shape of the second case is PIC/non-PIC — one source compiled for
    a static library and again with ``-fPIC`` for a shared one.  Both are
    kept, because the objects are not interchangeable (linking the plain one
    into a shared library is ``relocation R_X86_64_PC32 ... can not be used
    when making a shared object``), and dropping one leaves the shared
    product naming an object nothing makes.
    """
    collisions = _stem_collisions(tc)
    if collisions:
        worst = sorted(collisions.items())[:3]
        raise ExtractionError(
            f'{len(collisions)} stem(s) are claimed by more than one source, '
            f'so a unit would be silently dropped:\n'
            + '\n'.join(f'  {k}: {", ".join(v)}' for k, v in worst)
            + f'\nThis usually means the tree root is one level too LOW — '
              f'the sources lie outside {tc.root}, so their identity falls '
              f'back to the basename. Pass the tree above it.')
    out: list[CompileEntry] = []
    by_object: dict[str, str] = {}
    obj_norm: dict[str, str] = {}
    obj_entry: dict[str, str] = {}
    #: The units made so far, by (stem, language), each by the identity of
    #: the object its own command writes — the candidate an object folds
    #: into when it is the same translation unit (`_is_derivable_object`).
    made: dict[tuple[str, str], list[str]] = {}
    entry_norm: dict[str, str] = {}
    for key, e in sorted(_edges(tc, _raw_entries(tc)).items()):
        src = e.real
        if src is None or src.suffix not in SOURCE_EXTS:
            continue                # an intermediate with no recoverable source
        stem = tc.stem_of(src)
        language = 'fortran' if src.suffix in FORTRAN_EXTS else 'cpp'
        by_object[key] = stem
        # Every object's OWN compile flags, kept before the fold below: a
        # source built once per product has several objects that differ only
        # in their output path, and this is what tells that case from the
        # same source built with DIFFERENT flags (the fold's judgement, and
        # what a product's recorded object identity later resolves to).
        # Re-rooted exactly as the entry's own command is, so the two are
        # comparable (the entries carry `${TREE}`/`${CORPUS}`, the raw edges
        # absolute capture paths).  Empty for an edge with no recorded
        # command, so that two such objects still compare EQUAL and fold.
        obj_norm[key] = (_norm_cmd(tc.in_tree_space_cmd(
            _absolutise_paths(e.command, e.directory, src)))
            if e.command else '')
        owner = next((prev for prev in made.get((stem, language), ())
                      if _is_derivable_object(key, prev, entry_norm,
                                              obj_norm)), None)
        if owner is not None:
            # The same (stem, language) compiled the same way again is ONE
            # translation unit built into several products: LAPACK builds 72
            # of TESTING's helpers into up to eight executables each.  One
            # entry describes it, and the products that link the copies all
            # resolve to it.
            obj_entry[key] = owner
            continue
        ident = tc.in_tree_space(e.obj)
        made.setdefault((stem, language), []).append(ident)
        entry_norm[ident] = obj_norm[key]
        obj_entry[key] = ident
        provides, uses = _module_edges(src)
        # Paths first, then the tree placeholder: absolutising uses the
        # capture directory, which the placeholder would have erased.
        cmd = _absolutise_paths(e.command, e.directory, src)
        pp = (_absolutise_paths(e.preprocess, e.directory, src)
              if e.preprocess else '')
        out.append(CompileEntry(
            directory=tc.dir_spelling(e.directory),
            command=tc.in_tree_space_cmd(cmd),
            file=tc.in_tree_space(src),
            output=_rel(e.obj, tc.build),
            stem=stem,
            provides=provides,
            uses=uses,
            language=language,
            preprocess=(tc.in_tree_space_cmd(pp)
                        if language == 'fortran' else ''),
        ))
    if not out:
        raise ExtractionError(
            'no translation units were found in the compile database')
    return out, by_object, obj_entry


def _stem_of(src: Path, roots: 'Path | list[Path]') -> str:
    """The unit's identity below the tree it lives in.

    Relative to that tree, not to the build directory: the same source can be
    referenced from several places and its identity must not depend on which
    one asked.  The extension comes off because ``isamax.f`` and
    ``isamax.cpp`` are one unit and one link member.

    *roots* may be several, and the LONGEST one containing *src* wins.  That
    is not tidiness: a build spans two trees whenever the corpus's sources
    sit outside the build tree, and measuring them from the build tree makes
    every one of them fall back to its basename — LAPACK then collides on 23
    names it shares between ``TESTING/EIG`` and ``TESTING/LIN``, and 23 units
    are silently dropped.
    """
    candidates = [roots] if isinstance(roots, Path) else list(roots)
    src = Path(src).resolve()
    owning = _owning_root(src, [Path(r) for r in candidates])
    if owning is not None:
        rel = src.relative_to(owning)
    else:
        rel = Path(src.name)
    return canonical_stem(rel.as_posix())


def _rel(path: Path, base: Path) -> str:
    """*path* relative to *base* where it can be, else absolute.

    Objects are spelled relative to the build directory the way the build
    system itself spells them, so the pair ``(directory, output)`` resolves
    exactly as it did in the original build.
    """
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return str(path)


#: Path-taking flags whose operand may be spelled RELATIVE to the directory
#: the build ran in.  The compiler resolves such an operand against its own
#: CWD, which is that directory — a fact the recorded command does not carry
#: and a replay does not share.
_RELATIVE_PATH_FLAGS = ('-J', '-I', '-module', '-isystem')


def _absolutise_paths(command: str, directory: str,
                      source: 'Path | None' = None) -> str:
    """Re-spell a command's relative path operands, against *directory*.

    A recorded command is only meaningful in the directory it was recorded
    in: ``-JSRC`` names ``<capture>/SRC``, and a build generated elsewhere
    resolves it against a directory that has nothing to do with the project.
    The failure is a missing ``.mod`` — a module file written to one place
    and looked for in another — which names neither the flag nor the
    directory that is actually wrong.

    Left as a relative path it is not merely incorrect, it is incorrect in
    a way that LOOKS self-consistent: every unit in the replay shares one
    working directory, so they all agree with each other and disagree only
    with the project.

    *source* is the unit's OWN source, already resolved.  It is re-spelled to
    the same absolute path, because a bare source operand is relative to
    *directory* like any other and a replay that runs elsewhere must still
    read the source the entry names:

        gfortran -c -o bldpk.o bldpk.f      (a make build, cwd source/mds)

    The entry's ``file`` already says where that source IS; leaving the
    operand relative made the command depend on the source being staged into
    the replay tree, which is staging nobody declared (measured: NASTRAN-95,
    1831 units, every source operand relative).
    """
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if len(argv) < 2:
        return command
    base = Path(directory)
    out = [argv[0]]
    i = 1
    while i < len(argv):
        tok = argv[i]
        for flag in _RELATIVE_PATH_FLAGS:
            if tok == flag and i + 1 < len(argv):
                operand = argv[i + 1]
                if not operand.startswith(('${', '/')):
                    operand = str((base / operand).resolve())
                out += [tok, operand]
                i += 2
                break
            if (len(tok) > len(flag) and tok.startswith(flag)
                    and not tok[len(flag):].startswith(('${', '/'))):
                out.append(flag + str((base / tok[len(flag):]).resolve()))
                i += 1
                break
        else:
            # A BARE operand that IS this unit's source: re-spelled to the
            # resolved source, so the unit is compiled from the file its own
            # ``file`` field names.  Only when it resolves to the source —
            # another bare token (a flag value, a name) is left alone.
            if (source is not None and not tok.startswith(('-', '${'))
                    and Path(tok).name == source.name):
                out.append(str(source))
            else:
                out.append(tok)
            i += 1
    return shlex.join(out)


def _module_edges(src: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The modules *src* defines and needs, AS THE SOURCE SPELLS THEM.

    Case is KEPT: how a module name is spelled is the language profile's
    business, not this tool's — lowercasing here would be this repo knowing a
    Fortran rule.  Matching two spellings is a separate question, done
    case-insensitively where the graph is built (see flat_cmake), because a
    language that is case-insensitive to its compiler must not have a graph
    that misses on case.

    Read from the source text, because the build system does not record the
    module graph and a build system needs it to order a compile.

    A source needs a module TWO ways, and both are edges of the same graph:
    by ``use``, and — for a submodule — by being an EXTENSION of it.  The
    second was missing, and the omission is not cosmetic: measured on a
    corpus that decomposes its modules into submodules, the replayed build
    died with

        Fatal Error: Module file 'x.smod' has not been generated

    because the unit that extends ``x`` had no edge to the unit that defines
    it, so the build was free to compile them in the wrong order (and did,
    once the replay stopped being a copy of a tree that already held the
    ``.smod``).  This graph is the only thing that orders a flat build: the
    compiler's own scan finds ``use`` edges and nothing about submodules.
    """
    try:
        text = src.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return (), ()
    provides = tuple(dict.fromkeys(m.group(1)
                                   for m in _MODULE_PROVIDES.finditer(text)))
    names = [m.group(1) for m in _MODULE_USES.finditer(text)]
    names += [m.group(1).split(':')[-1].strip()
              for m in _MODULE_EXTENDS.finditer(text)]
    return provides, tuple(dict.fromkeys(names))


# ── the link half ─────────────────────────────────────────────

def _link_targets(tc: Toolchain) -> list[tuple[str, str, bool]]:
    """``(target, kind, shared)`` for every link edge, deterministically ordered.

    The KIND and the SHAREDNESS come from the rule, not from inspecting the
    command: a build system already knows whether it is making an executable,
    a static library or a shared one, and a command sniffing for ``ar`` in
    ``argv[0]`` reads that off a convention rather than off the declaration.
    Sharedness matters because it changes what a CONSUMER defines — see
    :attr:`private_protocol.Product.shared`.
    """
    out: list[tuple[str, str, bool]] = []
    for path, rule in tc.targets():
        if any(k in rule for k in _LINK_EXE):
            out.append((path, 'exe', False))
        elif ('SHARED_LIBRARY_LINKER' in rule
              or 'MODULE_LIBRARY_LINKER' in rule):
            out.append((path, 'archive', True))
        elif any(k in rule for k in _LINK_LIB):
            out.append((path, 'archive', False))
    return sorted(set(out))


def _norm_cmd(command: str) -> str:
    """*command* with its build-local PATH operands removed, for comparison.

    Two objects built from one source differ ONLY in the paths THIS
    invocation writes and reads — the object (``-o <path>``) and, for a
    scanned source, the preprocessed intermediate it compiles.  Those name
    where a particular product put its copy; they say nothing about the
    translation unit, so a link may use either.  Stripping them leaves the
    FLAGS, which is what actually distinguishes two builds of one source:
    a header-only variant compiled with ``-DFMT_HEADER_ONLY`` keeps its
    ``-D`` and stays different, while LAPACK's per-driver copies — which
    differ in no flag — become equal.

    Flag VALUES are kept: they arrive joined (``-I<dir>``, ``-J<dir>``), so
    only a BARE path operand (one starting with ``/`` or a placeholder) is
    dropped.  A separate-valued flag would be the case to watch, and these
    builds spell none.
    """
    toks = shlex.split(command)
    out: list[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == '-o':
            i += 2                      # drop `-o` AND the object it names
            continue
        if t.startswith('/') or t.startswith('$'):
            i += 1                      # a bare path operand (the input)
            continue
        out.append(t)
        i += 1
    return ' '.join(out)


def _is_derivable_object(spelled: str, unit: str,
                         entry_norm: dict[str, str],
                         obj_norm: dict[str, str]) -> bool:
    """Whether *spelled* is the object *unit*'s own compile writes.

    ``@{objects}`` is expanded from the units the build SELECTED, one object
    per unit — the object the unit's own command writes.  A link operand
    that IS that object is reproducible from the units and may be abstracted.

    A build may compile ONE source into several objects (per target), and
    those objects are the SAME translation unit when the only difference is
    where they are written: LAPACK compiles 72 TESTING helpers once per
    driver (c/d/s/z) with identical flags, so linking any of them is
    equivalent and any may collapse to the placeholder.  What must NOT be
    abstracted is an object built with DIFFERENT flags — a header-only
    variant of the same source is a different translation unit, and the
    substitution would silently swap in the one the stem map has (measured:
    fmt links a per-target ``__/src/os.cc.o`` and the substitution put in
    the library's ``fmt.dir/src/os.cc.o``, which lacks
    ``report_system_error``).  PIC against non-PIC is the same case and the
    reason a unit is identified by its OWN object and not by its stem.
    Comparing the commands with their output operand removed is what
    separates the two: same flags → derivable, different flags → left
    verbatim, which is the verbatim-replay case.
    """
    mine = obj_norm.get(spelled)
    want = entry_norm.get(unit)
    return mine is not None and want is not None and mine == want


def _abstract_objects(command: str, spellings: 'list[str]') -> str:
    """*command* with its member-object operands replaced by ``@{objects}``.

    A link command names the objects of the units it links, and it names them
    as THIS build spelled them (``.../blas_obj.dir/isamax.f.o``).  That is a
    fact about the capture, not about the product: a unit may be built from a
    different language later, and its object becomes a different file — the
    recorded operand then names one that is not made, and the link dies on a
    missing file with no error that points at a language change (measured:
    LAPACK's ``libblas.a`` asked for ``isamax.f.o`` after ``isamax`` was
    converted, and ``ar`` reported only "No such file or directory").

    The product's members are already recorded as STEMS, so the operand list
    is redundant with information the protocol holds; collapsing it to one
    placeholder lets the generator expand it from the units it SELECTED.  The
    ``stems`` order is preserved, so the operands keep their recorded order.

    Only the operands named by *spellings* are touched; every other token —
    the compiler, the flags, the output path, a library path — is the
    build's and stays verbatim.  A command with no member operand (nothing to
    abstract) is returned unchanged, which is the verbatim-replay case.
    """
    out = command
    touched = False
    for spell in dict.fromkeys(spellings):
        for spelled in (f"'{spell}'", f'"{spell}"', spell):
            # A WHOLE token, bounded by whitespace (or the string's ends) —
            # NOT a substring.  A plain `replace` matched inside longer
            # operands, and a make directory names its members by bare
            # basenames, so `d.o` is a substring of `dl.o`, `fl.o` of `flb.o`
            # — replacing those corrupted the tokens they sat in (measured:
            # `ar crs libnastran.a cm@{objects} d@{objects} dl@{objects} …`).
            # A path spelling never collided this way, which is why only the
            # make path exposed it.
            pat = re.compile(r'(?<!\S)' + re.escape(spelled) + r'(?!\S)')
            if pat.search(out):
                out = pat.sub('\x00', out)
                touched = True
                break
    if not touched:
        return command
    # One placeholder for the whole run: a build links a set of objects, and
    # the set is exactly the product's members, so N operands become ONE name
    # the generator resolves (`flat_cmake._product_command`).  Runs collapse
    # to a single `@{objects}`; a run left split would expand to the members
    # once per operand.
    out = re.sub(r'(?:\x00\s*)+', '@{objects} ', out).replace('\x00', '')
    return out


def _products(tc: Toolchain, by_object: dict[str, str],
              obj_entry: dict[str, str]) -> list[Product]:
    """The link products, with their members recorded as STEMS and OBJECTS.

    Members are stems, never file names: a member spelled ``isamax.f.o``
    pins the link line to one form, and a unit converted to C++ would then
    drop out of the archive while the link line still asked for it.

    A product ALSO records which OBJECT of each member it links
    (``Product.object_ids``), because a stem is not enough to say it: a
    source the build compiles twice with different flags — PIC for a shared
    library against the static library's build — is two units, and the one
    object the stem map keeps cannot stand in for the other.  The recorded
    object operand is abstracted to ``@{objects}`` exactly as before; what
    changes is that the placeholder now expands from the object IDENTITY the
    product names, so a link line naming the shared library's object gets
    that object and not whichever copy the stem happened to fold to.

    The inputs come from ``-t query``, which is the build system's own
    answer about its own graph, rather than from the link command's operands
    — a command may name a response file, or a library by a path that is not
    an input edge at all.
    """
    targets = _link_targets(tc)
    inputs = tc.inputs_many([t for t, _, _ in targets])
    # The EXACT link command, per target, so a replay runs it verbatim rather
    # than re-deriving a link line (see Product.command).  Asked of the same
    # subtool and the same way the generated sources' commands are.
    commands = tc.commands_for([t for t, _, _ in targets])
    out: list[Product] = []
    for (target, kind, shared), (explicit, order), command in zip(
            targets, inputs, commands):
        objects: list[str] = []
        object_ids: list[str] = []
        libs: list[str] = []
        obj_spellings: list[str] = []
        for tok in (*explicit, *order):
            abs_tok = str(tc.to_abs(tok))
            if abs_tok in by_object:
                objects.append(by_object[abs_tok])
                # The unit's OWN object, by identity: what this product
                # links, and where a `@{objects}` expansion finds it.  A
                # source built twice with different flags has two of these,
                # and this is the record that tells them apart.
                object_ids.append(obj_entry[abs_tok])
                # How the command SPELLS this object, in the re-rooted
                # space — the operand `_abstract_objects` will replace.
                obj_spellings.append(tc.in_tree_space(abs_tok))
                continue
            if Path(tok).suffix in _LIB_EXT:
                libs.append(tc.in_tree_space(tok))
        objects = list(dict.fromkeys(objects))
        # Deduped by IDENTITY, not by stem: one product may link two objects
        # of one stem (the PIC and the plain build of a source), and the
        # expansion has to hand back both.
        object_ids = list(dict.fromkeys(object_ids))
        libs = list(dict.fromkeys(libs))
        if not objects:
            # A link edge with no unit of ours in it — a helper executable
            # the build system makes for itself (CMake probes the compiler
            # this way).  It is not part of the corpus's protocol.
            continue
        # Re-rooted like every other recorded command, so a replay writes
        # its products into ITS tree, not the capture tree.  The object
        # operands are then abstracted to `@{objects}` (see
        # :func:`_abstract_objects`) — the objects the CAPTURE build made,
        # which a link edge whose members change language must not keep
        # naming: the recorded operand is the `.f.o` a converted unit no
        # longer writes.  The placeholder resolves each member to the object
        # its OWN recorded identity names (see Product.object_ids).
        cmd = tc.in_tree_space_cmd(
            _absolutise_paths(command, str(tc.build))) if command else ''
        if command:
            cmd = _abstract_objects(cmd, obj_spellings)
        spelled_output = tc.in_tree_space(target)
        out.append(Product(
            output=spelled_output,
            kind=kind,
            shared=shared,
            # What goes INTO the product, by stem — one field for both
            # kinds, because `kind` already says which reading applies.
            # `libs` is separate because a library is a PATH, not a stem:
            # it may be one this protocol does not build.
            stems=tuple(objects),
            object_ids=tuple(object_ids),
            libs=tuple(libs) if (kind == 'exe' or shared) else (),
            command=cmd,
            directory=tc.dir_spelling(tc.build),
            # The response files THIS command reads, by the path it spells.
            # Read off the recorded command rather than the build's bindings,
            # because the question is which of them this edge actually uses —
            # and a path only this product names is exactly the one a replay
            # would otherwise look for in the capture tree.
            # Spelled as the command spells it — relative to `directory`, the
            # same convention `output` uses — so a replay materialises it
            # where the command will look.
            rspfiles=tuple(
                shlex.split(cmd_tok)[0][1:]
                for cmd_tok in (command.split() if command else ())
                if cmd_tok.startswith('@') and len(cmd_tok) > 1),
            # The other NAMES this product is reachable by, as links to it —
            # the loader's SONAME and the linker's unsuffixed name for a
            # shared library (see `Product.links`).  Read off the FILESYSTEM
            # rather than off the build's rule names: "a name that points at
            # this file" is the fact, and it is the same fact in every build
            # system, while the rule that made it is not.
            #
            # Spelled from the PRODUCT's own spelling rather than by
            # resolving the link: resolving follows the link and returns the
            # file it points at, which named the product itself and made the
            # replay symlink a file to ITSELF (`Too many levels of symbolic
            # links`).
            links=tuple(sorted(_sibling_spelling(spelled_output, s)
                               for s in _links_to(tc.to_abs(target)))),
        ))
    return out


def _sibling_spelling(spelled_product: str, link: Path) -> str:
    """*link*'s spelling: its product's ROOT, plus the link's own name."""
    head = spelled_product.rsplit('/', 1)[0] if '/' in spelled_product else ''
    return f'{head}/{escape_tree(link.name)}' if head else escape_tree(link.name)


def _links_to(target: Path) -> list[Path]:
    """Every entry in *target*'s directory that is a SYMLINK to it.

    One directory's worth of `scandir`, and only for a product.  A symlink
    whose own target is another symlink in the same chain resolves to
    *target* too, which is what makes this catch the whole chain
    (``libx.so`` -> ``libx.so.4`` -> ``libx.so.4.0.3``) in one pass.
    """
    try:
        real = Path(target).resolve()
        entries = list(Path(target).parent.iterdir())
    except OSError:
        return []
    out: list[Path] = []
    for p in entries:
        try:
            if p.is_symlink() and p.resolve() == real:
                out.append(p)
        except OSError:
            continue
    return out


# ── the install half ──────────────────────────────────────────

def _installs(tc: Toolchain, support_files: 'list[dict] | None' = None) -> list[dict]:
    """The install edges the build tree declares, as ``{source, dst}`` pairs.

    A build has two ways to put a file where a later step looks for it: it
    LINKS it (a product) or it INSTALLS it.  Only the first is in the edge
    list, so an install is invisible to everything that reads the graph — a
    compile database, the products, the generated sources.

    What installs is the build system's own driver, and it is not a build
    edge: it RE-RUNS the script the configure step wrote, so the files it
    writes are declared nowhere else.  Measured: a suite whose first
    registration runs that driver (a FIXTURE the rest require) exited
    non-zero, the runner reported every one of its 18 cases CRASHED, and the
    tree's own installed package config named a library file that did not
    exist.

    So the edges are read from the DRIVER'S OWN RECORDING — the install
    script in the build tree — and not from the install declarations in the
    project's build files.  The declarations are the source form, and making
    the recorded edges out of them means resolving generator expressions,
    components, and the three shapes a declaration has that name no file at
    all (an exported target set, a directory, a code fragment).  The
    configure step has already done exactly that, and its answer is the one
    the build actually runs; re-deriving it here would be a second, worse
    implementation of a build system's install rules.

    The script the driver runs is followed through its OWN ``include``
    directives, so what is recorded is the edge set the driver would
    execute, not every install script that happens to sit in the tree (a
    project's test corpora configure sub-builds, whose scripts are present
    and which the driver never runs).

    Only the two facts a reader cannot derive are kept: the file, and where
    under the prefix it lands.  The prefix and the destination root are the
    DRIVER's variables (its `--prefix` and `DESTDIR`), so a destination is
    recorded relative to them and the replay's own prefix decides the rest.

    An edge that copies a DIRECTORY TREE is carried as one, with its own
    type, because it is not a file edge and no file rule can express it: the
    source is a directory whose CONTENTS land in the destination (measured:
    ``file(INSTALL DESTINATION ".../include" TYPE DIRECTORY
    FILES ".../include/")``).  A tree the CORPUS ships is the one such edge
    that can be replayed; a tree the BUILD fills (the module directory a
    compiler writes into) is the replay's own content, which its own build
    makes where it needs it.

    And only an edge the replay can actually SATISFY is kept.  The driver
    stops at the first source it cannot find, so one recorded edge naming a
    file the replay does not have turns the whole install into a failure —
    and a build tree holds plenty of such files: an install that copies a
    file the CONFIGURE step wrote (an exported package config, a substituted
    header) names a file that is no edge of the graph and no part of the
    checkout.  Whether a file under the build tree is one of those is already
    answered elsewhere and is read, not re-decided: a product's own output
    (:attr:`Toolchain.produced`), or a file the protocol already carries
    (*support_files*, which the replay writes at its tree-relative place).
    A source OUTSIDE the build tree is the corpus's or the machine's, and is
    whatever the role rule says it is.  An IN-SOURCE build has no such
    question to ask — its build directory and its checkout are one path — so
    those edges are answered by the role rule too.
    """
    build = Path(tc.build)
    top = build / 'cmake_install.cmake'
    if not top.is_file():
        return []
    written = {str(f.get('path') or '') for f in (support_files or ())}
    # The same guard the one role rule applies, and for its reason: an
    # IN-SOURCE build has the build directory and the checkout at one path,
    # so "under the build directory" says nothing and every shipped file
    # would be asked a question about the build's own output.  Such a build's
    # paths are answered by the rule itself.
    out_of_source = str(tc.build) != str(tc.root)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for script in _install_scripts(top):
        try:
            text = script.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for rule in _install_rules(text):
            dst = rule['dst']
            f = rule['file']
            if not dst or not f:
                continue
            src = Path(f)
            # A relative operand resolves against the directory of the
            # script that names it, which is the convention CMake writes.
            if not src.is_absolute():
                src = script.parent / src
            src = Path(os.path.normpath(src))
            if rule['type'] == 'DIRECTORY':
                spelled = tc.in_tree_space(src)
                # What the corpus ships travels; what the build fills is
                # content the replay's own build makes for itself.
                if not spelled.startswith(CORPUS):
                    continue
                # The trailing slash is the difference between "the
                # directory" and "its contents", which is the whole meaning
                # of this edge.
                if f.replace('\\', '/').endswith('/'):
                    spelled += '/'
                out.append({'source': spelled, 'dst': dst,
                            'type': 'directory'})
                continue
            if out_of_source and tc._beneath(src, tc.build) is not None:
                # Under the build directory: the replay has it only if it is
                # an edge it runs or a file the protocol hands it.
                rel = tc._beneath(src, tc.root)
                # Asked of the RESOLVED path because that is how the produced
                # set is keyed: a name the build makes as a LINK to another of
                # its own outputs (`lib.so` → `lib.so.1.2`) resolves to the
                # output it points at, and it is the same file either way.
                made = (str(tc.to_abs(src)) in tc.produced
                        or str(src) in tc.produced)
                if rel is None:
                    if not made:
                        continue
                    spelled = tc.anchor_spelling(src) or str(src)
                elif made or str(rel) in written:
                    # A file the protocol carries: the replay writes it at its
                    # tree-relative place, so that is where it is.
                    spelled = TREE if rel == '.' else \
                        f'{TREE}/{escape_tree(rel)}'
                else:
                    continue
            else:
                spelled = tc.in_tree_space(src)
            key = (spelled, dst)
            if key in seen:
                continue
            seen.add(key)
            out.append({'source': spelled, 'dst': dst})
    return out


#: `include(...)` of another install script: how the driver reaches the
#: subdirectory scripts, and therefore how this follows the same edge set.
_INSTALL_INCLUDE_RE = re.compile(r'^\s*include\s*\(\s*"([^"]+)"\s*\)', re.M)

#: The keywords `file(INSTALL ...)` takes.  Everything between one keyword
#: and the next belongs to it, which is what lets the arguments be read
#: without re-implementing the command's own grammar.
_INSTALL_KEYWORDS = frozenset({
    'DESTINATION', 'TYPE', 'FILES', 'RENAME', 'PERMISSIONS', 'CONFIGURATIONS',
    'COMPONENT', 'NAMELINK_COMPONENT', 'OPTIONAL', 'EXCLUDE_FROM_ALL',
    'NAMELINK_ONLY', 'NAMELINK_SKIP', 'MESSAGE_NEVER', 'FOLLOW_SYMLINK_CHAIN',
    'FILE_PERMISSIONS', 'DIRECTORY_PERMISSIONS',
})

#: Where a destination starts, once the driver's own variables are taken off:
#: the prefix is the `--prefix` the driver is invoked with, and DESTDIR wraps
#: it, so what remains is the part the build DECLARES.
_INSTALL_PREFIX_VARS = ('$ENV{DESTDIR}', '${CMAKE_INSTALL_PREFIX}')


def _install_scripts(top: Path) -> list[Path]:
    """*top* and every install script it includes, transitively."""
    out: list[Path] = []
    queue = [top]
    seen: set[str] = set()
    while queue:
        script = queue.pop(0)
        if str(script) in seen or not script.is_file():
            continue
        seen.add(str(script))
        out.append(script)
        try:
            text = script.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for m in _INSTALL_INCLUDE_RE.finditer(text):
            inc = Path(m.group(1))
            queue.append(inc if inc.is_absolute() else script.parent / inc)
    return out


#: One CMake argument: a quoted string, a bracket argument, or a bare word.
#: Quoted forms are matched WHOLE so a parenthesis inside one cannot be read
#: as the end of the call, and a bare word excludes them so the balance below
#: is only ever counting the call's own.
_CMAKE_ARG_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|\[\[(.*?)\]\]|([^\s()]+)',
                           re.S)


def _cmake_arguments(text: str, i: int) -> list[str]:
    """The argument list of the call whose '(' *text* already passed."""
    args: list[str] = []
    depth = 1
    while i < len(text):
        m = _CMAKE_ARG_RE.match(text, i)
        if m:
            if m.group(1) is not None:
                args.append(re.sub(r'\\(.)', r'\1', m.group(1)))
            elif m.group(2) is not None:
                args.append(m.group(2))
            else:
                args.append(m.group(3))
            i = m.end()
            continue
        ch = text[i]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                return args
        i += 1
    return args


def _install_rules(text: str) -> list[dict]:
    """Every ``file(INSTALL ...)`` in *text*, one entry per file it writes.

    Each entry is ``{file, dst, type}``: what is copied, where under the
    prefix it lands, and whether it is one file or a directory tree.  A
    directory edge's destination is the destination itself — the tree's
    contents land in it — while a file's carries the file's own name.
    """
    out: list[dict] = []
    i = 0
    while True:
        m = re.compile(r'\bfile\s*\(\s*INSTALL\b').search(text, i)
        if m is None:
            break
        argv = _cmake_arguments(text, m.end())
        i = m.end() + 1
        fields: dict[str, list[str]] = {}
        keyword = ''
        for tok in argv:
            if tok in _INSTALL_KEYWORDS:
                keyword = tok
                fields.setdefault(keyword, [])
            elif keyword:
                fields[keyword].append(tok)
        files = [f for f in (fields.get('FILES') or ()) if f]
        if not files:
            continue
        kind = (fields.get('TYPE') or ['FILE'])[0].upper()
        # RENAME names the ONE file it accompanies, so it is read only there.
        rename = (fields.get('RENAME') or [''])[0] if len(files) == 1 else ''
        dest = (fields.get('DESTINATION') or [''])[0]
        # The destination as the build declares it: the driver's own
        # variables come off here, because the replay's prefix is its own.
        for var in _INSTALL_PREFIX_VARS:
            dest = dest.replace(var, '')
        dest = dest.lstrip('/').rstrip('/')
        for f in files:
            if kind == 'DIRECTORY':
                out.append({'file': f, 'dst': dest, 'type': 'DIRECTORY'})
                continue
            name = rename or Path(f).name
            out.append({'file': f, 'dst': f'{dest}/{name}' if dest else name,
                        'type': kind})
    return out


# ── the generated half ────────────────────────────────────────

def _command_working_dir(command: str) -> Path | None:
    """Return the target directory of a leading ``cd <dir> && ...`` shell step."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if len(argv) >= 3 and argv[0] == 'cd' and argv[2] == '&&':
        return Path(argv[1])
    return None


def _generated(tc: Toolchain) -> tuple[list[dict], list[dict]]:
    """Sources the build produces, with the command and inputs that make them.

    ``CUSTOM_COMMAND`` is the rule a build system gives a hand-written
    generator, and the outputs that are SOURCES are the ones a generated
    build must reproduce: it cannot compile a file that does not exist.

    When a ``CUSTOM_COMMAND`` edge has NO build command (``ninja -t commands -s``
    is empty — a configure-time generated source), it is captured as a
    configure-time support file instead of a build-time generator.

    Deduped by ABSOLUTE path rather than by target name, and not just for
    tidiness: a generator names each output twice, once relative to the tree
    and once absolutely, as two separate targets.  Asking for a command per
    SPELLING would ask twice for one file, which is the misalignment the
    count check in :meth:`Toolchain.commands_for` exists to refuse.
    """
    rule_of = {path: rule for path, rule in tc.targets()}
    pairs: dict[str, str] = {}
    gen_exts = SOURCE_EXTS | _INCLUDE_EXTS
    for path, rule in rule_of.items():
        if rule != 'CUSTOM_COMMAND':
            continue
        if Path(path).suffix not in gen_exts:
            continue
        pairs.setdefault(str(tc.to_abs(path)), path)

    def _expand_phony_deps(raw_deps: list[str]) -> list[str]:
        resolved: list[str] = []
        queue = list(raw_deps)
        seen_phony: set[str] = set()
        while queue:
            cur = queue.pop(0)
            if rule_of.get(cur) == 'phony':
                if cur in seen_phony:
                    continue
                seen_phony.add(cur)
                ex, od = tc.inputs_many([cur])[0]
                queue.extend([*ex, *od])
            else:
                resolved.append(cur)
        return resolved

    out: list[dict] = []
    configure_sources: list[dict] = []
    if pairs:
        ordered = sorted(pairs.items())
        # Asked by the spelling `targets()` reported, not by the resolved path: a
        # target has exactly the name its build system gave it, and asking for
        # the absolute form fails on any generator that did not declare one.  The
        # resolved path is for identity, not for asking.
        spelled = [sp for _, sp in ordered]
        commands = tc.commands_for(spelled)
        inputs = tc.inputs_many(spelled)
        for (abs_out, _), command, (explicit, order) in zip(ordered, commands,
                                                            inputs):
            if not command:
                p = Path(abs_out)
                try:
                    rel = p.relative_to(tc.root).as_posix()
                    text = p.read_text(encoding='utf-8')
                except (ValueError, OSError, UnicodeDecodeError):
                    continue
                configure_sources.append({'path': rel, 'content': text})
                continue
            # The rule's inputs are what must re-run it, deduped because the two
            # spellings of one edge give its inputs twice.
            depends = sorted({tc.in_tree_space(tc.to_abs(t))
                              for t in _expand_phony_deps([*explicit, *order])})
            cmd_dir = _command_working_dir(command)
            out.append({
                'output': tc.in_tree_space(abs_out),
                'command': (tc.in_tree_space_cmd(command, directory=cmd_dir)
                            if cmd_dir is not None
                            else tc.in_tree_space_cmd(command)),
                'depends': depends,
            })

    # Post-product staging edges reachable from `all` whose inputs include
    # linked build products (e.g. copying built runtime libraries into a test
    # directory after linking).
    product_outputs = {
        str(tc.to_abs(p))
        for p, r in rule_of.items()
        if any(k in r for k in (*_LINK_EXE, *_LINK_LIB))
    }
    if product_outputs:
        in_default = tc.default_inputs()
        post_pairs: dict[str, str] = {}
        for path, rule in rule_of.items():
            if rule != 'CUSTOM_COMMAND' or path not in in_default:
                continue
            if Path(path).suffix in gen_exts:
                continue
            post_pairs.setdefault(str(tc.to_abs(path)), path)
        for abs_out, sp in sorted(post_pairs.items()):
            try:
                command = tc.run('-t', 'commands', '-s', sp).strip()
            except ExtractionError:
                continue
            if not command:
                continue
            explicit, order = tc.inputs_many([sp])[0]
            expanded = _expand_phony_deps([*explicit, *order])
            if not any(str(tc.to_abs(d)) in product_outputs for d in expanded):
                continue
            if str(tc.build) != str(tc.root):
                staged: set[str] = set()
                try:
                    tokens = shlex.split(command)
                except ValueError:
                    tokens = []
                for tok in tokens:
                    if not tok.startswith('/'):
                        continue
                    cand = Path(tok)
                    if (tc._beneath(cand, tc.build) is not None
                            and cand.suffix in _BUILD_ARTIFACT_EXTS
                            and cand.is_file()):
                        staged.add(str(tc.to_abs(cand)))
                        staged.add(str(Path(os.path.normpath(cand))))
                if staged:
                    tc.produced = tc.produced | frozenset(staged)
            depends = sorted({tc.in_tree_space(tc.to_abs(t))
                              for t in expanded})
            cmd_dir = _command_working_dir(command)
            out.append({
                'output': tc.in_tree_space(abs_out),
                'command': (tc.in_tree_space_cmd(command, directory=cmd_dir)
                            if cmd_dir is not None
                            else tc.in_tree_space_cmd(command)),
                'depends': depends,
                'always': True,
            })
    return out, configure_sources


# ── the whole thing ───────────────────────────────────────────


def _cmake_cache(build: Path) -> Path | None:
    """The CMake cache of *build*, if it is a CMake tree."""
    direct = build / 'CMakeCache.txt'
    if direct.is_file():
        return direct
    for sub in sorted(build.glob('*/CMakeCache.txt')):
        return sub
    return None


#: Directory-making flags, and which `build` field each operand belongs to.
_DIR_FLAGS: dict[str, str] = {'-I': 'include_dirs', '-isystem': 'include_dirs',
                              '-J': 'module_dirs', '-module': 'module_dirs'}


def _dir_operands(command: str) -> list[tuple[str, str]]:
    """Every ``(flag, directory)`` a command carries, in either spelling.

    ``-Jdir`` and ``-J dir`` are one fact told two ways, and a reader that
    knew only one would miss half the directories on a real corpus.  Only
    flags this module knows the meaning of are returned.
    """
    try:
        argv = shlex.split(command)
    except ValueError:
        return []
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        hit = None
        for flag in _DIR_FLAGS:
            if tok == flag and i + 1 < len(argv):
                out.append((flag, argv[i + 1]))
                i += 2
                hit = flag
                break
            if len(tok) > len(flag) and tok.startswith(flag):
                out.append((flag, tok[len(flag):]))
                i += 1
                hit = flag
                break
        if hit is None:
            i += 1
    return out


def capture_build(proto: Protocol, tree_root: Path | str, *,
                  cfg: dict | None = None) -> dict:
    """The ``build`` section: observed where it can be, declared where not.

    Two of the three kinds of fact here need no declaration at all, because
    the build already states them.  The module and include directories are
    the operands of ``-J``/``-I`` on the recorded commands -- so they are read
    from *proto* rather than asked of a corpus setup script a second time: a
    value stated twice drifts, and the drift is silent.  A directory under
    `${TREE}` travels with the protocol; one outside it is the project's own
    and stays absolute, like every other such path.

    The third kind cannot be observed, and that is why it is a DECLARATION:
    ``policy`` flags (``-falign-functions=64``) are applied by the consumer to
    every unit and appear on no recorded command, so a protocol that fails to
    carry them builds without them and says nothing.  ``optimize`` is the same
    shape -- a mapping from the source's optimization token to the one the
    CONVERTED code must use -- and a corpus that needs none says so with an
    empty map rather than by omission.

    *cfg* is the corpus config the keys have lived in; they are read from it
    here so that the section can be filled for a corpus onboarded before the
    keys moved into the protocol, and left empty for one that declares none.
    """
    cfg = cfg or {}
    tree = Path(tree_root).resolve()
    mods: list[str] = []
    incs: list[str] = []
    for e in proto.compilation:
        for flag, operand in _dir_operands(e.command or ''):
            bucket = mods if _DIR_FLAGS[flag] == 'module_dirs' else incs
            bucket.append(_repl_spelling(operand, tree))
    flags = cfg.get('flags') if isinstance(cfg.get('flags'), dict) else {}
    optimize = flags.get('optimize') or cfg.get('optimize') or {}
    policy = flags.get('policy') or cfg.get('policy_flags') or []
    return normalise_build({
        'flags': {'optimize': dict(optimize), 'policy': list(policy)},
        'module_dirs': sorted(set(mods)),
        'include_dirs': sorted(set(incs)),
    })


def capture_prepare(*, declared: 'list[dict] | None' = None) -> list[dict]:
    """The ``prepare`` section: what the corpus needs ONCE, checked each time.

    The list is ENTIRELY declared, and that is the point: a prepare op is a
    portability patch the corpus needs in order to build at all, which is a
    delta between the shipped source and a buildable one.  Nothing in the
    shipped source states it, so nothing here can derive it — the ops arrive
    from the caller and are carried through with their checks intact.

    **Submodules are NOT a prepare op.**  They used to be derived here as one
    fixed ``git submodule update --init --recursive`` op, and that was the
    wrong place on both counts: the fetch has already run it by the time this
    is called (see the fetching step), so the op could only ever report
    "already done" — and its check had to exist at all only because the op
    might not have run.  Fetching a checkout's submodules is part of fetching
    the checkout, so it happens there, once, unconditionally; a tree that
    vendors nothing makes the command a no-op (measured: 17 ms) and needs no
    gate.  What remains for `prepare` is the ops only a reader of the project
    can name.
    """
    return [dict(op) for op in (declared or ())]


def gitmodules_paths(project_root: Path | str) -> list[str]:
    """The submodule paths the PROJECT declares, via git's own reader.

    ``.gitmodules`` is where a project states "this directory is a library I
    vendored", and ``git config -f`` is the interface git maintains for
    reading it — the file's escapes and continuation rules are git's, not
    ours, so it is asked rather than parsed.

    Asked of the project checkout, which the onboarding run has: it is the
    project it just built, and it passed its directory to cmake/make.  The
    BUILD tree does not carry this file (MYSTRAN's build copies only
    ``Source/`` and ``submodules/`` into its overlay), which is why the
    build's own cache is the fallback rather than the other way round.
    """
    import subprocess
    root = Path(project_root)
    if not (root / '.gitmodules').is_file():
        return []
    r = subprocess.run(
        ['git', 'config', '-f', str(root / '.gitmodules'),
         '--get-regexp', r'^submodule\..*\.path$'],
        capture_output=True, text=True)
    if r.returncode or not r.stdout.strip():
        return []
    out = []
    for line in r.stdout.splitlines():
        _, _, val = line.partition(' ')
        if val.strip():
            out.append(val.strip().strip('/'))
    return out

def subproject_roots(build: Path | str,
                     tree_root: Path | str) -> tuple[str, ...]:
    """The source dirs the build pulled in as SUB-PROJECTS, in stem space.

    A vendored library is a project the corpus called in and built, and a
    CMake build says so in its own cache: ``CMAKE_HOME_DIRECTORY`` is the
    project, and every other ``<Name>_SOURCE_DIR`` is a directory a
    ``project()`` was declared in and ``add_subdirectory`` pulled in.

    Measured, this is exactly the split and nothing else is:

    * MYSTRAN — ``Mystran_SOURCE_DIR`` IS ``CMAKE_HOME_DIRECTORY``, beside
      ``GKlib``/``LAPACK``/``METIS``/``SuperLU``.  The four are vendored.
    * LAPACK — one entry, ``LAPACK_SOURCE_DIR``, the home directory itself.
      Nothing is vendored, so all 6794 units are LAPACK's own.
    * NASTRAN-95 — a Makefile build with no cache, so no sub-projects.

    Every signal that was tried before this one and rejected on the real
    corpora, each for a reason the data shows:

    * **"compiled into an archive"** — ``liblapack.a``'s 4373 members ARE
      LAPACK's own code, so it marks the one corpus that IS a library as
      foreign.
    * **the exe vs archive member sets** — disjoint for LAPACK, but they
      intersect for MYSTRAN (the vendored SuperLU host code is in both).
    * **object output paths, include flags, ``add_subdirectory`` in the
      sources** — MYSTRAN compiles its own ``Source/`` AND its vendored
      ``submodules/`` into the same ``CMakeFiles/mystran.dir/`` with the same
      ``-J`` module directory; and LAPACK's own ``INSTALL/`` declares a
      ``project()`` too, so "a nested project" alone is not provenance.
    * **``.gitmodules``** — the right idea, but the build tree does not have
      it: MYSTRAN's build copies only ``Source/`` and ``submodules/`` into
      its overlay, and the protocol is captured from the BUILD tree, so
      provenance has to be read from what the build itself recorded.

    The result is returned as the corpus's OWN roots — the complement —
    because that is what a consumer scopes TO.  A root is a prefix holding
    one of the corpus's own units and no vendored one.  Empty means no
    narrowing: every unit is the corpus's.
    """
    build = Path(build).resolve()
    cache = _cmake_cache(build)
    if cache is None:
        return ()
    values: dict[str, str] = {}
    for line in cache.read_text(encoding='utf-8', errors='replace').splitlines():
        if '=' not in line or line.startswith(('//', '#')):
            continue
        key, _, val = line.partition('=')
        values[key.split(':')[0]] = val.strip()

    def _norm(text: str) -> str:
        return str(Path(text).resolve())

    home = values.get('CMAKE_HOME_DIRECTORY', '')
    if not home:
        return ()
    home_n = _norm(home)
    # The project the corpus IS: the one whose source dir is the home.  Its
    # binary dir is the corpus's OWN build output — LAPACK's `build/` holds
    # LAPACK's own generated sources — so it is NOT vendored, even though the
    # path differs from the home.  A corpus vendoring a library gets that
    # library's binary dir instead (MYSTRAN's `Binaries/lapack`), and the two
    # are told apart by PROJECT NAME, not by the path.
    home_projects = {
        k[: -len('_SOURCE_DIR')] for k, v in values.items()
        if k.endswith('_SOURCE_DIR') and v and _norm(v) == home_n
    }
    subdirs: set[str] = set()
    for k, v in values.items():
        if not v:
            continue
        for suffix in ('_SOURCE_DIR', '_BINARY_DIR'):
            if k.endswith(suffix):
                if k[: -len(suffix)] in home_projects:
                    break             # the corpus's own project
                subdirs.add(_norm(v))
                break
    if not subdirs:
        return ()
    return tuple(sorted(subdirs))


def own_roots_for(proto: Protocol, build: Path | str,
                  tree_root: Path | str,
                  project_root: Path | str | None = None) -> tuple[str, ...]:
    """``proto``'s own roots — the complement of what the project VENDORED.

    Two statements of the same fact, preferred in this order because they are
    the same fact stated by the same party at different distances:

    1. **``.gitmodules``**, read through ``git config -f``.  The project
       says outright which directories are libraries it vendored.  This is
       the authority, and the onboarding run can always read it: it is the
       run that BUILT the project, so it knows the checkout it built.
    2. **the build's CMake cache**, whose ``<Name>_SOURCE_DIR`` entries name
       every directory a ``project()`` was declared in that the top-level
       build pulled in.  The same answer, recorded by the build, for a run
       that captured a tree without its checkout beside it.

    Whichever states it, the vendored set is then closed under generation to
    a fixed point: a unit made FROM a vendored unit is the vendored library's
    too.  That closure is what a path test on a corpus root cannot see, and
    it cuts both ways — MYSTRAN's 570 ``*_64.f`` are made from
    ``submodules/lapack`` and go, while LAPACK's 3489 are made from LAPACK's
    OWN ``BLAS/SRC`` and stay.

    **Nothing here mentions a suffix.** A unit is kept iff it participates in
    the build as the corpus's own, and the ``*_64`` units are just units: the
    ones LAPACK generated are LAPACK's, the ones MYSTRAN generated are the
    library's, and the rule says so without knowing what a suffix is.

    Signals that were tried and REJECTED, each on the real corpora:

    * **"compiled into an archive"** — ``liblapack.a``'s 4373 members ARE
      LAPACK's own code, so it marks the one corpus that IS a library as
      foreign.
    * **the exe vs archive member sets** — disjoint for LAPACK, but they
      intersect for MYSTRAN (the vendored SuperLU host code is in both).
    * **object output paths, include flags, ``add_subdirectory`` in the
      sources** — MYSTRAN compiles its own ``Source/`` AND its vendored
      ``submodules/`` into the same ``CMakeFiles/mystran.dir/`` with the same
      ``-J`` module directory.
    * **a nested ``project()`` alone** — LAPACK's own ``INSTALL/`` declares
      one too, so it is only usable together with the cache's record of what
      the TOP-LEVEL build actually pulled in.

    Empty means no narrowing: every unit is the corpus's.  A root is the
    shortest prefix of an own unit that holds no vendored one.
    """
    vendored = _vendored_stems(proto, build, tree_root, project_root)
    if not vendored:
        return ()
    own = [e.stem for e in proto.compilation if e.stem not in vendored]
    if not own:
        return ()
    roots: set[str] = set()
    for path in own:
        parts = path.split('/')
        for i in range(1, len(parts) + 1):
            pref = '/'.join(parts[:i])
            # Too shallow: an ancestor OF a vendored unit, so it holds the
            # library too.  One level deeper.
            if any(v == pref or v.startswith(pref + '/') for v in vendored):
                continue
            roots.add(pref)
            break
    return tuple(sorted(roots))


def _vendored_stems(proto: Protocol, build: Path | str,
                    tree_root: Path | str,
                    project_root: Path | str | None) -> set[str]:
    """The units that belong to a library the project vendored.

    TWO signals, UNIONED.  ``.gitmodules`` names the directories the project
    checked out as libraries; the build's cache names each sub-project's
    ``_SOURCE_DIR`` AND its ``_BINARY_DIR``, and the binary dir is where a
    library that GENERATES sources writes them.  Neither alone is the whole
    vendored set: ``.gitmodules`` (the authority on provenance) does not know
    where the build PUT the library, and the cache does not know which
    directory is the checkout.  Measured: MYSTRAN declares
    ``submodules/lapack`` in ``.gitmodules`` and builds LAPACK into
    ``Binaries/lapack``, whose generated ``SRC/lapack_64_obj/*.f`` are 572
    units of LAPACK's that the project does not own — a signal that knows only
    the source dir reads them as the corpus's own.
    """
    vendored: set[str] = set()

    tree = Path(tree_root).resolve()
    prefixes: set[str] = set(gitmodules_paths(project_root)
                             if project_root else [])
    for d in subproject_roots(build, tree_root):
        try:
            rel = Path(d).relative_to(tree).as_posix()
        except ValueError:
            continue              # outside the tree: not ours to map
        if rel:
            prefixes.add(rel)
    prefixes = {p.strip('/') for p in prefixes if p.strip('/')}
    if prefixes:
        # Whole path segments, because the protocol spells the same directory
        # through the build's overlay (`submodules/lapack` becomes
        # `src_overlay/submodules/lapack/...`).
        for e in proto.compilation:
            seg = f'/{e.stem}/'
            if any(f'/{p}/' in seg for p in prefixes):
                vendored.add(e.stem)

    if not vendored:
        return set()
    by_file = {e.file: e.stem for e in proto.compilation}

    def _stem(text: str) -> str:
        if text.startswith(TREE):
            return canonical_stem(text[len(TREE):].lstrip('/'))
        return by_file.get(text) or canonical_stem(text)

    order = list(proto.generated_inputs or ())
    for _ in range(len(order) + 1):
        changed = False
        for g in order:
            out = _stem(str(g.get('output') or ''))
            if out in vendored:
                continue
            ins = [_stem(str(d)) for d in (g.get('depends') or ())]
            if ins and any(i in vendored for i in ins):
                vendored.add(out)
                changed = True
        if not changed:
            break
    return vendored



def capture_tests(tc: Toolchain) -> list[dict]:
    """The build's test registrations, through CTest's own JSON interface.

    A generated build must be runnable the way the project runs it, and for a
    self-verifying corpus the test suite IS the verdict — so the
    registrations have to travel with the protocol.  They are read from
    ``ctest --show-only=json-v1``, the interface CTest maintains for exactly
    this, rather than from the generated ``CTestTestfile.cmake``: that is
    CMake's internal format, and its escapes, variable expansion and ordering
    belong to CMake.

    Each entry keeps only what a generator needs to re-register it — the
    name, the command as an argument vector, the working directory and the
    ``DEPENDS`` list (LAPACK's summary test depends on all 214 drivers).  The
    backtrace is dropped: it names the project's own CMakeLists line, which a
    generated build does not have.

    Every path is re-spelled by the ROLE the toolchain gives it — the same
    rule the unit and product commands get (see
    :meth:`Toolchain.anchor_spelling`).  It used to be re-spelled
    ``escape_roots``, tree FIRST and blind, which answered "under the tree"
    for anything under it and so filed a corpus-shipped directory a test
    READS (and a shipped file it reads) as a build product: a replay then
    looked for them in its own tree, where the corpus had never put them.
    Measured on a corpus whose test reads ``<checkout>/files``.

    A build with no CTest registration returns ``[]`` — an absent
    declaration, not an error.
    """
    build = Path(tc.build).resolve()
    ctest = shutil.which('ctest')
    if ctest is None:
        return []
    if not (build / 'CTestTestfile.cmake').is_file():
        return []
    try:
        proc = subprocess.run([ctest, '--show-only=json-v1'], cwd=str(build),
                              capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode:
        return []
    text = proc.stdout
    start = text.find('{')
    if start < 0:
        return []
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[start:])
    except (ValueError, json.JSONDecodeError):
        return []

    where = Path(tc.build)

    def _spell(value: str) -> str:
        """One registered ARGV element, spelled by its role.

        The rule is the toolchain's (see
        :meth:`Toolchain.anchor_spelling`), so a path a test reads and a path
        a unit compiles cannot come out spelled against different anchors.
        """
        return tc._spell_test_arg(str(value), where)

    def _spell_value(value):
        """A property's value, spelled like the registration's own arguments.

        A property is a LIST or a scalar, and CTest says which: ``DEPENDS`` and
        ``ENVIRONMENT_MODIFICATION`` come as lists, ``WORKING_DIRECTORY`` and
        ``WILL_FAIL`` as one value.  The shape is preserved rather than
        flattened, because a generator that needs to register it back has to
        know which it was.
        """
        if isinstance(value, (list, tuple)):
            return [tc._spell_test_var(str(v), where) for v in value]
        return tc._spell_test_var(str(value), where)

    out: list[dict] = []
    for t in payload.get('tests') or ():
        name = str(t.get('name') or '')
        command = [_spell(str(c)) for c in (t.get('command') or ())]
        if not name or not command:
            continue
        entry: dict = {'name': name, 'command': command}
        props = t.get('properties') or ()
        for prop in props:
            pname = str(prop.get('name') or '')
            if pname == 'WORKING_DIRECTORY':
                entry['working_directory'] = _spell(str(prop.get('value')))
            elif pname == 'DEPENDS':
                # CTest reports this one as a LIST already.  Stringifying it
                # and splitting on ';' wrapped the whole list in a
                # one-element list of its own repr, which a generator would
                # then register as a single dependency on a nonsense name.
                value = prop.get('value')
                if isinstance(value, str):
                    deps = [d for d in value.split(';') if d]
                else:
                    deps = [str(d) for d in (value or ())]
                if deps:
                    entry['depends'] = deps
            elif not pname.startswith('_'):
                # EVERY OTHER PROPERTY THE REGISTRATION DECLARES.  A
                # registration is not only a command: properties beside it
                # decide what its exit status MEANS (WILL_FAIL), what it can
                # find at run time (ENVIRONMENT_MODIFICATION: PYTHONPATH,
                # LD_LIBRARY_PATH), what may run beside it (FIXTURES_*,
                # PROCESSORS) and how long it may take (TIMEOUT).
                #
                # Keeping only WORKING_DIRECTORY/DEPENDS was invisible while
                # a replay ran in a MIRROR of the capture tree: the registry
                # it read was the CAPTURE's — CMake's own file, with every
                # property in it — so the replay's registrations were never
                # the ones under test.  Measured once the tree is empty, two
                # corpora, one mechanism: a dump-and-restore example whose
                # expected exit-1 was registered WILL_FAIL failed as a real
                # failure (7 cases), and a python suite whose built library
                # was put on PYTHONPATH/LD_LIBRARY_PATH by
                # ENVIRONMENT_MODIFICATION died importing it (20 cases).
                #
                # `_`-prefixed names are CMake's own bookkeeping — the
                # backtrace names the project's CMakeLists line, which a
                # generated build does not have and CMake would refuse.
                entry.setdefault('properties', {})[pname] = _spell_value(
                    prop.get('value'))
        out.append(entry)
    return out



def _corpus_size_index(corpus_abs: Path,
                       exclude: 'tuple[Path, ...]' = (),
                       ) -> dict[int, list[Path]]:
    """Map file byte size to paths under *corpus_abs* for lazy SHA-256 matching."""
    excluded = {p.resolve() for p in exclude}
    by_size: dict[int, list[Path]] = {}
    for root, dirs, names in os.walk(corpus_abs):
        where = Path(root).resolve()
        if where in excluded:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs
                   if d != '.git' and (where / d).resolve() not in excluded]
        for n in names:
            p = where / n
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            by_size.setdefault(sz, []).append(p)
    return by_size


def _sha256_file(path: Path) -> str | None:
    import hashlib
    h = hashlib.sha256()
    try:
        with path.open('rb') as fh:
            for chunk in iter(lambda: fh.read(65536), b''):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def capture_support_files(tests: list[dict], build: Path | str,
                          tree_root: Path | str, *,
                          include_dirs: 'list[str] | tuple[str, ...]' = (),
                          produced: 'list[str] | tuple[str, ...]' = (),
                          corpus_root: Path | str | None = None,
                          pre_test_files: 'set[Path] | None' = None,
                          product_dirs: 'list[Path] | tuple[Path, ...] | None' = None,
                          ) -> list[dict]:
    """Files the registered tests READ that neither compile nor generate.

    A test command names three kinds of path, and they must not be treated
    alike:

    * ``-DOUTPUT=`` — where the driver WRITES its results.  A file, not an
      input; capturing it would hand the suite a run it did not perform.
    * an executable under the tree — a build product, produced by the build
      like any other.
    * anything else the command READS — LAPACK's ``lapack_testing.py`` (the
      aggregator the project's CMake ``file(COPY)``s in) and its eight
      ``*_64.in`` inputs, which CMake derives from the corpus's own ``.in``
      by substituting output names.

    The last kind is what this captures, as CONTENT: there is no command to
    replay, because the derivation is a ``string(REPLACE)`` in the project's
    own CMakeLists, and reimplementing it here would be a second and worse
    implementation of something CMake already ran.

    Measured on LAPACK: 9 files, ~101 KB.  The registry's own inputs, not a
    copy of the project.

    *include_dirs* is the same question asked of the WHOLE build rather than
    of the tests: the directories the units' own include flags (``-I``,
    ``-isystem``) name, in the protocol's own spelling.  A header in one of
    them that the build does not produce is a CONFIGURE-TIME artifact — a
    ``configure_file`` output, which a replay has no edge for.  Without it
    the replay compiles against a tree whose header was never made
    (measured: a corpus whose ``-I<build>`` held two generated headers, and
    the replayed build died with ``Fatal Error: arpackicb.h: No such file or
    directory`` — a failure naming the header, the include path and nothing
    else).

    The TESTS' own working directories are the last place the same question
    is asked, and they are the only one where the reading is not named.  A
    test reads its data by a path RELATIVE to the directory it runs in, so
    that directory is where a project's test data must be for the suite to
    work at all — and a file in it that the build does not produce is a
    configure-time artifact for exactly the reason *include_dirs* is
    (measured: a ``configure_file`` output a registration configures a
    project from, and a ``file(COPY)`` of the corpus's own ``inputs/``, 21
    files, named by no command and no property).  See
    :func:`_files_nothing_else_accounts_for` for what the build's own
    directories are left out for.
    """
    build = Path(build).resolve()
    tree = Path(tree_root).resolve() if tree_root else build
    seen: dict[str, dict] = {}
    produced = {str(p) for p in (produced or ())}
    corpus_abs = Path(corpus_root).resolve() if corpus_root else None
    size_index: dict[int, list[Path]] | None = None
    corpus_hashes: dict[Path, str] = {}

    def _match_corpus_copy(src: Path) -> str | None:
        nonlocal size_index
        if corpus_abs is None or not src.is_file():
            return None
        try:
            sz = src.stat().st_size
        except OSError:
            return None
        if size_index is None:
            exclude = (
                build,
                corpus_abs / '.work',
                corpus_abs / 'benchmark_results',
                corpus_abs / 'origin_release',
            )
            size_index = _corpus_size_index(corpus_abs, exclude=exclude)
        cands = size_index.get(sz)
        if not cands:
            return None
        digest = _sha256_file(src)
        if digest is None:
            return None
        for cand in cands:
            ch = corpus_hashes.get(cand)
            if ch is None:
                ch = _sha256_file(cand) or ''
                corpus_hashes[cand] = ch
            if ch == digest:
                return escape_roots(str(cand), [(corpus_abs, CORPUS)])
        return None

    def _add(src: Path, dest_rel: str, *,
             allow_binary_copy: bool = False) -> None:
        if dest_rel in seen or not src.is_file():
            return
        if pre_test_files is not None and src.resolve() not in pre_test_files:
            return
        if src.suffix in _BUILD_ARTIFACT_EXTS:
            return
        copy_src = _match_corpus_copy(src)
        if copy_src is not None:
            seen[dest_rel] = {'path': dest_rel, 'copy_from': copy_src}
            return
        try:
            raw = src.read_bytes()
        except OSError:
            return
        # BINARY content is not a support file.  These are captured as TEXT and
        # embedded in the generated CMakeLists as a bracketed argument, and a
        # NUL byte ends a bracket argument at CMake's lexer — so one binary
        # (a `.gcda` coverage file, an in-source build product that landed in
        # the tree) poisons the whole file with a parse error that names no
        # cause.  A file the tests READ as DATA is readable without a decoder;
        # only text can be re-materialised as CMake source.
        if b'\x00' in raw:
            if allow_binary_copy and src.suffix not in _BUILD_ARTIFACT_EXTS:
                seen[dest_rel] = {
                    'path': dest_rel,
                    'copy_from': str(src.resolve()),
                }
            return
        try:
            data = raw.decode('utf-8')
        except UnicodeDecodeError:
            if allow_binary_copy and src.suffix not in _BUILD_ARTIFACT_EXTS:
                seen[dest_rel] = {
                    'path': dest_rel,
                    'copy_from': str(src.resolve()),
                }
            return
        if len(raw) > 262144:
            seen[dest_rel] = {'path': dest_rel, 'copy_from': str(src.resolve())}
            return
        seen[dest_rel] = {'path': dest_rel, 'content': data}

    for t in tests:
        command = list(t.get('command') or ())
        for arg in command:
            if arg.startswith('-DOUTPUT=') or arg.startswith('/usr/') \
                    or Path(arg).name in ('cmake', 'ctest'):
                continue
            value = arg.split('=', 1)[1] if arg.startswith('-D') \
                and '=' in arg else arg
            if value.startswith(TREE):
                src = Path(expand_tree(value, tree))
                try:
                    rel = src.relative_to(tree).as_posix()
                except ValueError:
                    continue
                if src.suffix == '' and src.is_file() and os.access(
                        src, os.X_OK):
                    continue          # a build product, not a support file
                _add(src, rel)
            elif not value.startswith('-') and '/' not in value \
                    and value.endswith('.py'):
                # A bare relative name: the command runs in its working
                # directory, so the file sits in the tree root.
                _add(build / value, value)
            elif not value.startswith('-') and not Path(value).is_absolute():
                where = t.get('working_directory') or ''
                if where.startswith(TREE):
                    wd = Path(expand_tree(where, tree))
                    cand = (wd / value).resolve()
                    try:
                        rel = cand.relative_to(tree).as_posix()
                    except ValueError:
                        rel = ''
                    if rel and cand.is_file() and str(cand) not in produced \
                            and not (cand.suffix == '' and os.access(cand, os.X_OK)):
                        _add(cand, rel)
    # The same question for the BUILD, asked of the COMPILER's own answer:
    # the dependency file a scan wrote lists exactly the files the unit READ,
    # so a file in it that the build does not produce is a configure-time
    # artifact the replay has no edge for (see the docstring).  Reading the
    # dependency list rather than scanning the include DIRECTORIES is what
    # keeps this to what the build actually used: a directory holds the
    # build's own bookkeeping too (`build.ninja`, the caches, the install
    # scripts), and a rule that swept a directory captured all of it.
    # The same question for the BUILD, asked of the DIRECTORIES the units'
    # own include flags name: a file in one of those that the build does not
    # produce is a configure-time artifact a replay has no edge for (see the
    # docstring).  Only files a compiler INCLUDES BY NAME — a header or an
    # include file — because that is what makes them read at all: the
    # directory also holds the build's own bookkeeping (`build.ninja`, the
    # caches, the install scripts) and a FORTRAN module (which the compiler
    # writes, so it is produced and the filter below drops it anyway).  Only
    # the directory itself, not its subdirectories: a build that reaches
    # into one names it by its own flag.
    for d in include_dirs:
        # Only a TREE-spelled directory: one under the corpus is answered by
        # step 3 of the role rule, which is what the extracted `-I` operands
        # already decided.
        if not str(d).startswith(TREE):
            continue
        cand = Path(expand_tree(str(d), tree))
        if not str(cand).startswith(str(tree) + os.sep) or not cand.is_dir():
            continue
        for walk_root, dirs, names in os.walk(cand):
            w = Path(walk_root)
            dirs[:] = [n for n in sorted(dirs) if n not in _BUILD_SUBTREES]
            for n in sorted(names):
                src = w / n
                if src.suffix not in _INCLUDE_EXTS or str(src) in produced:
                    continue
                if not src.is_file():
                    continue
                _add(src, src.relative_to(tree).as_posix())
    # The same question for the TESTS, asked of the one directory a test
    # registration states it works in.  Everything a test reads by a RELATIVE
    # path resolves against its working directory — a project's test data
    # sits beside the executable that reads it — so a file in that directory,
    # or under one of its subdirectories, that the build does not produce is
    # a configure-time artifact a replay has no edge for.  Nothing else in
    # the recording names it: measured on a corpus whose suite reads
    # ``<cwd>/inputs/*``, the 21 files are named by no command and no
    # property, only by the sources of the tests themselves.
    #
    # A directory the BUILD SYSTEM OWNS — one holding its own bookkeeping —
    # contributes none of its own files, and the build system's own
    # subdirectories are never entered.  That is what keeps this to the
    # project's artifacts: without it the sweep is a copy of the build tree.
    # Measured: the build directory's own ``CTestTestfile.cmake``, the
    # caches and the per-run test OUTPUTS (the result files a suite writes
    # beside itself) came to 21 MB on one corpus; with the build's own
    # directories left out, 0.8 MB — the four ``configure_file`` headers its
    # tests actually read.
    #
    # So is a directory a registration FILLS FROM THE CORPUS: the input is
    # the checkout the consumer already has and the registration that copies
    # it is replayed, so carrying the result would put a copy of the corpus
    # inside the protocol.  Nothing else is left out — a directory the build
    # itself fills (an install prefix) is carried, because a replayed build's
    # own rules are the replay's and may export nothing at all.
    #
    # Only an OUT-OF-SOURCE build has this question, for the reason the
    # caller gives the include directories the same answer: an in-source
    # build's working directory IS the corpus, so sweeping it would embed
    # the corpus inside the protocol.
    if str(build) != str(tree):
        from_corpus = (
            set() if pre_test_files is not None
            else _dirs_the_tests_fill_from_the_corpus(tests, tree)
        )
        for d in _test_working_dirs(tests, tree):
            if corpus_abs is not None:
                for entry in sorted(d.iterdir()):
                    if entry.is_symlink():
                        if (pre_test_files is not None
                                and entry.resolve() not in pre_test_files):
                            continue
                        target = entry.resolve()
                        if target == corpus_abs or str(target).startswith(
                                str(corpus_abs) + os.sep):
                            rel = entry.relative_to(tree).as_posix()
                            seen.setdefault(rel, {
                                'path': rel,
                                'symlink': escape_roots(
                                    str(target), [(corpus_abs, CORPUS)]),
                            })
            for src in _files_nothing_else_accounts_for(d, produced,
                                                        from_corpus):
                _add(src, src.relative_to(tree).as_posix(),
                     allow_binary_copy=(pre_test_files is not None))
            if pre_test_files is not None:
                for entry in sorted(d.iterdir()):
                    if (entry.is_dir() and not entry.is_symlink()
                            and entry.name not in _BUILD_SUBTREES
                            and entry.resolve() in pre_test_files
                            and not _holds_build_bookkeeping(entry)
                            and entry not in from_corpus):
                        rel = entry.relative_to(tree).as_posix()
                        if not any(k == rel or k.startswith(rel + '/')
                                   for k in seen):
                            seen[rel] = {'path': rel, 'mkdir': True}
            if corpus_abs is not None and _holds_build_bookkeeping(d):
                for entry in sorted(d.iterdir()):
                    if entry.is_file() and entry.name not in _BUILD_BOOKKEEPING \
                            and str(entry) not in produced:
                        rel = entry.relative_to(tree).as_posix()
                        if rel not in seen:
                            copy_src = _match_corpus_copy(entry)
                            if copy_src is not None:
                                seen[rel] = {'path': rel, 'copy_from': copy_src}
    if (pre_test_files is not None and corpus_abs is not None
            and str(build) != str(tree) and build.is_dir()):
        for walk_root, dirs, names in os.walk(build):
            w = Path(walk_root)
            dirs[:] = [n for n in sorted(dirs)
                       if n != '.git' and n not in _BUILD_SUBTREES]
            for n in sorted(names):
                entry = w / n
                if not entry.is_symlink() or entry.resolve() not in pre_test_files:
                    continue
                target = entry.resolve()
                if target == corpus_abs or str(target).startswith(
                        str(corpus_abs) + os.sep):
                    rel = entry.relative_to(tree).as_posix()
                    seen.setdefault(rel, {
                        'path': rel,
                        'symlink': escape_roots(
                            str(target), [(corpus_abs, CORPUS)]),
                    })
    if (pre_test_files is not None and corpus_abs is not None
            and str(build) != str(tree)):
        for pd in (product_dirs or ()):
            pd_res = Path(pd).resolve()
            if (pd_res != build
                    and not str(pd_res).startswith(str(build) + os.sep)):
                continue
            if not pd_res.is_dir():
                continue
            for entry in sorted(pd_res.iterdir()):
                if (entry.is_file() and not entry.is_symlink()
                        and entry.name not in _BUILD_BOOKKEEPING
                        and str(entry) not in produced
                        and entry.resolve() in pre_test_files):
                    rel = entry.relative_to(tree).as_posix()
                    if rel not in seen:
                        copy_src = _match_corpus_copy(entry)
                        if copy_src is not None:
                            seen[rel] = {'path': rel, 'copy_from': copy_src}
    return [seen[k] for k in sorted(seen)]


#: The extensions a compiler reads BY NAME inside another file — a C header
#: and a Fortran include.  A file one of these names is a text artifact the
#: build READ rather than made, which is the whole question.
_INCLUDE_EXTS = frozenset({'.h', '.hpp', '.hh', '.inc', '.fh', '.H'})
_BUILD_ARTIFACT_EXTS = frozenset({
    '.gcda', '.gcno', '.o', '.obj', '.a', '.so', '.dylib', '.dll',
    '.mod', '.smod',
})

#: What a build system writes into ITS OWN directories: the caches and
#: manifests it regenerates, and the names of the subtrees it keeps them in.
#: A directory holding one of these is the build's workspace rather than the
#: project's, so what it holds is either the build's own bookkeeping or a
#: build product — neither of which a replay has to be handed.  Build-system
#: facts, not project facts: every one of them is a file the tool below
#: already names when it decides which backend a directory is.
_BUILD_BOOKKEEPING = frozenset({
    'CMakeCache.txt', 'build.ninja', 'rules.ninja', 'cmake_install.cmake',
    'CTestTestfile.cmake', 'CTestCustom.cmake', '.ninja_log', '.ninja_deps',
    'cmake.check_cache', 'Makefile', 'CMakeConfigureLog.yaml',
    'InstallScripts.json',
})
_BUILD_SUBTREES = frozenset({'CMakeFiles', 'CMakeScratch', 'Testing'})


def _test_working_dirs(tests: list[dict], tree: Path) -> list[Path]:
    """The directories the registrations RUN in, deduplicated, in the tree.

    The one directory a test states it reads relative to.  A registration
    that names none has no such directory — CTest runs it in the build
    directory, which is the build's own and answers nothing — and a
    working directory outside the tree is the corpus's, which step 3 of the
    role rule already sent to ``${CORPUS}``.
    """
    out: list[Path] = []
    for t in tests:
        where = t.get('working_directory')
        if not where or not str(where).startswith(TREE):
            continue
        d = Path(expand_tree(str(where), tree))
        if not str(d).startswith(str(tree) + os.sep) or not d.is_dir():
            continue
        if d not in out:
            out.append(d)
    return out


def _dirs_the_tests_fill_from_the_corpus(tests: list[dict],
                                         tree: Path) -> set[Path]:
    """The directories a test command fills FROM the corpus.

    A command whose argv names a path under the corpus is one whose input is
    the checkout the consumer already has.  It is replayed verbatim, so
    whatever it makes out of that input is made again — and carrying the
    result would embed a copy of the corpus in the protocol, which is the one
    thing a support file must not be.  Measured: a fixture that copies the
    corpus's own test data into the build tree, 19 files — one of them
    6.8 MB, whose bracket argument alone cost a replay 342.2 s of configure.

    The directory such a command NAMES is what it fills, so it is the one to
    leave out.  A directory a command names with NO corpus path among its
    inputs is not one of these: an install prefix's content comes from the
    build's own export rules, which a replayed build does not have.  Measured:
    a corpus whose replayed install step exported nothing, and whose every
    find-package registration then had no package to find.

    A directory named only as a FLAG's value (``-S``, ``-B``, a ``-D``
    definition) is not one of these: the flag is what says whether the
    command reads it or makes it, and a ``-S<dir>`` is a directory the
    command has to FIND — which is exactly the case the sweep is for.
    """
    out: set[Path] = set()
    for t in tests:
        argv = [a for a in (t.get('command') or ()) if isinstance(a, str)]
        if not any(a.startswith(CORPUS) for a in argv):
            continue
        for arg in argv:
            if arg.startswith('-') or not arg.startswith(TREE):
                continue
            d = Path(expand_tree(arg, tree))
            if d.is_dir():
                out.add(d)
    return out


def _files_nothing_else_accounts_for(d: Path, produced: set[str],
                                     from_corpus: set[Path]) -> list[Path]:
    """Every file under *d* that nothing else accounts for.

    Nothing the build PRODUCES, and nothing a registration FILLS FROM THE
    CORPUS (*from_corpus*): that directory is a copy of what the consumer
    already has, remade by the registration the replay runs, so carrying it
    would embed the corpus in the protocol.

    A file the build's own directories hold is skipped WITH its directory:
    the build system owns that subtree and everything the project put there
    at configure time is reachable from elsewhere in it, so descending into
    one only reaches the build's own intermediates.  The directory *d*
    itself is not skipped when it is the build's — only its own files are —
    because a project's test data is routinely placed in a SUBdirectory of
    the build system's binary directory (measured: ``<cwd>/inputs``, in a
    binary directory holding ``CTestTestfile.cmake``).
    """
    out: list[Path] = []
    if d in from_corpus:
        return out
    for root, dirs, names in os.walk(d):
        where = Path(root)
        dirs[:] = [n for n in dirs
                   if n not in _BUILD_SUBTREES
                   and (where / n) not in from_corpus]
        if where != d and _holds_build_bookkeeping(where):
            dirs[:] = []
            continue
        if _holds_build_bookkeeping(where):
            names = []
        for n in sorted(names):
            src = where / n
            if n in _BUILD_BOOKKEEPING or str(src) in produced:
                continue
            if src.is_file():
                out.append(src)
    return out


def _holds_build_bookkeeping(d: Path) -> bool:
    """Whether *d* is one of the build system's own directories."""
    try:
        return any((d / n).exists()
                   for n in _BUILD_BOOKKEEPING | _BUILD_SUBTREES)
    except OSError:
        return False


#: The flags that NAME a dependency file a compiler scan wrote: CMake's own
#: Fortran scan (`--dep=`) and the C/C++ preprocessor's (`-MF`).
_DEP_FLAGS = ('--dep=', '-MF')


def extract_protocol(build_dir: Path | str, *,
                     tree_root: Path | str | None = None,
                     comment: str = '',
                     work_root: Path | str | None = None,
                     verify: bool = True,
                     project_root: Path | str | None = None,
                     corpus_folder: Path | str | None = None,
                     prepare: 'list[dict] | None' = None,
                     cfg: dict | None = None,
                     pre_test_files: 'set[Path] | None' = None) -> Protocol:
    """Read a whole protocol out of *build_dir* and PROVE it, whoever built it.

    The proof is not optional and it is not a separate step a caller can
    forget: a protocol that has not been rebuilt from is not a product, so
    this REFUSES to return one.  `problems()` empty means the file is well
    formed, which says nothing about whether the build it describes can be
    run — and the failures that matter here are exactly the ones that are
    well formed and unrunnable.

    *work_root* is where the proof's scratch trees go; it defaults to a
    sibling of the build tree.  *verify=False* skips the proof and exists
    only for iterating on the extractor itself, never for handing a protocol
    to anything.

    The backend is DECIDED here rather than passed in, and decided from the
    TREE rather than from a flag: a tree holding ``build.ninja`` or
    ``CMakeCache.txt`` is a ninja build, a tree holding Makefiles is a make
    build, and a tree holding neither is refused with that said plainly.
    A flag would move the question to the caller, and every caller that
    guessed wrong would get an error naming the tool it did not use — which
    is exactly how this used to fail for a make project.

    *tree_root* is what :data:`alcorpora.private_protocol.TREE` will mean — the
    tree the sources live in, which is what makes the result movable.  It
    defaults to what each backend's own layout implies.

    *prepare* is the corpus's declared one-time infrastructure that the tree
    cannot state (a portability patch).  Submodules are NOT here: fetching
    them belongs to fetching the checkout, which has already happened.

    *cfg* supplies the two DECLARATIONS the `build` section carries and no
    recorded command does: the policy flags applied to every unit and the
    optimization level the converted code is built at.  They are passed in
    rather than re-derived because they are corpus policy, and a protocol
    that dropped them would build without them silently.
    """
    build = Path(build_dir).resolve()
    proto = _read_and_fill(build, tree_root, comment, project_root,
                           corpus_folder, cfg=cfg, prepare=prepare,
                           pre_test_files=pre_test_files)
    if not verify:
        return proto
    _prove(proto, build, tree_root, work_root, project_root=project_root,
           corpus_folder=corpus_folder)
    return proto


def _read_and_fill(build: Path, tree_root: Path | str | None, comment: str,
                   project_root: Path | str | None,
                   corpus_folder: Path | str | None, *,
                   cfg: dict | None = None,
                   prepare: 'list[dict] | None' = None,
                   pre_test_files: 'set[Path] | None' = None) -> Protocol:
    """``_read`` plus the two sections no compile database can carry.

    ONE implementation, because there are two entry points into the
    extractor (:func:`extract_protocol`, which returns the artifact, and
    :func:`extract_and_prove`, which returns it with the evidence) and they
    drifted: the second filled these sections and the first did not, so
    every protocol the FLOW produced was missing them.  Measured: a replay
    of such a protocol died with ``Cannot open module file
    '.../build/include/testdrive.mod0' for writing`` — the `-J` directory a
    unit writes its `.mod` into was named on the command and therefore never
    recorded, and the generator creates only the directories the `build`
    section declares.  It surfaced only once the replay's tree stopped being
    a copy of the capture tree, which already held the directory.

    ``capture`` records where this came from, as observed.  `${TREE}` is the
    BUILD tree (see :func:`infer_tree_root`), and whether the build ran IN
    the source tree or beside it changes where every generated source lands —
    so a consumer must not re-derive it, and a caller must not override it
    with a guess (a `--tree-root` one level off silently re-roots thousands
    of generated sources).  The skill fills `capture`; the flow reads it.
    """
    proto = _read(build, tree_root, comment, project_root, corpus_folder,
                  pre_test_files=pre_test_files)
    tree = Path(tree_root).resolve() if tree_root else infer_tree_root(build)
    proto.capture = {
        'tree': str(tree),
        'layout': 'in_source' if tree == build else 'out_of_source',
    }
    # The two facts a compile database cannot carry, filled HERE rather than
    # in the ninja reader: both are properties of the protocol, not of the
    # backend that happened to produce it, so a make tree gets them too.
    proto.build = capture_build(proto, tree, cfg=cfg)
    proto.prepare = capture_prepare(declared=prepare)
    return proto


def _read(build: Path, tree_root: Path | str | None,
          comment: str,
          project_root: Path | str | None = None,
          corpus_folder: Path | str | None = None, *,
          pre_test_files: 'set[Path] | None' = None) -> Protocol:
    """The protocol, from whichever way this tree can be read.

    Two shapes are read here and they are the same shape: ASK THE BUILD
    SYSTEM what it would run.  A ninja tree answers through its own
    sub-tools; a tree whose build is a Makefile answers through `make -Bn`.
    Neither is "a backend" in the sense of a plugin written in advance --
    both are the one question, asked of whichever tool the tree offers.
    """
    if _is_ninja_tree(build):
        return _read_ninja(build, tree_root, comment, project_root,
                           corpus_folder, pre_test_files=pre_test_files)
    from .make_extract import extract_make_protocol, make_directories
    if make_directories(build):
        try:
            return extract_make_protocol(
                build, tree_root=tree_root or build, comment=comment,
                project_root=project_root, corpus_folder=corpus_folder)
        except ExtractionError as exc:
            # The backend CLAIMED the tree (it holds a Makefile) and then could
            # not read it.  When the tree is a generated Makefile from another
            # build system, the useful sentence is the one naming that system —
            # measured: CMake's "Unix Makefiles" generator writes a Makefile
            # whose link step is a `cmake -E cmake_link_script` call, so the
            # backend sees wrapper commands and reports "no archive, no
            # executable", which reads like a broken project.
            if (build / 'CMakeCache.txt').is_file():
                raise ExtractionError(
                    f'{build} holds a Makefile that turns out to be generated '
                    f'by another build system, not a hand-written one.  '
                    f'{_what_the_tree_is(build)}  The build system behind it '
                    f'is the authority: ask it for the commands rather than '
                    f'reading the generated Makefile — but note this tool has '
                    f'no backend for that generator, so this is a TOOL gap, '
                    f'not a project problem.\n(underlying: {exc})') from exc
            raise
    raise ExtractionError(
        f'{build} does not answer "what would you run?" in any way this '
        f'knows.  {_what_the_tree_is(build)} Ask the project how it is built, '
        f'build it, and keep the tree it left behind.  Do NOT infer compile '
        f'commands by reading the sources: a guessed protocol is one whose '
        f'flags are almost right, which is the most expensive kind of wrong.')


def _what_the_tree_is(build: Path) -> str:
    """A sentence naming the closest thing this tree DOES look like.

    A bare "I do not know this tree" sends the reader to the project's build
    system, when the useful answer is often that the tree is a known KIND the
    tool has no backend for — measured: CMake's "Unix Makefiles" generator
    writes a `CMakeCache.txt` and no `build.ninja`, and saying so is the
    difference between "add a backend" and "your build is broken".
    """
    cache = build / 'CMakeCache.txt'
    if cache.is_file():
        gen = ''
        try:
            for line in cache.read_text(errors='replace').splitlines():
                if line.startswith('CMAKE_GENERATOR:INTERNAL='):
                    gen = line.split('=', 1)[1].strip()
                    break
        except OSError:
            pass
        if gen == 'Ninja':
            return ('It holds a CMakeCache.txt for the Ninja generator but no '
                    'build.ninja, so the build was not run where it was '
                    'configured.')
        if gen:
            return (f'It holds a CMakeCache.txt for the {gen!r} generator, '
                    f'which produces no build.ninja, and no backend here '
                    f'reads that.')
        return ('It holds a CMakeCache.txt but no build.ninja, so it is a '
                'CMake build whose generator produces no build.ninja; no '
                'backend here reads that.')
    if (build / 'Makefile').is_file():
        return 'It holds a Makefile this backend cannot turn into commands.'
    return 'It holds no build.ninja and no Makefile in it or one level down.'


def _read_ninja(build: Path, tree_root: Path | str | None,
                comment: str,
                project_root: Path | str | None = None,
                corpus_folder: Path | str | None = None, *,
                pre_test_files: 'set[Path] | None' = None) -> Protocol:
    """The protocol of a ninja or CMake build tree."""
    root = (Path(tree_root).resolve() if tree_root
            else infer_tree_root(build))
    tc = Toolchain(build=build, root=root)
    # What `${CORPUS}` will denote: the corpus's own FOLDER, the one the
    # protocol is written beside.  It is NOT the checkout -- a corpus's
    # validation data may sit BESIDE the checkout (MYSTRAN's
    # `MYSTRAN_Validation/`), and a plan naming it must travel too.  The
    # checkout (`project_root`) is still needed for `.gitmodules`/`own_roots`;
    # when no folder is given the checkout stands in, which is the common
    # single-directory case.
    anchor = corpus_folder if corpus_folder is not None else project_root
    if anchor is not None:
        tc.corpus_root = Path(anchor).resolve()
    # The SECOND tree, when the build has one.  A build spans two trees
    # whenever the corpus's sources live outside the build tree, and each
    # file's identity must be measured from its own: measuring LAPACK's
    # sources from `build_lapack/` drops every one of them to its basename,
    # and the 23 names TESTING/EIG and TESTING/LIN share collapse into 23
    # units.  Asked of the build — the sources it names ARE the answer — so
    # nothing declares it and nothing can drift from it.
    tc.roots = _stem_roots(tc)
    # What the build PRODUCES must be known BEFORE anything is spelled: a
    # path's meaning decides its spelling, and the speller asks `produced`.
    #
    # This set therefore cannot be built FROM `_generated`, which is itself a
    # client of the speller — measured on the real LAPACK tree, that circular
    # ordering emitted all 3489 generated sources and all 65 products as
    # ABSOLUTE paths under the capture tree.  A replay from such a protocol
    # writes 3489 files into the project it was supposed to be proving
    # something about, which is the one thing a self-check must never do.
    #
    # Both sides come from the build's own edge list instead: `_edges` gives
    # every output of every rule (objects, intermediates, generated sources,
    # link targets), and the generated SOURCES are the edges whose rule is
    # the build system's hand-written-generator rule.
    produced: set[str] = {str(k) for k in _edges(tc, _raw_entries(tc))}
    for path, rule in tc.targets():
        # By RULE FAMILY, not by "ends in .o": the set has to hold every
        # path this build WRITES, and the ones that are easy to forget are
        # the very ones a replay must not aim at the capture tree — the
        # generated sources and the link products.  (An `-o *.o` filter gave
        # the compile objects and silently nothing else: measured, all 3489
        # generated sources and all 65 products came out absolute.)
        if (rule == 'CUSTOM_COMMAND'
                and Path(path).suffix in (SOURCE_EXTS | _INCLUDE_EXTS)):
            produced.add(str(tc.to_abs(path)))
        elif any(k in rule for k in (*_LINK_EXE, *_LINK_LIB)):
            produced.add(str(tc.to_abs(path)))
    # The files a compile WRITES that no edge declares: the dependency file
    # its scan drops beside the object (`-MF`, `--dep=`), which a replay's
    # compiler writes just the same.  They belong in this set for the same
    # reason the objects do — the set is what tells ``${TREE}`` from a
    # corpus file, and a file the build writes is the tree's, whether or not
    # the build system bothered to declare it as an output.
    produced |= _scratch_paths(tc)
    tc.produced = frozenset(produced)
    generated, configure_sources = _generated(tc)
    entries, by_object, obj_entry = _units(tc)
    proto = Protocol(
        compilation=entries,
        products=_products(tc, by_object, obj_entry),
        generated_inputs=generated,
        comment=comment or 'onboarded from ' + tc.in_tree_space(build),
    )
    # WHICH units are the corpus's own is a fact about the project, and the
    # project states it: the build's cache names every sub-project it pulled
    # in.  Recorded here so that every consumer reads ONE answer instead of
    # re-deriving one from a config field; see :func:`own_roots_for`.
    proto.own_roots = own_roots_for(proto, build, root, project_root)
    proto.tests = capture_tests(tc)
    # The DEPENDENCY files the units' own scans wrote, which is the
    # compiler's record of what each unit read (see
    # `capture_support_files`).
    include_dirs: list[str] = []
    if str(build) != str(root):
        # Only an OUT-OF-SOURCE build has this question.  An in-source one
        # has the build directory and the corpus at the same path, so every
        # include directory under it is the corpus's own and capturing its
        # headers would embed the corpus inside the protocol — measured: a
        # corpus whose own sources are its tree gave thousands of "support
        # files".  It is also the right answer rather than a shortcut: an
        # in-source replay builds in that same directory, where the
        # configure-time artifacts already are.
        for e in proto.compilation:
            for _flag, operand in _dir_operands(e.command_line()):
                if operand not in include_dirs:
                    include_dirs.append(operand)
    product_dirs = sorted({
        Path(expand_tree(p.output, root)).parent
        for p in proto.products if str(p.output).startswith(TREE)
    })
    proto.support_files = capture_support_files(
        proto.tests, build, root, include_dirs=include_dirs,
        produced=sorted(tc.produced), corpus_root=tc.corpus_root,
        pre_test_files=pre_test_files, product_dirs=product_dirs)
    existing_support = {s['path'] for s in proto.support_files}
    for cs in configure_sources:
        if cs['path'] not in existing_support:
            proto.support_files.append(cs)
            existing_support.add(cs['path'])
    # The install edges the build tree declares, which nothing else records:
    # a build puts a file where a later step looks for it either by LINKING
    # it (a product) or by INSTALLING it, and only the first is in the edge
    # list.  See `_installs`.
    proto.installs = _installs(tc, proto.support_files)
    return proto


def _scratch_paths(tc: Toolchain) -> set[str]:
    """Absolute paths a compile WRITES without any edge declaring them.

    The dependency file the compiler's scan drops beside an object.  Read
    off the raw records rather than the built entries, because this has to
    happen BEFORE anything is spelled — the spelling asks ``produced``.
    """
    out: set[str] = set()
    for e in _raw_entries(tc):
        directory = e.get('directory') or str(tc.build)
        for command in (e.get('command') or '',):
            for dep in _dep_file_operands(command, directory, tc.build):
                out.add(str(dep))
    return out


def _dep_file_operands(command: str, directory: str,
                       tree: Path) -> list[Path]:
    """Every dependency file *command* names, resolved against *directory*.

    The operand is spelled in the protocol's own space by the time it is
    read here, so ``${TREE}`` is expanded against *tree* before anything is
    looked at on disk — and a file the expansion does NOT find is still
    returned, because the caller wants to ask what it lists.
    """
    try:
        argv = shlex.split(command)
    except ValueError:
        return []
    out: list[Path] = []
    # The DIRECTORY too: by the time this reads a command, the command and
    # the directory it runs in are both in the protocol's spelling, so a
    # relative operand resolves against the EXPANDED directory, not against
    # a literal `${TREE}/build`.
    base = Path(expand_tree(str(directory), tree))
    for i, tok in enumerate(argv):
        for flag in _DEP_FLAGS:
            if flag.endswith('=') and tok.startswith(flag):
                value = tok[len(flag):]
            elif tok == flag and i + 1 < len(argv):
                value = argv[i + 1]
            else:
                continue
            p = Path(expand_tree(value, tree))
            out.append(p if p.is_absolute() else base / p)
    return out


def extract_and_prove(build_dir: Path | str, *,
                      tree_root: Path | str | None = None,
                      comment: str = '',
                      work_root: Path | str | None = None,
                      jobs: int = 8,
                      project_root: Path | str | None = None,
                      corpus_folder: Path | str | None = None,
                      pre_test_files: 'set[Path] | None' = None,
                      ) -> tuple[Protocol, 'CheckReport']:
    """Extract, prove, and hand back BOTH the protocol and the evidence.

    :func:`extract_protocol` is this with the report thrown away; it exists
    for a caller that only wants the artifact and the refusal.  A caller that
    has to SHOW someone the proof — which the onboarding skill does, because
    a protocol nobody has seen rebuilt is a protocol nobody should trust —
    needs the report itself.

    Both go through :func:`_read_and_fill`, so the artifact is the SAME
    object whichever door it came through.  They did not, once: this one
    returned the protocol WITHOUT the `build`/`capture` sections, and every
    protocol the flow produced was missing the directories a replay has to
    create (see :func:`_read_and_fill`).
    """
    build = Path(build_dir).resolve()
    proto = _read_and_fill(build, tree_root, comment, project_root,
                           corpus_folder, pre_test_files=pre_test_files)
    work = (Path(work_root).resolve() if work_root
            else build.parent / '.selfcheck')
    report = _prove(proto, build, tree_root, work,
                    project_root=project_root, corpus_folder=corpus_folder,
                    jobs=jobs)
    return proto, report


def _prove(proto: Protocol, build: Path, tree_root: Path | str | None,
           work_root: Path | str | None, *,
           project_root: Path | str | None = None,
           corpus_folder: Path | str | None = None,
           jobs: int = 8) -> 'CheckReport':
    """Rebuild from *proto* and refuse it if the rebuild does not match.

    Refusing is the whole point.  A protocol is what every later build is
    generated from, so a wrong one is not a wrong answer — it is a wrong
    answer multiplied by every build that follows, each failing somewhere
    that names the project rather than the protocol.
    """
    from .selfcheck import self_check
    # The SAME answer the extraction used, from the same function.  A
    # different one here compares the replay against the wrong tree, and the
    # failure reads as "the protocol does not rebuild the project" when the
    # build was fine.  `build.parent` was that wrong answer for an
    # out-of-source CMake build whose tree root is the build directory
    # itself: it pointed at the enclosing directory, where the products are
    # NOT.
    root = (Path(tree_root).resolve() if tree_root
            else infer_tree_root(Path(build)))
    work = (Path(work_root).resolve() if work_root
            else build.parent / '.selfcheck')
    report = self_check(proto, tree=root, reference_tree=root,
                        work_root=work, corpus=(corpus_folder
                                                if corpus_folder is not None
                                                else project_root),
                        jobs=jobs)
    if not report.ok:
        raise ExtractionError(
            f'the protocol was extracted but did NOT rebuild the project, '
            f'so it is not usable:\n{report.summary()}')
    return report


def infer_tree_root(build: Path) -> Path:
    """What ``${TREE}`` should denote for an out-of-source CMake build.

    Asked of the BUILD rather than left to the caller, because the caller has
    no way to know and a wrong answer is silent: a placeholder one level off
    names ``<root>/<root>/SRC/...``, and the extraction still reports
    thousands of units with no problems.

    The answer is the BUILD TREE, and the reason is what a build tree is
    for.  A project's sources lie where the project keeps them — often
    outside the build tree, sometimes in a separate checkout — and the
    protocol leaves those ABSOLUTE, because they do not move and a replay
    must read the very same files.  What the build tree holds, and what a
    replay has to make for itself, is what the build GENERATED: LAPACK's
    build tree contains 3,489 `_64` mirrors that exist nowhere else.

    So the placeholder names the build tree, and the entries that live there
    travel with the protocol; the entries that do not, do not.  In-source
    builds make no difference here — their sources are inside the build tree
    and are re-rooted, which is correct for them because a replay of an
    in-source project is expected to be one.

    WHEN THE BUILD HAS NO SOURCES OF ITS OWN, the answer moves UP.  MYSTRAN
    is built as ``<tree>/_build`` while every source it compiles lives in
    ``<tree>/src_overlay``; rooted at ``_build`` the sources are all OUTSIDE
    the tree, so their identity falls back to the basename and the
    submodules collide on names as ordinary as ``memory.c``, ``mmd.c`` and
    ``util.c``.  Measured: 10 stems, 3349 units instead of 3339.  A tree
    whose only source below it is a generated file names a subtree, not a
    tree, and the answer is the directory above it.
    """
    build = Path(build).resolve()
    # Only a NINJA build can be asked this way — the collision test reads the
    # build's edge list through ninja's subtools.  A make tree is asked by its
    # own backend (see `make_extract`), and running ninja at it would be a
    # command that fails on a tree that is perfectly readable.
    if not _is_ninja_tree(build):
        return build
    # Ask the question the root actually answers: do the units keep a
    # DISTINCT identity below it?  A root one level too low puts the sources
    # outside, their identity falls back to the basename, and submodules
    # collide — so the test is the collisions themselves, not "are there
    # sources here".  (MYSTRAN's `_build` DOES hold sources: the `_64`
    # mirrors it generated.  A "has sources" test therefore says the root is
    # fine while 10 stems are being silently merged.)
    if not _stem_collisions(Toolchain(build=build, root=build)):
        return build
    parent = build.parent
    if parent != build and parent.is_dir():
        up = Toolchain(build=build, root=parent)
        if not _stem_collisions(up):
            return parent
    return build


def _is_ninja_tree(path: Path) -> bool:
    """Does *path* hold a NINJA build?  Asked of the tree, not of a flag.

    The test is `build.ninja` and NOTHING ELSE.  A `CMakeCache.txt` alone does
    not make a tree a ninja tree: CMake's "Unix Makefiles" generator writes a
    cache and no `build.ninja`, so a predicate that accepted the cache sent
    such a tree to the ninja backend — measured, the whole run died with
    ``ninja: loading 'build.ninja': No such file or directory``, which reads
    like a broken project instead of "this tree is a Makefiles-generator CMake
    build".  The cache is still read where it is actually needed (a CMake
    tree's own sub-project roots, in ``_read_ninja``); it just does not decide
    the backend.
    """
    return (path / 'build.ninja').is_file()


# ── the acceptance declaration ────────────────────────────────

#: The order the shapes are tried, most explicit first.  A build system's own
#: registry is the project's clearest statement, so it outranks a file the
#: corpus maintains by hand.
_CASE_LIST_NAMES = ('cases.txt', 'cases.files', 'testcases.txt')
_CASE_DIR_NAMES = ('verification', 'Verification', 'tests/cases')


def capture_verification(proto: Protocol, build: Path | str,
                         tree_root: Path | str,
                         project_root: Path | str | None = None,
                         declaration: Path | str | None = None,
                         facts: Path | str | dict | None = None,
                         corpus_folder: Path | str | None = None) -> dict:
    """How this project declares that a run of it was CORRECT.

    The build half of onboarding asks the build system what it would do; this
    asks the project how it says a run is right.  Three answers are known,
    and they are told apart by what the project HAS, never by its name:

    * **the build system registered tests** (``proto.tests`` is non-empty) —
      the most explicit declaration there is, and already captured.  A suite
      the build system runs is self-verifying: nothing to store.
    * **a case list** — records in a file, with an ``INCLUDE`` chain and
      per-record fields.  The record layout is READ FROM THE FILE rather than
      assumed: the project's own columns.
    * **one directory per case** — a fixed-named input inside each.  The
      whole directory is staged, because a case's supporting decks and its
      restart state sit beside it.

    A project that declares none of these is REFUSED.  An empty plan is not a
    neutral answer: every case it would fail to find is a case that cannot
    fail, so the refusal is the only honest outcome.

    *declaration* names the file where the corpus states its comparison
    rules — which lines are volatile, and how much numeric slack its physics
    allows.  It is passed IN rather than searched for, because guessing at it
    is how a capture reads another corpus's rules: in this repo those scripts
    live with the tool rather than beside the corpus, so a search rooted at
    the project finds nothing and the honest answer is the caller's.

    Returns the plan as JSON-ready data; :class:`alcorpora.verification_plan` is
    what reads it.
    """
    build = Path(build).resolve()
    root = Path(tree_root).resolve()
    proj = Path(project_root).resolve() if project_root else build.parent

    rules = _corpus_rules(declaration)
    if isinstance(facts, (str, Path)):
        facts = json.loads(Path(facts).read_text(encoding='utf-8'))
    if proto.tests:
        return _verification_from_registry(proto, build, root, rules,
                                           corpus_folder)
    found = _locate(proj, (_find_case_lists, _find_case_dirs))
    if found is not None:
        if found.is_dir():
            return _verification_from_case_dirs(proto, found, build, root,
                                                rules, proj, facts,
                                                corpus_folder)
        return _verification_from_case_list(proto, found, build, root,
                                            rules, facts, corpus_folder)
    raise ValueError(
        f'{proj} declares no way to verify a run: no registered tests, no '
        f'case list ({" / ".join(_CASE_LIST_NAMES)}), and no per-case '
        f'directory ({" / ".join(_CASE_DIR_NAMES)}).  An empty plan is not a '
        f'neutral answer — every case it fails to find is a case that cannot '
        f'fail — so this is refused rather than returned.')


def _tree_spelling(path: Path, root: Path) -> str:
    """*path* spelled against ``${TREE}`` when it is under it, else absolute.

    The protocol's own two spellings, for the protocol's own reason: a path
    under the tree travels with the capture; one outside it does not move.
    """
    path = Path(path).resolve()
    try:
        rel = path.relative_to(root)
    except ValueError:
        return str(path)
    return f'${{TREE}}/{rel}' if str(rel) != '.' else '${TREE}'


def _repl_spelling(operand: str, root: Path) -> str:
    """A directory operand, already lifted out of a recorded command.

    The operand has passed through ``in_tree_space_cmd``, so it is EITHER
    already a placeholder path (``${TREE}/...`` / ``${CORPUS}/...``) or a
    path outside every anchor.  The first kind is already in the protocol's
    own space and is kept verbatim: running it through ``Path().resolve()``
    would treat ``${CORPUS}`` as a literal directory, prepend the extraction
    cwd, and produce a path that is neither (measured: MYSTRAN/LAPACK
    ``-J`` operand yielding ``<cwd>/${CORPUS}/.../build/SRC``).  Only a
    plain path is re-spelled, and a plain path outside *root* stays absolute.
    """
    if operand.startswith('${'):
        return operand
    return _tree_spelling(Path(operand), root)


def _corpus_spelling(path: Path, corpus: Path) -> str:
    """*path* spelled against ``${CORPUS}`` when it is under it, else absolute.

    The same two spellings for the corpus anchor: a file the corpus SHIPS
    (a resource, a program config) travels with the checkout the protocol
    sits beside, so spelling it absolute would pin the plan to one machine
    for no gain.  Anything outside the corpus is not the corpus's to move and
    stays as it stands.
    """
    path = Path(path).resolve()
    try:
        rel = path.relative_to(Path(corpus).resolve())
    except ValueError:
        return str(path)
    return f'${{CORPUS}}/{rel}' if str(rel) != '.' else '${CORPUS}'


def _tree_or_corpus_spelling(path: Path, root: Path,
                             corpus: Path | None) -> str:
    """*path* spelled against ``${CORPUS}`` first, then ``${TREE}``, else absolute.

    The plan's own speller, for the plan's own reason: the paths a plan names
    structurally — a case directory, a deck root — are things the verification
    READS, and a read travels with the CORPUS that ships it rather than with
    the build tree that is remade.  So ``${CORPUS}`` is tried FIRST.

    The order is load-bearing and was wrong the other way round.  ``${TREE}``
    is what a build PRODUCES, and a replay is generated into an EMPTY tree
    holding nothing but what the protocol puts there; a shipped case
    directory spelled ``${TREE}/...`` then resolves to nothing, and the plan
    finds no cases to run.  It went unnoticed only because the self-check
    mirrored the capture tree first, which carried the corpus's case
    directories where the plan expected them — measured: the minimal samples
    (whose checkout IS the tree root, so every corpus path is under both
    anchors) and NASTRAN-95 (whose tree root is its checkout) both named
    their cases ``${TREE}/verification``.

    ``${TREE}`` remains the fallback, for a read the corpus does not ship —
    a case directory the build itself generates lives under the build tree
    and not under the checkout.
    """
    if corpus is not None:
        spelled = _corpus_spelling(path, corpus)
        if spelled.startswith('${CORPUS}'):
            return spelled
    return _tree_spelling(path, root)


def _rule_sections(rules: dict | None) -> list[str]:
    """The report's sections, as the corpus's own reader names them.

    Taken from the corpus's declaration rather than typed here: this module
    may not name a corpus's sections any more than it may name a corpus.
    """
    got = (rules or {}).get('sections')
    return list(got) if got else []


def _verification_from_registry(proto: Protocol, build: Path,
                                root: Path,
                                rules: dict | None = None,
                                corpus_folder: Path | None = None) -> dict:
    """A suite the build system runs: a tree, self-verifying, no golden."""
    # The width the corpus measured at, when it declared one.  It is a corpus
    # fact, not a harness constant: the drivers are CPU-bound, so a run at a
    # different width is a different measurement.  Bound into argv only when
    # declared — a plan that bound `{jobs}` without a value would measure
    # whatever the machine happens to have, and `problems()` refuses exactly
    # that.
    suite_jobs = int((rules or {}).get('suite_jobs') or 0)
    case_timeout = int((rules or {}).get('case_timeout_s') or 60)
    suite_exclude = str((rules or {}).get('suite_exclude') or '')
    argv = ['ctest']
    if suite_jobs:
        argv += ['-j', '{jobs}']
    if suite_exclude:
        argv += ['-E', suite_exclude]
    argv += ['-V', '--timeout', str(case_timeout)]
    run: dict = {'kind': 'suite', 'argv': argv, 'cwd': '{target}',
                 'exit_accept': [0], 'case_timeout_s': case_timeout}
    if suite_jobs:
        run['jobs'] = suite_jobs
    # The assertions this shape can honestly make, from what the project
    # DECLARED — never a fixed list.  A project whose suite prints its own
    # section table declares `section_pattern`; one whose runner is the build
    # system's own (`ctest`) prints the runner summary and nothing else.
    # Emitting the table assertion unconditionally was measured to FAIL a
    # plain ctest project: no section table exists, so the reader found
    # nothing and the verdict read "a report that could not be read".
    assertions: list[dict] = []
    if (rules or {}).get('section_pattern'):
        # The project's own table counts individual numerical CHECKS; the
        # runner summary counts whole TESTS.  Neither subsumes the other, so
        # both are read where both exist.  `require_min: {run: <floor>}` is
        # the project's own magnitude and the conjunct that makes the others
        # mean anything.
        assertions.append(
            {'kind': 'self_report', 'in': 'suite_stdout',
             'section_pattern': rules['section_pattern'],
             # The row that carries the section's TOTAL — the project's own
             # word.  Not enumerated in code: which label is the total, like
             # which sections exist, is the project's to say.
             'total_label': rules.get('total_label', ''),
             'require_min': {'run': 1},
             'require_zero': ['numerr', 'otherr']})
    # The runner's own summary, for any suite whose runner prints it.  This is
    # the build system's spelling (`ctest`), not a project's.
    assertions.append(
        {'kind': 'self_report', 'in': 'suite_stdout',
         'reader': {'pattern':
                    r'(?P<pct>[\d.]+)%\s+tests passed,\s+'
                    r'(?P<failed>\d+)\s+tests failed out of\s+'
                    r'(?P<total>\d+)'},
         'require_min': {'total': 1}, 'require_zero': ['failed']})
    cases: dict = {'kind': 'build_system_tests', 'tests': 'protocol.tests'}
    if suite_exclude:
        cases['exclude_pattern'] = suite_exclude
    return {
        'plan_version': 1,
        'target': {'kind': 'tree'},
        'cases': cases,
        'inputs': {},
        'staging': [],
        'run': run,
        'produced': ([{'name': 'TESTING/**/*.out', 'as': 'driver_logs'}]
                     if (rules or {}).get('section_pattern') else []),
        'golden': {'source': 'none', 'root': '{origin}', 'path': '',
                   'stamp': 'self_verifying.origin'},
        'assertions': assertions,
        'report': {'repeats': 1},
        'summary': {'require_zero': ['diff', 'crash', 'timeout'],
                    'require_min': {'pass': 1}},
        'provenance': ('the reference build itself reported a clean run; '
                       'there is no stored golden, so this judges stability '
                       'against the corpus\'s own self-check tables'),
        'comment': 'captured from '
                   + _tree_spelling(build, root),
    }


def _tiers(proj: Path) -> list[list[Path]]:
    """Where a project's acceptance declaration may live, in precedence order.

    Tier 0 is the project itself; tier 1 is the siblings that are ITS OWN.  A
    validation suite maintained as its own repository is a sibling, not a
    subdirectory — measured on MYSTRAN, whose decks live in
    ``MYSTRAN_Validation`` beside ``MYSTRAN`` — so a search rooted only at the
    project refuses a project that is in fact fully equipped.

    A sibling counts as this project's when it is NAMED AFTER IT, which is how
    such a suite is named in practice.  The association is not a detail:
    searching every sibling instead measured a NASTRAN plan built from
    MYSTRAN's case list, because the parent directory is shared by every
    corpus in this repo.  That is exactly the failure this mechanism exists to
    prevent, and it was reproduced by the code meant to prevent it.

    Tiers rather than one flat search because the project's own declaration
    must outrank a neighbour's, and ambiguity must be judged WITHIN a tier: a
    short-circuit per search root would take the alphabetically first of two
    equally valid candidates without saying so.
    """
    tiers = [[proj]]
    parent = proj.parent
    if parent == proj:
        return tiers
    stems = {proj.name, proj.name.replace('-', '_'), proj.name.replace('_', '-')}
    siblings = [s for s in sorted(parent.iterdir())
                if s != proj and s.is_dir()
                and any(s.name.startswith(stem) for stem in stems)]
    if siblings:
        tiers.append(siblings)
    return tiers


def _find_case_lists(root: Path) -> list[Path]:
    """Every case list *root* declares, in the project's own file names.

    Our own scratch is filtered out.  `.work` is where the proof and the run
    write, so an unfiltered `rglob` can find a copy of the project's
    declaration inside it and `_locate` — correctly — refuses as ambiguous.
    The refusal is right; the file that provoked it is ours, not the
    project's.
    """
    out: list[Path] = []
    for name in _CASE_LIST_NAMES:
        for cand in sorted(root.glob(f'**/{name}')):
            if cand.is_file() and cand not in out:
                out.append(cand)
    return _our_own_files(out)


def _find_case_dirs(root: Path) -> list[Path]:
    """Every directory under *root* shaped like one-subdirectory-per-case."""
    out: list[Path] = []
    for name in _CASE_DIR_NAMES:
        for cand in sorted(root.glob(f'**/{name}')):
            if cand.is_dir() and any(d.is_dir() for d in cand.iterdir()) \
                    and cand not in out:
                out.append(cand)
    return _our_own_files(out, dirs=True)


def _locate(proj: Path, finders) -> Path | None:
    """The one declaration the project means, or a refusal naming the many.

    Ambiguity is REFUSED rather than resolved by picking one: picking
    silently is how a corpus comes to be verified against another project's
    cases, and the failure then looks like a wrong answer instead of a wrong
    choice.
    """
    for tier in _tiers(proj):
        found: list[Path] = []
        for root in tier:
            for finder in finders:
                for cand in finder(root):
                    if cand not in found:
                        found.append(cand)
        if not found:
            continue
        if len(found) > 1:
            names = ', '.join(str(f) for f in found[:5])
            raise ValueError(
                f'ambiguous: {len(found)} acceptance declarations are '
                f'reachable from {proj} ({names}).  Which one is this '
                f"project's is not something to guess — picking silently "
                f"verifies the corpus against another project's cases and "
                f'the result reads as a wrong answer rather than a wrong '
                f'choice.')
        return found[0]
    return None


def _target_dirs(proto: Protocol) -> list[str]:
    """The directories a product corpus's binaries were BUILT into, as bindings.

    Taken from where the products' own commands wrote them, not assumed: a
    CMake project puts its executable under `<tree>/build`, a Makefile project
    where it linked.  `{tree}` is the binding for `${TREE}` — the RUN says
    which tree that is.
    """
    dirs: list[str] = []
    for p in proto.products:
        if p.kind != 'exe':
            continue
        d = str(Path(p.output).parent).replace('${TREE}', '{tree}')
        if d not in dirs:
            dirs.append(d)
    return dirs or ['{tree}/bin']


def _record_layout(sample: str) -> dict:
    """The record's own columns, read from a line of it.

    Read rather than assumed: ``MYSTRAN``'s list is ``type; deck; selector;
    operation; reference; tolerance`` and a corpus that gains a column must
    be a plan change, not a parser change.
    """
    fields = [f.strip() for f in sample.split(';')]
    n = len(fields)
    layout = {'sep': ';', 'comment': '#',
              'types': {'field': 0, 'accept': ['mys', 'msc', 'pth']},
              'deck': {'field': 1}, 'group_by': 'deck'}
    if n >= 3:
        layout['selector'] = {'field': 2}
    if n >= 4:
        layout['operation'] = {'field': 3}
    if n >= 5:
        layout['expected'] = {'field': 4}
    if n >= 6:
        layout['tolerance'] = {'field': 5}
    return layout


def _chain_records(cases_file: Path) -> list[str]:
    """Every record a case list declares, THROUGH its INCLUDE chain.

    Not the first record-looking line of the top-level file: a corpus whose
    list is a table of contents — which is what MYSTRAN's ``cases.txt`` is —
    has no records in it at all, only ``INCLUDE`` lines.  Reading a layout
    from that file yields one empty field and a plan with no columns, and the
    absence is silent: the fields simply are not there.
    """
    seen: set[Path] = set()
    out: list[str] = []

    def _walk(path: Path) -> None:
        if path in seen or not path.is_file():
            return
        seen.add(path)
        for raw in path.read_text(encoding='utf-8',
                                  errors='replace').splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if line.upper().startswith('INCLUDE'):
                parts = line.split()
                if len(parts) >= 2:
                    _walk(path.parent / parts[1])
                continue
            out.append(line)

    _walk(cases_file)
    return out


def _widest_record(cases_file: Path) -> str:
    """The record that shows the most columns — the corpus's real layout.

    Not the first record: a corpus's list mixes asserted and unasserted
    entries, and an unasserted one simply omits its trailing fields (MYSTRAN
    writes ``mys; deck;`` for a deck judged only by running).  The layout is
    the WIDEST shape the corpus uses; reading it off a narrow record would
    drop the per-quantity criteria for the whole corpus, which is exactly the
    information the plan exists to carry.
    """
    records = _chain_records(cases_file)
    if not records:
        return ''
    return max(records, key=lambda r: len(r.split(';')))



#: What a corpus's benchmark script calls its volatile-line list and its
#: tolerance.  Read by NAME because a name is what a module constant has; the
#: shapes below are the two the corpora actually use.
def _corpus_rules(declaration: Path | str | None) -> dict:
    """The corpus's own comparison rules, READ from the file that states them.

    Which lines are volatile cannot be inferred from the outputs: a date
    differs from a date, and at the corpus's own tolerance a one-day
    difference sits inside the numeric slack, so the comparison would call it
    a match.  So it is read from the corpus's own declaration — the place the
    corpus states it — exactly as ``capture_tests`` asks ``ctest`` rather
    than guessing at a registration.

    It is a file of VALUES, and that is the point.  The rules used to live
    inside the corpus's benchmark script, which this imported, so the corpus
    could not be onboarded without that script and the script could not be
    deleted while it was the only place the rules existed.  A declaration
    written as code is refused by name rather than executed: a mechanism
    that runs a corpus's Python to learn a number is the mechanism this
    replaces.

    A corpus that declares none gets none — the result is empty rather than
    filled in.  Inventing a pattern list would drop lines the corpus never
    said were volatile, which is a comparison that accepts a difference.
    """
    found: dict = {}
    if declaration is None:
        return found
    path = Path(declaration)
    if not path.is_file():
        return found
    text = path.read_text(encoding='utf-8')
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f'{path} is not a data declaration ({exc}).  A corpus states its '
            f'comparison rules as VALUES — a JSON object with a "comparison" '
            f'key — never as code for the capture to execute.') from exc
    spec = raw.get('comparison') or {}
    if isinstance(spec.get('drop'), list):
        found['drop'] = [str(p) for p in spec['drop']]
    # `keep` (a whitelist) and `mask` (in-line trimming) are the other two
    # shapes of "what not to compare", and they are read here for the same
    # reason `drop` is: they are the corpus's own statement, not something to
    # infer from its output.  `mask` is the one that matters for a line that
    # mixes a judged value with a run-dependent one — dropping such a line
    # stops comparing the judged value too, which is a comparison that
    # accepts a difference.
    if isinstance(spec.get('keep'), list):
        found['keep'] = [str(p) for p in spec['keep']]
    if isinstance(spec.get('mask'), list):
        pairs: list = []
        for m in spec['mask']:
            if isinstance(m, (list, tuple)) and len(m) == 2:
                pairs.append([str(m[0]), '' if m[1] is None else str(m[1])])
        if pairs:
            found['mask'] = pairs
    for key in ('rtol', 'atol'):
        if isinstance(spec.get(key), (int, float)):
            found[key] = float(spec[key])
    if spec.get('section_pattern'):
        found['section_pattern'] = str(spec['section_pattern'])
    if spec.get('total_label'):
        found['total_label'] = str(spec['total_label'])
    # The width a suite is measured at, read from the declaration's TOP level
    # rather than under ``comparison``: it is a measurement parameter, not a
    # way of comparing two runs.  It must be captured here or the capture's
    # own reader (`_verification_from_registry`) sees it as 0 — the width was
    # once declared and silently read as absent, so the suite ran at a width
    # nobody chose.
    if isinstance(raw.get('suite_jobs'), int) and not isinstance(
            raw['suite_jobs'], bool):
        found['suite_jobs'] = int(raw['suite_jobs'])
    if (isinstance(raw.get('case_timeout_s'), int)
            and not isinstance(raw['case_timeout_s'], bool)
            and raw['case_timeout_s'] > 0):
        found['case_timeout_s'] = int(raw['case_timeout_s'])
    if isinstance(raw.get('suite_exclude'), str) and raw['suite_exclude']:
        found['suite_exclude'] = raw['suite_exclude']
    return found


def _lockstep_rules(rules: dict | None) -> dict:
    """A ``text_lockstep`` assertion's parameters, as the corpus declares them."""
    rules = rules or {}
    out = {'drop': rules.get('drop', []),
           'rtol': rules.get('rtol', 0.05),
           'atol': rules.get('atol', 0.5)}
    # Only carry the modes the corpus DECLARED.  An absent `keep`/`mask` must
    # stay absent rather than become an empty list: the plan schema refuses a
    # key the mechanism does not read, and an empty list would be noise the
    # reader has to reason about.  A declared one travels.
    if rules.get('keep'):
        out['keep'] = list(rules['keep'])
    if rules.get('mask'):
        out['mask'] = [list(p) for p in rules['mask']]
    return out


def _deck_root(cases_file: Path, decks: list[str]) -> Path:
    """The directory the case list's deck paths are relative to.

    NOT necessarily the directory the list itself is in: measured on MYSTRAN,
    ``cases.txt`` sits in ``MYSTRAN_Validation/`` and the decks it names live
    in ``MYSTRAN_Validation/decks/``, so a plan that resolved them against the
    list's own directory looked for 485 files that are not there.

    Derived from the tree rather than assumed, and rather than read from the
    corpus's Python: the answer is whichever directory actually holds the
    decks, which is a fact about the project.
    """
    base = cases_file.parent
    if not decks:
        return base
    best, best_n = base, 0
    for cand in [base] + sorted(d for d in base.iterdir() if d.is_dir()):
        n = sum(1 for rel in decks[:40] if (cand / rel).is_file())
        if n > best_n:
            best, best_n = cand, n
    return best


def _verification_from_case_list(proto: Protocol, cases_file: Path,
                                 build: Path, root: Path,
                                 rules: dict | None = None,
                                 facts: dict | None = None,
                                 corpus_folder: Path | None = None) -> dict:
    """A case list: per-deck runs, each judged against the reference's output.

    The paths MIRROR the deck's own relative path, which is what the corpus
    does (``out_rel = deck_rel.with_suffix('.out')``): a deck named
    ``Benchmark/bar_01.DAT`` produces ``Benchmark/bar_01.out``.  Measured
    without that: a plan looking for ``<stem>.out`` found none of the
    reference's 973 golden files, because they keep the deck's subdirectory.
    """
    sample = _widest_record(cases_file)
    decks = _case_decks(cases_file, sample)
    proj_root = cases_file.parent
    decks_root = _deck_root(cases_file, decks)
    # What the program WRITES, as the project states it on disk, rather than
    # the deck's own suffix.  A corpus that compares a run against STORED
    # reference output keeps those references named by the deck's stem — so
    # the tree itself says what the report's name is.
    observed = _observed_output_suffix(cases_file, decks, decks_root)
    product = ''
    for p in proto.products:
        if p.kind == 'exe':
            product = Path(p.output).name
            break
    return {
        'plan_version': 1,
        'target': {'kind': 'product', 'product': product,
                   'dirs': _target_dirs(proto)},
        'cases': {'kind': 'case_list',
                  'root': _tree_or_corpus_spelling(proj_root, root,
                                                   corpus_folder),
                  'deck_root': _tree_or_corpus_spelling(decks_root, root,
                                                        corpus_folder),
                  'files': [cases_file.name],
                  'include': {'directive': 'INCLUDE', 'resolve': 'relative'},
                  'record': _record_layout(sample)},
        'inputs': {'from': 'input_only'},
        'staging': [],
        'run': {'kind': 'process',
                'argv': ['{target}', '{input.name}'], 'cwd': '{work}',
                'exit_accept': [0], 'case_timeout_s': 60},
        # The artifact keeps the deck's relative path, and is named what the
        # program actually WRITES.  The golden is named what the reference
        # harness SAVED, which is a different suffix on this corpus: a plan
        # that assumed the two agree found no artifact and reported "no
        # output" for all 485 cases.
        'produced': [{'name': _artifact_spelling(facts, observed), 'as': 'out'}],
        'golden': {'source': 'reference_run', 'root': '{origin}',
                   'path': _golden_spelling(facts, observed)},
        'assertions': _case_list_assertions(facts, rules),
        'report': {'repeats': 1},
        'summary': {'require_zero': ['diff', 'crash', 'timeout'],
                    'require_min': {'pass': 1}},
        'provenance': ('the golden is the reference build run through this '
                       'same plan, so an agreement proves stability; the '
                       'corpus also ships per-quantity criteria, which are '
                       'declared in cases.record and are its only external '
                       'truth'),
        'comment': 'captured from '
                   + _tree_or_corpus_spelling(cases_file, root, corpus_folder),
    }


def _case_list_assertions(facts: dict | None, rules: dict | None) -> list:
    """How a case-list corpus's output is judged.

    A corpus whose output is TABLES is judged by its column model: which
    token positions of each table are physical quantities.  A corpus with no
    such model is judged line by line.  The model is the corpus's own — it is
    read from the declaration, never inferred from the output, because which
    column is DERIVED and which is physical is a fact about the physics.
    """
    model = (facts or {}).get('field_model')
    if model:
        return [
            {'kind': 'artifact', 'path': '{out}', 'exists': True},
            {'kind': 'field_assertion', 'produced': '{out}',
             'reference': '{golden}', 'model': model,
             **_lockstep_rules(rules)},
        ]
    return [
        {'kind': 'artifact', 'path': '{out}', 'exists': True},
        {'kind': 'text_lockstep', 'produced': '{out}',
         'reference': '{golden}', **_lockstep_rules(rules)},
    ]


def _observed_output_suffix(cases_file: Path, decks: list[str],
                            decks_root: Path) -> str:
    """The suffix a program's report carries, OBSERVED from the project.

    A case-list corpus that judges a run against STORED reference output
    keeps those references in the tree named by the deck's own stem with the
    suffix its program writes — so the tree is where the report's name is
    WRITTEN DOWN.  Reading it replaces the default (the deck's own suffix),
    which is wrong the moment a program writes a report under a fixed
    extension: measured on a corpus whose decks are ``.bdf`` and whose
    reports are ``.F06``, where every case thus found no artifact and the
    reference run captured nothing at all.

    The directory holding the DECKS is skipped, so the decks' own suffix
    cannot be mistaken for the report's.  The winner must explain a real
    share of the decks — one stray file does not name the report.  Nothing
    found (or too little to attribute) returns ``''``, and the caller keeps
    the deck's own suffix, which is what a program that writes beside its
    input does.
    """
    stems = {Path(rel).stem for rel in decks}
    if not stems:
        return ''
    decks_root = decks_root.resolve()
    counter: dict[str, int] = {}
    for cand in cases_file.parent.rglob('*'):
        if not cand.is_file() or cand.stem not in stems:
            continue
        try:
            cand.resolve().relative_to(decks_root)
        except ValueError:
            pass
        else:
            continue            # the deck itself, not a report of it
        counter[cand.suffix] = counter.get(cand.suffix, 0) + 1
    if not counter:
        return ''
    suffix, n = max(counter.items(), key=lambda t: t[1])
    return suffix if n >= max(1, len(stems) // 4) else ''


def _artifact_spelling(facts: dict | None, observed: str = '') -> str:
    """Where this corpus's program WRITES its report, per deck.

    ``{deck_out}`` is the deck's relative path with the suffix the corpus
    writes; a corpus whose program writes something else says so in its own
    facts, or shows it by what it keeps in the tree (``observed``).  The
    fallback is the deck's own suffix, which is what a program that writes
    next to its input does.
    """
    spec = (facts or {}).get('artifact') or {}
    suffix = spec.get('suffix') or observed
    # Written into the case's own work dir, named after the input it was
    # given — which is where a program run with `cwd={work}` writes.
    return '{deck_out}' if not suffix else '{work}/{input.stem}' + suffix


def _golden_spelling(facts: dict | None, observed: str = '') -> str:
    """What the reference harness SAVED a golden as, per deck.

    Kept separate from the artifact's name because on some corpora they are
    different suffixes for the same bytes, and only the corpus knows that.
    """
    spec = (facts or {}).get('artifact') or {}
    suffix = spec.get('golden_suffix') or spec.get('suffix') or observed
    # Mirrors the DECK's own relative path, under the origin — which is where
    # the reference harness saved it (`out_rel = deck_rel.with_suffix('.out')`).
    return '{deck_out}' if not suffix else '{deck_stem}' + suffix


def _case_decks(cases_file: Path, sample: str) -> list[str]:
    """The deck paths the case list names, through its INCLUDE chain.

    Read with the record layout so the right column is taken: the deck is a
    named field, not "the second thing on the line".
    """
    rec = _record_layout(sample)
    sep = rec.get('sep', ';')
    deck_field = int((rec.get('deck') or {}).get('field', 1))
    accept = set((rec.get('types') or {}).get('accept') or ())
    type_field = int((rec.get('types') or {}).get('field', 0))
    out: list[str] = []
    for line in _chain_records(cases_file):
        fields = [f.strip() for f in line.split(sep)]
        if len(fields) <= max(deck_field, type_field):
            continue
        if accept and fields[type_field] not in accept:
            continue
        deck = fields[deck_field].replace('\\', '/')
        if deck and deck not in out:
            out.append(deck)
    return out






def _chains_from(case_dir: Path, facts: dict | None) -> dict:
    """The corpus's restart chains, read from the catalogue it is given.

    A restart chain is the one acceptance fact this repo cannot extract from
    its corpus.  Four candidate derivations were tried and MEASURED against
    the corpus's own tree, and none reproduces the table:

    * id succession — needs two different groupings (``D01-01-1A/B/C``
      increments the letter, ``D02-02-1A..7A`` the number), and one case's
      chain is deliberately NOT its immediate predecessor: ``T03-12-1C``'s
      own input says "INSERT T03121A (NOT T03121B) CHECKPOINT DICTIONARY".
    * shipped restart state — a directory holding ``.sof1`` or ``.optp`` is
      one that restarts, but ``D02-03-1A`` ships state without being in the
      table.  The marker answers "does this case declare a dependency", not
      "what is it".
    * the corpus's prose — only 5 of the 19 are named in its text.
    * ``verification/Archive/inp/`` membership — true of all 132 directories.
      No information.

    So it travels as CATALOGUED DATA, and the catalogue is passed IN for the
    same reason *declaration* is: only the caller knows which corpus it is
    onboarding, and a search for one would find another's.  A corpus with no
    catalogue declares no chains — which is the honest answer, not a
    fallback — and the plan says whose data it is via `provenance`.

    An entry naming a case this tree does not have is REFUSED rather than
    dropped: a dropped chain is a case judged without the state it needs.
    """
    raw = (facts or {}).get('chains') or {}
    table = raw.get('order') or {}
    if not table:
        return {}
    chains = {k: list(v) for k, v in table.items()
              if (case_dir / k).is_dir()
              and all((case_dir / d).is_dir() for d in v)}
    if len(chains) != len(table):
        raise ValueError(
            f'the restart catalogue names cases this corpus does not have: '
            f'{sorted(set(table) - set(chains))}.  A chain that '
            f'cannot be formed is a case that will be judged on state that '
            f'was never built.')
    return {'order': chains, **({'carry': raw['carry']} if raw.get('carry') else {}),
            'provenance': raw.get('_comment', 'catalogued by hand')}


def _staging_facts(facts: dict | None) -> dict:
    """The corpus's own description of what its programs need in order to RUN.

    Read from the corpus's declaration rather than typed here, for the reason
    the whole capture exists: the names of a corpus's environment variables,
    its program config, and the text inside that config are facts about THAT
    corpus.  Measured without them, a program exits 0 and writes nothing, and
    every case reports "no output" — which reads as a broken transpiler.

    A corpus that declares none gets none: an empty value is a plan that
    stages nothing, which is the honest answer rather than a fallback.
    """
    return (facts or {}).get('preparation') or {}


def _staging_for(proj: Path, case_dir: Path, root: Path,
                 facts: dict | None = None,
                 corpus_folder: Path | None = None) -> list[dict]:
    """The preparation ops the corpus's declaration calls for.

    The SEARCH is generic — the corpus's own tree says where the resources
    are — while the NAMES are the corpus's.  A declaration that names a
    resource the tree does not have is refused rather than skipped: a missing
    resource is a program that cannot run, and a run that cannot start must
    not report a difference as if it had.
    """
    spec = _staging_facts(facts)
    if not spec:
        return []
    ops: list[dict] = []
    home = spec.get('home_env')
    if home:
        ops.append({'op': 'env', 'name': home, 'value': '{home}'})
    resource = spec.get('resource_dir')
    if resource:
        found = _our_own_files(proj.rglob(resource), dirs=True)
        if not found:
            raise ValueError(
                f'the corpus declares a resource directory {resource!r} that '
                f'its tree does not have under {proj} — a program that looks '
                f'for it cannot run.')
        ops.append({'op': 'symlink', 'link': '{home}/' + resource,
                    'target': _corpus_spelling(found[0],
                                               corpus_folder or proj)})
    scratch = spec.get('scratch_subdir')
    if scratch:
        # Named per case, so two cases cannot share one program's
        # intermediate state.
        ops.append({'op': 'mkdir', 'path': '{home}/{case_id}/' + scratch})
    config_env = spec.get('config_env')
    configs = []
    if config_env or spec.get('substitutions'):
        glob = spec.get('config_glob')
        if not glob:
            raise ValueError(
                'the corpus declares a config environment variable or a '
                'substitution but no config_glob, so there is no file to '
                'find it in')
        configs = _our_own_files(proj.rglob(glob))
        if not configs:
            raise ValueError(
                f'the corpus declares a config file {glob!r}, which its tree '
                f'does not have under {proj}')
    if config_env:
        ops.append({'op': 'env', 'name': config_env,
                    'value': _corpus_spelling(configs[0],
                                              corpus_folder or proj)})
    if spec.get('substitutions'):
        ops.append({'op': 'substitute',
                    'from': _corpus_spelling(configs[0],
                                             corpus_folder or proj),
                    'to': '{work}/' + configs[0].name, 'required': True,
                    'replace': spec['substitutions']})
    for name, value in sorted((spec.get('env') or {}).items()):
        ops.append({'op': 'env', 'name': name, 'value': str(value)})
    if spec.get('alias_upper'):
        ops.append({'op': 'alias', 'in': '{work}'})
    return ops


def _our_own_files(paths, *, dirs: bool = False) -> list[Path]:
    """A project search's hits, MINUS what this tool's own runs left behind.

    A run of the plan writes into ``<tree>/benchmark_results`` — staged inputs,
    substituted configs, captured output — and those copies sit under the
    project's root, so an ``rglob`` over the project finds them.  They are not
    the project's files, and taking one is silent: measured on a hand-written
    make project, a previous run's copy of the program config sorted BEFORE
    the real ``bin/<config>``, the capture staged the stale copy, and the
    substitution it then declared was not in it — so every case died naming a
    file the project had all along.  The failure surfaced one run later, in a
    different place, with nothing pointing back here.

    Sorted, so the answer does not depend on the filesystem's enumeration
    order.
    """
    from alcorpora.output_layout import RUN_OUTPUT_DIRS

    out: list[Path] = []
    for p in sorted(paths):
        if not (p.is_dir() if dirs else p.is_file()):
            continue
        if any(part in RUN_OUTPUT_DIRS for part in p.parts):
            continue
        out.append(p)
    return out


def _verification_from_case_dirs(proto: Protocol, case_dir: Path,
                                 build: Path, root: Path,
                                 rules: dict | None = None,
                                 proj_root_of: Path | None = None,
                                 facts: dict | None = None,
                                 corpus_folder: Path | None = None) -> dict:
    """One directory per case, staged whole.

    The directory is staged rather than the input alone, because a case's
    supporting decks and the restart state it hands forward sit beside it —
    staging just the input produces a case that cannot run, which then reads
    as a failure of the transpiler.
    """
    # A case directory is one that HOLDS the input its own id spells.  The
    # spelling is the corpus's — NASTRAN's `D01-00-0A` holds `d01000a.inp` —
    # and it is read here rather than guessed: a plan that said `{id}.inp`
    # discovered zero cases for that corpus.
    dirs = [d for d in sorted(case_dir.iterdir())
            if d.is_dir() and not d.name.startswith('.')]
    exclude, dispositions, name_t = _case_dir_rules(dirs)
    spelling = {}
    for d in dispositions:
        if d == 'lower':
            spelling['lower'] = True
        elif d.startswith('remove:'):
            spelling['remove'] = d.split(':', 1)[1]
    # Whether a case missing its input is skipped is the corpus's own
    # behaviour.  A corpus that excludes directories at all is one whose
    # discovery requires the input; one that excludes nothing is one that
    # treats every directory as a case.
    skip_missing = bool(exclude)

    product = ''
    for p in proto.products:
        if p.kind == 'exe':
            product = Path(p.output).name
            break
    return {
        'plan_version': 1,
        'target': {'kind': 'product', 'product': product,
                   'dirs': _target_dirs(proto)},
        'cases': {'kind': 'one_per_dir',
                  'root': _tree_or_corpus_spelling(case_dir, root,
                                                   corpus_folder),
                  'exclude': exclude,
                  'id': {'from': 'dirname'},
                  'input': {'name': name_t, 'id_spelling': spelling},
                  'skip_without_input': skip_missing},
        'inputs': {'from': 'case_dir',
                   'exclude_suffix': ['.out', '.sof1', '.txt']},
        'chains': _chains_from(case_dir, facts),
        # The corpus's own preparation, read from its tree: what the program
        # needs in order to RUN.  Captured rather than assumed — measured
        # without it, the program exits 0 and writes NOTHING.
        'staging': _staging_for(proj_root_of, case_dir, root, facts,
                                corpus_folder),
        'run': {'kind': 'process',
                'argv': ['{target}', '{input.name}'], 'cwd': '{work}',
                'exit_accept': [0, 2], 'case_timeout_s': 300},
        # The artifact is written into the case's WORK dir (the program's
        # cwd), which is where the corpus collects its outputs from.
        # Both of the case's outputs are artifacts: the report is what is
        # judged, and the restart state is what a chain hands forward.  A
        # `.sof1` left undeclared is invisible to the mechanism, which is how
        # a chain's handover would silently have nothing to carry.
        #
        # Spelled against `{work}` — the case's OWN directory — rather than
        # against the layout discovery happens to give it.  A hand-written
        # `work/{case_id}/...` is a case's location frozen at discovery, and
        # a restart chain moves its prerequisites into the chain's directory:
        # measured, the case ran there and produced its report there, while
        # the plan looked for it in the directory it used to be in, and the
        # chain's own members reported "no output".
        # WHAT each case writes, from the project's own declaration — never a
        # name baked in here.  A project that writes exactly one artifact
        # (every one the comparison reads) needs no declaration; one whose
        # run also hands state forward names it (a restart chain's state).
        'produced': _declared_produced(facts),
        'golden': {'source': 'reference_run', 'root': '{origin}',
                   'path': '{%s}/{input.stem}%s' % _golden_place(facts)},
        'assertions': _case_list_assertions(facts, rules),
        'report': {'repeats': 1},
        'summary': {'require_zero': ['diff', 'crash', 'timeout'],
                    'require_min': {'pass': 1}},
        'provenance': ('the golden is the reference build run through this '
                       'same plan, so an agreement proves stability, not '
                       'correctness — the corpus ships no reference output'),
        'comment': 'captured from '
                   + _tree_or_corpus_spelling(case_dir, root, corpus_folder),
    }


def _declared_produced(facts: dict | None) -> list[dict]:
    """A one-per-dir corpus's produced artifacts.

    A project that writes ONE artifact per case (what the comparison reads)
    needs no declaration.  A project whose run also writes state a chain
    hands forward, or writes under a different name, declares it — because
    what a program writes is a fact about that program.
    """
    spec = ((facts or {}).get('artifact') or {})
    suffix = spec.get('suffix', '.out')
    out = [{'name': '{work}/{input.stem}' + suffix, 'as': 'out'}]
    if spec.get('state_suffix'):
        out.append({'name': '{work}/{input.stem}' + spec['state_suffix'],
                    'as': 'state'})
    return out


def _golden_place(facts: dict | None) -> tuple[str, str]:
    """``(root_binding, suffix)`` for one golden, as the project saved it."""
    spec = ((facts or {}).get('artifact') or {})
    return (spec.get('golden_root', 'case_id'),
            spec.get('golden_suffix', spec.get('suffix', '.out')))


def _case_dir_rules(dirs) -> tuple[list[str], list[str], str]:
    """How a corpus names a case's input, derived from the corpus's OWN tree.

    Returns ``(excluded_names, spelling_dispositions, input_template)``.

    The rule is the normalisation that explains the MOST directories: a
    corpus's tree contains the cases and possibly a directory that is not one
    (NASTRAN's ``Archive``), so the test is coverage, not unanimity.  Measured:
    requiring every directory to fit rejected all four candidate spellings and
    fell through to a template that matched nothing, and only a glob fallback
    in the runner kept the corpus discoverable — a plan that works by accident
    is a plan that stops working silently.

    Deriving it rather than assuming it matters because guessing wrong is
    silent: every case simply fails to be found.  Measured: a plan that said
    ``{id}.inp`` discovered zero cases for this corpus, whose directory is
    ``D01-00-0A`` and whose input is ``d01000a.inp``.
    """
    # EVERY file in each directory, not the alphabetically first: a case
    # directory holds its input beside support files (``COSHYD1``,
    # ``rscards``, ``t03111a.optp``), and picking by name order marked 13
    # real cases as non-cases.  A directory is explained when ANY file in it
    # is what the rule spells.
    tree: list[tuple[str, list[Path]]] = []
    for d in dirs:
        files = sorted(f for f in d.iterdir()
                       if f.is_file() and not f.name.startswith('.'))
        if files:
            tree.append((d.name, files))
    if not tree:
        return [], [], '{id}.inp'

    candidates: list[tuple[list[str], object]] = [
        ([], lambda c: c),                              # verbatim
        (['lower'], str.lower),
    ]
    for ch in ('-', '_', '.'):
        candidates.append(([f'remove:{ch}'],
                           lambda c, ch=ch: c.replace(ch, '')))
        candidates.append((['lower', f'remove:{ch}'],
                           lambda c, ch=ch: c.lower().replace(ch, '')))

    def spell(cid: str, dispositions) -> str:
        out = cid
        if 'lower' in dispositions:
            out = out.lower()
        for d in dispositions:
            if d.startswith('remove:'):
                out = out.replace(d.split(':', 1)[1], '')
        return out

    scored = []
    for dispositions, _fn in candidates:
        hits, suffix = 0, ''
        for cid, files in tree:
            want = spell(cid, dispositions)
            for f in files:
                if f.stem == want:
                    hits += 1
                    suffix = suffix or f.suffix
                    break
        scored.append((hits, dispositions, suffix))
    hits, dispositions, suffix = max(scored, key=lambda t: t[0])
    if hits == 0:
        return [], [], '{id}.inp'

    explained = {cid for cid, files in tree
                 if any(f.stem == spell(cid, dispositions) for f in files)}
    # A directory the rule cannot explain is NOT a case — and that includes a
    # directory holding nothing at all, which is how NASTRAN's ``Archive`` is
    # excluded: the corpus's own discovery reads a fixed-named input inside
    # each directory and a directory without one is not a case.  Measured:
    # leaving it in discovered 133 where the corpus finds 132.
    excluded = [d.name for d in dirs
                if not d.name.startswith('.') and d.name not in explained]
    template = ('{stem}' if dispositions else '{id}') + (suffix or '.inp')
    return excluded, dispositions, template


def _id_spelling(sample_name: str) -> str:
    """The input's name with the case's own id put back as a placeholder."""
    base = sample_name.lower().replace('-', '').replace('_', '')
    if base and base in sample_name.lower().replace('-', '').replace('_', ''):
        stem = sample_name.rsplit('.', 1)[0]
        return '{id}' + sample_name[len(stem):]
    return sample_name
