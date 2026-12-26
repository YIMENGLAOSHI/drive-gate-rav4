# -*- coding: utf-8 -*-
"""仓库自身的防漂移门：同名函数不能定义两次。

起因是真实的：我给 rlog.py 打补丁时用锚点插入，结果 `read_events`、`probe_capnp`、
`load_schema` 各有两份，后定义的那份（旧逻辑）**静默覆盖**前一份，
CI 于是拿到 `/tmp/opendbc/car.capnp` 这种错路径还看不出为什么。
"""
import ast
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "drive_gate")


def _names(path):
    tree = ast.parse(io_open(path))
    return [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))]


def io_open(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_no_duplicate_top_level_defs():
    for f in sorted(os.listdir(PKG)):
        if not f.endswith(".py"):
            continue
        names = _names(os.path.join(PKG, f))
        dup = {n for n in names if names.count(n) > 1}
        assert not dup, "%s 里顶层定义重复：%s" % (f, sorted(dup))


def test_no_dead_double_wrapped_url_call():
    """_open 只能收 str 或 Request，不能自己把自己包两层（CI 真踩过）。"""
    s = io_open(os.path.join(PKG, "rlog.py"))
    assert "Request(url, headers=UA)" in s           # 唯一的构造点
    assert s.count("urllib.request.Request(url") == 1


def test_no_placeholder_asserts():
    """恒真断言等于假门。用 AST 判"断言表达式本身含 `or True`"，
    而不是扫子串——否则这条规则会抓到自己的注释（真发生过）。"""
    offenders = []
    for d in (PKG, os.path.join(ROOT, "tests"), os.path.join(ROOT, ".github", "workflows")):
        if not os.path.isdir(d):
            continue
        for f in sorted(os.listdir(d)):
            if not f.endswith(".py"):
                continue
            tree = ast.parse(io.open(os.path.join(d, f), encoding="utf-8").read(), filename=f)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Assert):
                    continue
                if isinstance(node.test, ast.Constant) and node.test.value is True:
                    offenders.append("%s:%d 恒真" % (f, node.lineno))
                if isinstance(node.test, ast.BoolOp) and isinstance(node.test.op, ast.Or):
                    if any(isinstance(v, ast.Constant) and v.value is True for v in node.test.values):
                        offenders.append("%s:%d ... or True" % (f, node.lineno))
    assert not offenders, "发现假断言：%s" % offenders


def test_sys_path_import_ok():
    sys.path.insert(0, ROOT)
    import drive_gate
    assert "rlog" in drive_gate.__all__
