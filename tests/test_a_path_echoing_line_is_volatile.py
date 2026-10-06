"""A line that echoes the run's own PATH is volatile the same way a number is.

`suit` 的 volatile 测量跑两次参考，两次历史上只在 `TZ` 上不同。于是**依赖运行路径**的行
（程序把它的 scratch/tree 根打印回报告里）两跑完全相同，被测量判成"稳定"，**不进 drop**。
之后同一个 plan 换一棵树跑（参考树 vs 翻转树），那一行就不同——每一例都 FAIL。实测：
NASTRAN-95 的 `NASINFO` 行，132/132。

修法两处，缺一不可：

* 测量的第二跑换一个 `home`（`{home}` → `NASTRANHOME` → 那行），让路径依赖行现形；
* `shape_of` 把**绝对路径**当变量（掩成 `@`，与数字的 `#` 区分），`drop_pattern` 把它渲染成
  路径匹配器——否则正则里嵌死这棵树的路径，匹配不了另一棵。

两条 home 必须是**独立**的临时目录，而不是同一根下的两个子目录：报告常用**定宽字段**打印
路径（NASTRAN 是 44 字符），两个共享长前缀的 home 截断后**文本相同**，那行就不动。独立短根
在前几个字符就不同，任何截断都吃不掉。
"""

from __future__ import annotations

import re

from alcorpora import volatiles


def test_an_absolute_path_masks_to_its_own_mark():
    """两条不同路径的行必须塌成同一个 shape，否则规则跨不了树。"""
    a = volatiles.shape_of(' /home/lurker/ALCorpora/benchmark/012-NASTRAN')
    b = volatiles.shape_of(' /home/lurker/deepf2c/build_nastran/curr/_hom')
    c = volatiles.shape_of(' /NASINFO')
    assert a == b == c == '@', (a, b, c)


def test_a_number_mark_is_not_a_path_mark():
    """数字仍掩成 `#`，路径掩成 `@` —— 两种变量不能混。"""
    sh = volatiles.shape_of(' END TIME: 3:55:16')
    assert '#' in sh and '@' not in sh, sh


def test_a_path_pattern_matches_another_tree(tmp_path):
    """`drop_pattern('@')` 必须匹配**任意**一棵树的路径行，不是测量那一棵。"""
    rx = re.compile(volatiles.drop_pattern('@'))
    for line in (' /home/lurker/ALCorpora/benchmark/012-NASTRAN',
                 ' /home/lurker/deepf2c/build_nastran/curr/_hom',
                 ' /NASINFO'):
        assert rx.search(line), line


def test_a_division_is_not_mistaken_for_a_path():
    """`X/Y` 是除法，不是路径：只有 token 边界（空白/行首）后的 `/` 才算。"""
    sh = volatiles.shape_of('  A = X/Y  B = 3')
    assert '@' not in sh, sh


def test_two_runs_in_different_homes_move_the_path_line(tmp_path):
    """两次跑换 home ⇒ 路径行变动 ⇒ 被报出（`between` 逐原始行比较）。"""
    a, b = tmp_path / 'a', tmp_path / 'b'
    (a / 'c1').mkdir(parents=True)
    (b / 'c1').mkdir(parents=True)
    (a / 'c1' / 'o.txt').write_text(' /tmp/aaa-home/_hom\n RESULT 1\n')
    (b / 'c1' / 'o.txt').write_text(' /tmp/bbb-home/_hom\n RESULT 1\n')
    got = volatiles.between(a, b)
    assert len(got) == 1, got
    assert got[0].shape == '@', got[0].shape
    assert '0' not in got[0].shape
