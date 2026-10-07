"""A support file is written as a CMake bracket argument, and CMake DECIDES
where that argument ends by the first closing sequence it meets.

`flat_cmake` re-materialises a file a test reads with ``file(WRITE "<path>"
[[<content>]])`` — a bracket argument, chosen because the content is source
code and quotes, semicolons and backslashes all survive it unescaped.  The
delimiter carries as many ``=`` as it takes for its own closing sequence to be
absent from the content.

"Absent from the content" is not the whole condition, and the case it misses
is the one the content does not have to contain at all: the argument the
lexer sees is ``content`` followed by the closing sequence, so a content that
ENDS in ``]`` puts a ``]]`` at the boundary.  The argument then closes one
byte early and the leftover ``]`` is a syntax error in the generated file —
naming a column, not the file whose content caused it.

Measured on a corpus: the test data ``[["Sunday", ... ]]`` (JSON-ish fixtures
whose first line opens with ``[``), replayed into a clean tree, died at
configure time with ``CMake Error at CMakeLists.txt:407: Syntax Error in
cmake code at column 192  Argument not separated from preceding token by
whitespace`` — and the whole project failed to replay, not just that file.

The check is CMake's own, not a re-implementation of its lexer: the generated
file is configured and the file it wrote must hold exactly the content.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from alcorpora.flat_cmake import flat_cmake
from alcorpora.private_protocol import TREE, CompileEntry, Protocol

#: Contents whose END is what makes the delimiter ambiguous, plus the one the
#: delimiter search was already written for.  The first is the measured one,
#: byte for byte: a JSON-ish fixture with no trailing newline.
_CONTENTS = {
    'ends_with_a_bracket': '["Sunday", "Monday", "Tuesday", "Saturday"]',
    'ends_with_a_bracket_after_a_line': '{\n  "a": 1\n]',
    'holds_a_closing_pair': 'a = [[1, 2], [3, 4]]\n',
    'ends_with_a_pair': 'x = [1, 2]\n]]',
    'plain': 'alpha\nbeta\n',
}


def _protocol(path: str, content: str) -> Protocol:
    return Protocol(
        compilation=[CompileEntry(directory=TREE,
                                  command=f'gcc -c -o u.o {TREE}/u.c',
                                  file=f'{TREE}/u.c', output='u.o',
                                  stem='u', language='c')],
        support_files=[{'path': path, 'content': content}],
        comment='support-file fixture')


def _replayed(tmp_path: Path, path: str, content: str) -> str:
    tree = tmp_path / 'tree'
    tree.mkdir(parents=True)
    (tree / 'u.c').write_text('int u(void) { return 0; }\n')
    flat_cmake(_protocol(path, content), tree=tree)
    r = subprocess.run(['cmake', '-S', str(tree), '-B', str(tree / 'b'),
                        '-G', 'Ninja'], capture_output=True, text=True)
    assert r.returncode == 0, (
        'the generated build must parse; it did not:\n' + r.stdout + r.stderr)
    written = tree / path
    assert written.is_file(), f'{path} was never written'
    return written.read_text()


def test_content_ending_in_a_bracket_replays_verbatim(tmp_path: Path):
    for name, content in _CONTENTS.items():
        assert _replayed(tmp_path / name, 'sub/data.in', content) == content, (
            f'{name}: the file the replay wrote is not the one the protocol '
            'carries')
