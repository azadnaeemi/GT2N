"""Minimal Liberty reader/writer that keeps the file's structure and order.

Open characterisation flow for GT2N. Used to read the shipped
library as a template (indices, arcs, attributes) and to write open-flow-characterised
libraries with the same structure and new numbers.
"""
import re

_TOK = re.compile(r'"(?:[^"\\]|\\.)*"|[(){}:;,]|[^\s(){}:;,"]+')


class Group:
    __slots__ = ("name", "args", "items")

    def __init__(self, name, args):
        self.name = name
        self.args = args
        self.items = []  # ('attr', k, v) | ('cattr', k, [args]) | ('group', Group)

    # --- access helpers
    def groups(self, name=None):
        return [it[1] for it in self.items if it[0] == "group" and (name is None or it[1].name == name)]

    def group(self, name, arg=None):
        for g in self.groups(name):
            if arg is None or (g.args and g.args[0] == arg):
                return g
        return None

    def attr(self, key, default=None):
        for it in self.items:
            if it[0] == "attr" and it[1] == key:
                return _unq(it[2])
        return default

    def set_attr(self, key, value):
        value = str(value)
        if not (_NUMERIC.match(value) or re.match(r"^[A-Za-z_][\w.]*$", value) or value.startswith('"')):
            value = f'"{value}"'
        for i, it in enumerate(self.items):
            if it[0] == "attr" and it[1] == key:
                self.items[i] = ("attr", key, value)
                return
        self.items.append(("attr", key, value))

    def cattr(self, key):
        for it in self.items:
            if it[0] == "cattr" and it[1] == key:
                return it[2]
        return None

    def set_cattr(self, key, args):
        for i, it in enumerate(self.items):
            if it[0] == "cattr" and it[1] == key:
                self.items[i] = ("cattr", key, args)
                return
        self.items.append(("cattr", key, args))

    @property
    def arg(self):
        return self.args[0] if self.args else ""


def _unq(s):
    return s[1:-1] if len(s) >= 2 and s[0] == '"' and s[-1] == '"' else s


def parse(text):
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = text.replace("\\\n", " ")
    toks = _TOK.findall(text)
    pos = 0

    def parse_items(g, until_brace):
        nonlocal pos
        while pos < len(toks):
            t = toks[pos]
            if t == "}":
                pos += 1
                return
            if t == ";":
                pos += 1
                continue
            name = t
            pos += 1
            nxt = toks[pos]
            if nxt == ":":
                pos += 1
                vals = []
                while toks[pos] != ";" and toks[pos] != "}":
                    vals.append(toks[pos])
                    pos += 1
                if toks[pos] == ";":
                    pos += 1
                g.items.append(("attr", name, " ".join(vals)))   # raw, quotes kept
            elif nxt == "(":
                pos += 1
                args, cur = [], []
                while toks[pos] != ")":
                    if toks[pos] == ",":
                        args.append(" ".join(cur))
                        cur = []
                    else:
                        cur.append(toks[pos])
                    pos += 1
                if cur:
                    args.append(" ".join(cur))
                pos += 1
                args = [_unq(a) for a in args]
                if pos < len(toks) and toks[pos] == "{":
                    pos += 1
                    sub = Group(name, args)
                    parse_items(sub, True)
                    g.items.append(("group", sub))
                else:
                    if pos < len(toks) and toks[pos] == ";":
                        pos += 1
                    g.items.append(("cattr", name, args))
            else:
                raise ValueError(f"liberty parse error near {toks[pos-3:pos+3]}")

    root = Group("__root__", [])
    parse_items(root, False)
    return root.groups()[0]


def floats(s):
    return [float(x) for x in s.replace(",", " ").split()]


def table(g):
    """(index_1, index_2, values 2-D list) for a table group."""
    i1 = floats(g.cattr("index_1")[0]) if g.cattr("index_1") else []
    i2 = floats(g.cattr("index_2")[0]) if g.cattr("index_2") else []
    vals = [floats(r) for r in g.cattr("values")]
    return i1, i2, vals


def fmt(x):
    return f"{x:.5g}"


def set_values(g, rows):
    g.set_cattr("values", [", ".join(fmt(v) for v in r) for r in rows])


_NUMERIC = re.compile(r"^-?[0-9.]+([eE][-+]?[0-9]+)?$")


def write(g, indent=0):
    sp = "  " * indent
    args = [a if a.startswith('"') or not (g.name == "statetable" or re.search(r"\s", a)) else f'"{a}"'
            for a in g.args]                                  # statetable("CLK E", "IQ"): OpenSTA needs the quotes
    out = [f"{sp}{g.name}({', '.join(args)}) {{"]
    for it in g.items:
        if it[0] == "attr":
            out.append(f"{sp}  {it[1]} : {it[2]} ;")
        elif it[0] == "cattr":
            k, args = it[1], it[2]
            if k in ("values",) and len(args) > 1:
                joined = (", \\\n" + sp + "         ").join(f'"{a}"' for a in args)
                out.append(f"{sp}  {k}({joined});")
            else:
                q = [a if (_NUMERIC.match(a) or k in ("capacitive_load_unit", "voltage_map", "library_features", "technology"))
                     else f'"{a}"' for a in args]
                out.append(f"{sp}  {k}({', '.join(q)});")
        else:
            out.append(write(it[1], indent + 1))
    out.append(f"{sp}}}")
    return "\n".join(out)
