"""Which functions of the application can change something, by reading its code: those with an
INSERT, UPDATE or DELETE of their own, and those that so much as name one of them, called or handed
on, in a function, a class or at the top of a module (T6: "nothing in the bot trades").

Names are followed through their imports: "import a.b as c", and one that another module only passes
on, too. A method of an object whose class cannot be told here, as in ``spec.start(...)`` or
``services.execution.execute_intent(...)``, counts by its name alone (``methods``)."""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

Function = ast.FunctionDef | ast.AsyncFunctionDef
SQL = re.compile(r"\b(INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|TRUNCATE)\b", re.IGNORECASE)
STATEMENTS = {"insert", "update", "delete"}
TOP = "<module>"  # a module's own code, outside its functions and classes


class Code:
    """The code of a package and of every module of the application it can reach by imports."""

    def __init__(self, src: Path, package: str) -> None:
        self.src = src
        self.imports: dict[str, dict[str, str]] = {}  # module: what each imported name means
        self.defines: dict[str, set[str]] = defaultdict(set)  # module: its own names
        self.names: dict[str, set[str]] = defaultdict(set)  # function: what it names
        self.called: dict[str, set[str]] = defaultdict(set)  # module: the methods it calls
        self.writes: set[str] = set()  # the functions with a statement of their own
        todo = [self._module(p) for p in sorted((src / Path(*package.split("."))).rglob("*.py"))]
        self.package = todo.copy()
        while todo:
            module, path = todo.pop(), None
            if module.startswith("cosmic.") and module not in self.imports:
                path = src / Path(*module.split("."))
                path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
            if path is not None and path.is_file():
                self.read(module, path.read_text())
                known = self.imports[module].values()  # "a.b.c": the module, or a name in a.b
                todo += [n for name in known for n in (name, name.rpartition(".")[0])]
        self.names = defaultdict(set, {f: self._real(n) for f, n in self.names.items()})
        self.writers = self.writes.copy()
        while more := {
            f for f, n in self.names.items() if f not in self.writers if n & self.writers
        }:
            self.writers |= more
        # "module.Class.method": a class's, for a module's own function has a module before it
        methods = {f for f in self.writers if f.rpartition(".")[0] not in self.imports}
        self.methods = {f".{f.rpartition('.')[2]}" for f in methods} - {f".{TOP}"}

    def _module(self, path: Path) -> str:
        name = ".".join(path.relative_to(self.src).with_suffix("").parts)
        return name.removesuffix(".__init__")

    def read(self, module: str, source: str) -> None:
        """One more module."""
        tree, means = ast.parse(source), self.imports.setdefault(module, {})
        for x in ast.walk(tree):
            if isinstance(x, ast.ImportFrom) and x.module:
                means |= {a.asname or a.name: f"{x.module}.{a.name}" for a in x.names}
            elif isinstance(x, ast.Import):  # "import a.b as c" binds a.b, "import a.b" only a
                for a in x.names:
                    first = a.name.partition(".")[0]
                    means[a.asname or first] = a.name if a.asname else first
        for node in tree.body:
            if isinstance(node, Function):
                self._read(module, node.name, node)
            elif isinstance(node, ast.ClassDef):
                self.defines[module].add(node.name)
                for part in node.body:
                    name = part.name if isinstance(part, Function) else TOP
                    self._read(module, f"{node.name}.{name}", part, node.name)
            else:
                self._read(module, TOP, node)
                stored = [x for x in ast.walk(node) if isinstance(x, ast.Name)]
                self.defines[module] |= {x.id for x in stored if isinstance(x.ctx, ast.Store)}

    def _read(self, module: str, name: str, node: ast.AST, cls: str = "") -> None:
        function, means = f"{module}.{name}", self.imports[module]
        if "." not in name:
            self.defines[module].add(name)
        named, todo = self.names[function], [node]
        while todo:
            x = todo.pop()
            if isinstance(x, ast.Call):
                self._call(module, function, x)
            if isinstance(x, ast.Attribute):
                parts: list[str] = []
                while isinstance(x, ast.Attribute):
                    parts.insert(0, x.attr)
                    x = x.value
                if isinstance(x, ast.Name) and x.id in means:  # a.b.c: a function, or a class's
                    named |= {".".join([means[x.id], *parts[:n]]) for n in (1, 2)}
                    parts = parts[1:]
                elif isinstance(x, ast.Name) and x.id in ("self", "cls") and cls:
                    named.add(f"{module}.{cls}.{parts.pop(0)}")
                named |= {f".{p}" for p in parts}
                if not isinstance(x, ast.Name):  # "table.insert().values": the call before it
                    todo.append(x)
                    continue
            if isinstance(x, ast.Name):
                known = means.get(x.id, f"{module}.{x.id}")
                named.add(known)
                if known.startswith("sqlalchemy.") and known.rpartition(".")[2] in STATEMENTS:
                    self.writes.add(function)  # PostgreSQL's own insert too, by whatever name
            elif isinstance(x, ast.Constant) and isinstance(x.value, str) and SQL.search(x.value):
                self.writes.add(function)
            todo.extend(ast.iter_child_nodes(x))

    def _call(self, module: str, function: str, x: ast.Call) -> None:
        if isinstance(x.func, ast.Attribute):
            self.called[module].add(f".{x.func.attr}")
            if x.func.attr in STATEMENTS and not (x.args or x.keywords):  # table.insert()
                self.writes.add(function)
        elif isinstance(x.func, ast.Name) and x.func.id == "getattr" and len(x.args) > 1:
            said = x.args[1]
            self.names[function].add(f".{said.value}" if isinstance(said, ast.Constant) else ".?")

    def _real(self, names: set[str]) -> set[str]:
        """Each name as it is where it is defined, when another module only passes it on."""
        found = set()
        for name in names:
            for _ in range(5):
                module, _, last = name.rpartition(".")
                if last in self.defines.get(module, ()) or last not in self.imports.get(module, {}):
                    break
                name = self.imports[module][last]
            found.add(name)
        return found

    def changing(self, module: str) -> set[str]:
        """What a module names that can change something: its own function that writes, another
        module's function, both by their full names, and a method on some object as ".name"."""
        own = {f for f in self.names if self._in(f) == module}
        named = {n for f in own for n in self._real(self.names[f])}
        classes = {f.rpartition(".")[0] for f in own}
        # what a class here takes from elsewhere ("self.x" it does not define) is known by its name
        named |= {
            f".{n.rpartition('.')[2]}" for n in named - own if n.rpartition(".")[0] in classes
        }
        return (own & self.writes) | (named & self.writers - own) | (named & self.methods)

    def forget(self, module: str) -> None:
        for f in [f for f in self.names if self._in(f) == module]:
            del self.names[f]
            self.writes.discard(f)
        del self.imports[module]

    def _in(self, function: str) -> str:
        module = function.rpartition(".")[0]
        return module if module in self.imports else module.rpartition(".")[0]
