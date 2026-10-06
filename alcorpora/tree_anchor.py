"""The ``${TREE}`` / ``${CORPUS}`` placeholders and their expand/escape machinery.

Layer 1 (the transpiler).  A private protocol spells paths under ``${TREE}``,
but the *transpiler* only ever sees a compile database whose paths may carry
the same placeholder -- so the placeholder's definition belongs with the
transpiler, not with the protocol.  The protocol (layer 2) imports these;
``src.compile_commands`` (which the transpiler drives) imports them too, and
this module is what lets both do so without layer 1 reaching into layer 2.

TWO anchors, because a build has two kinds of path and they travel
differently:

* ``${TREE}`` -- what the build PRODUCES.  A replay makes these for itself,
  so they are re-rooted onto its own tree;
* ``${CORPUS}`` -- what the corpus SHIPS and the build only READS.  Nothing
  regenerates these, so they cannot travel with the build tree; they travel
  with the corpus checkout the protocol sits beside.
"""

from __future__ import annotations

from pathlib import Path

#: The placeholder for "the tree this build was captured in".
#:
#: A real build records absolute paths, so a build replayed from a protocol
#: captured in one tree would generate sources into the OLD tree -- leaving
#: its own tree empty and then failing to compile a file that does exist,
#: just not where it is written down.
TREE = '${TREE}'

#: The placeholder for "the corpus's own checkout", which the protocol sits
#: BESIDE.
#:
#: ``${TREE}`` re-roots what the build PRODUCES.  A corpus's own SOURCES are
#: READ rather than rebuilt, so they could not travel with that anchor and
#: stayed absolute -- which tied the whole protocol to the machine that
#: captured it, however replayable the produced half was.  This is their
#: anchor: a path under the corpus checkout is spelled ``${CORPUS}/<rel>``,
#: exactly as a produced path under the build tree is spelled ``${TREE}/...``.
#: Its value is the reader's to supply, like ``${TREE}``'s.
CORPUS = '${CORPUS}'

#: Every placeholder this module knows.  A ``$`` that starts none of them is
#: a bare dollar -- indistinguishable from an escaping mistake -- and refused.
PLACEHOLDERS = (TREE, CORPUS)


class ProtocolError(ValueError):
    """A protocol (or one of its anchors) that cannot be read as one."""


def check_tree_invariant(text: str) -> str | None:
    """``None`` when *text* may hold placeholders, else why it may not.

    ``$`` is reserved, so a bare one is a malformed placeholder rather than
    a literal — it is indistinguishable from an escaping mistake and would
    expand into something nobody wrote.  A literal dollar is spelled ``$$``.

    Scanned character by character rather than with a pattern: a regex
    cannot skip an escape pair, so on ``a$$b`` it would examine the second
    ``$`` (which is followed by ``b``) and reject a perfectly legal spelling.
    """
    i = 0
    while i < len(text):
        if text[i] != '$':
            i += 1
            continue
        if text[i:i + 2] == '$$':
            i += 2
            continue
        for name in PLACEHOLDERS:
            if text[i:i + len(name)] == name:
                i += len(name)
                break
        else:
            return (f'a bare "$" is reserved — write a literal dollar as "$$" '
                    f'and a placeholder as one of '
                    + ', '.join(repr(p) for p in PLACEHOLDERS))
    return None


def expand_tree(text: str, tree: str | Path,
                corpus: str | Path | None = None) -> str:
    """Replace :data:`TREE` with *tree* (and :data:`CORPUS` with *corpus*).

    Single-pass on purpose: a ``$`` introduced BY a root must not be
    rescanned as another placeholder.

    A ``$`` that is neither a placeholder nor an escape is REFUSED rather
    than passed through.  Passing it through is what makes the failure
    silent: the text goes on to a build system or a shell, which spells its
    own variables the same way, reads it as one of theirs, and expands it to
    nothing — so a path loses its root and the build proceeds as if that
    were the answer.  See :func:`check_tree_invariant`, which is the same
    test this applies.

    *corpus* is optional so that the many callers that can only ever meet
    ``${TREE}`` stay one-argument; a text that carries ``${CORPUS}`` without
    a value is refused rather than left half-expanded, for the same reason a
    bare ``$`` is.
    """
    why = check_tree_invariant(text)
    if why:
        raise ProtocolError(f'cannot expand {text!r}: {why}')
    if corpus is None and CORPUS in text:
        raise ProtocolError(
            f'cannot expand {text!r}: it carries {CORPUS}, the anchor for the '
            f'corpus checkout the protocol sits beside, and no directory was '
            f'given for it (corpus=...)')
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i:i + 2] == '$$':
            out.append('$')
            i += 2
        elif text[i:i + len(TREE)] == TREE:
            out.append(str(tree))
            i += len(TREE)
        elif text[i:i + len(CORPUS)] == CORPUS:
            out.append(str(corpus))
            i += len(CORPUS)
        else:
            out.append(text[i])
            i += 1
    return ''.join(out)


def escape_roots(text: str, roots) -> str:
    """Every ``(root, placeholder)`` pair applied in ONE left-to-right pass.

    One pass, not one call each: each call escapes every remaining ``$`` to
    ``$$``, so applying ``${CORPUS}`` after ``${TREE}`` would see the ``$`` of
    the placeholder just written and escape IT — ``$${CORPUS}``, a literal
    dollar nobody wrote.

    A root's match is a whole path component: ``/treehouse`` and ``/tree/xyz``
    are different paths from ``/tree``, and replacing inside them would
    corrupt an unrelated absolute path.  Pairs are tried in order, so the
    caller decides which anchor wins where two of them could match.  Every
    other ``$`` is escaped, because a build system's own variables and a
    shell's are spelled with the same character and an unescaped one left in a
    recorded command is read back as a placeholder nobody wrote.
    """
    pairs = [(str(r).rstrip('/'), ph) for r, ph in roots
             if r is not None and str(r).rstrip('/')]
    if not pairs:
        return text.replace('$', '$$')
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i:i + 2] == '$$':
            out.append('$$')
            i += 2
            continue
        for prefix, placeholder in pairs:
            if text.startswith(prefix, i):
                end = i + len(prefix)
                if end == n or text[end] == '/':
                    out.append(placeholder)
                    i = end
                    break
        else:
            if text[i] == '$':
                out.append('$$')
            else:
                out.append(text[i])
            i += 1
            continue
    return ''.join(out)


def escape_tree(text: str, tree: str | Path | None = None) -> str:
    """The inverse of :func:`expand_tree` for the ``${TREE}`` anchor.

    A command recorded verbatim keeps the absolute paths of the tree it was
    captured FROM, so a build generated in a new tree would write its
    generated sources back into the old one.  Capturing re-roots them.
    """
    return escape_roots(text, [(tree, TREE)])


def escape_corpus(text: str, corpus: str | Path | None = None) -> str:
    """The same re-rooting for the ``${CORPUS}`` anchor.

    A corpus source the build only READS keeps the absolute path it was
    captured at; this is what makes it travel with the corpus checkout the
    protocol sits beside, rather than with one machine.
    """
    return escape_roots(text, [(corpus, CORPUS)])


def capture_tree(text: str, tree: str | Path) -> str:
    """Alias for :func:`escape_tree` with a tree, named for its use."""
    return escape_tree(text, tree)
