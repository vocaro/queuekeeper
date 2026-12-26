"""Static reads of the source tree for the architecture checks: imports, private APIs, the CLI and module loaders.

Standard library only, and nothing is kept between calls: a function map (doc/developer_guide.md, "Narrowing a gate by a
function map") reaches a test class through the files that class opens, so each class reads the tree itself.
"""
import ast
import functools
import importlib.util
from pathlib import Path, PurePosixPath
from typing import NamedTuple

USES = ()

PRIVATE, CLI, LOADER = "private", "cli", "loader"
# A named tuple's methods start with an underscore and are public.
NAMEDTUPLE = frozenset({"_replace", "_asdict", "_make", "_fields", "_field_defaults"})


class Module(NamedTuple):
    name: str
    path: object       # a pathlib.Path, or a label for a source given as text
    package: bool
    source: str


class Edge(NamedTuple):
    """One forbidden dependency. Its identity is (rule, source, dependency); the line only says where to look."""
    rule: str
    source: str
    dependency: str
    path: object
    line: int

    @property
    def identity(self):
        return (self.rule, self.source, self.dependency)


def modules(packages):
    """{module name: Module} of {package name: the folder that holds it}, such as queuekeeper-workspace.json names."""
    found = {}
    for owner, base in packages.items():
        for path in sorted((base / owner).rglob("*.py")):
            parts = path.relative_to(base).with_suffix("").parts
            package = parts[-1] == "__init__"
            name = ".".join(parts[:-1] if package else parts)
            found[name] = Module(name, path, package, path.read_text())
    return found


def resolve(node, module, package):
    """The absolute module an ImportFrom node names."""
    if not node.level: return node.module
    context = module if package else module.rpartition(".")[0]
    return importlib.util.resolve_name("." * node.level + (node.module or ""), context)


def literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def imports(source, module, package=False):
    """[(line, module or module.name)] of static and literal dynamic imports, anywhere in the source, relative ones
    resolved."""
    return imported(ast.walk(ast.parse(source)), module, package)


def imported(nodes, module, package=False):
    """imports, of a tree already walked."""
    found = []
    for node in nodes:
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve(node, module, package)
            found.append((node.lineno, base))
            found.extend((node.lineno, base + "." + alias.name) for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            if called in {"import_module", "__import__"} and isinstance(node.args[0], ast.Constant):
                found.append((node.lineno, node.args[0].value))
    return found


def private(part):
    return part.startswith("_") and not (part.startswith("__") and part.endswith("__"))


class Names:
    """What the names in one file stand for, as dotted paths: its imports, at any depth, and plain assignments of an
    imported module, class or instance of one. Scopes are not told apart."""
    def __init__(self, module):
        self.module, self.tree = module, ast.parse(module.source)
        self.nodes = list(ast.walk(self.tree))   # walked once: every rule reads them
        self.imports = imported(self.nodes, module.name, module.package)
        self.bound, self.imported = {}, {}
        for node in self.nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.bound[alias.asname or top] = alias.name if alias.asname else top
            elif isinstance(node, ast.ImportFrom):
                base = resolve(node, module.name, module.package)
                for alias in node.names:
                    if alias.name != "*": self.bound[alias.asname or alias.name] = f"{base}.{alias.name}"
        # What another file can reach through this one: its imports, not its assignments.
        self.imported = dict(self.bound)
        assigned = [node for node in self.nodes if isinstance(node, ast.Assign)]
        for _ in range(2):   # a name assigned from one that is itself assigned
            for node in assigned:
                value = self.of(node.value)
                if not value: continue
                for target in node.targets:
                    key = self.key(target)
                    if key and key not in self.imported: self.bound[key] = value

    @staticmethod
    def key(node):
        if isinstance(node, ast.Name): return node.id
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            return "self." + node.attr
        return None

    def of(self, node):
        """The dotted path an expression stands for, or None. A call of a path gives that path, as an instance of a class
        has the class's attributes; a literal dynamic import gives the module."""
        if isinstance(node, ast.Name): return self.bound.get(node.id)
        if isinstance(node, ast.Attribute):
            if self.key(node) in self.bound: return self.bound[self.key(node)]
            base = self.of(node.value)
            return f"{base}.{node.attr}" if base else None
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", None))
            if called in ("import_module", "__import__"):
                return literal(node.args[0]) if node.args else None
            if called == "super": return None
            found = self.of(node.func)
            # Only what looks like a class: what a function returns is not known.
            return found if found and found.rpartition(".")[2].lstrip("_")[:1].isupper() else None
        return None


class Tree:
    """The files of the components, read once for one check."""
    def __init__(self, packages):
        self.modules = modules(packages)
        self.components = frozenset(packages)
        self.names = {name: Names(module) for name, module in self.modules.items()}

    @classmethod
    def of(cls, sources):
        """A Tree of {module name: source}, for fixtures. A name ending in .__init__ is a package."""
        self = cls({})
        self.components = frozenset(name.split(".")[0] for name in sources)
        for name, source in sources.items():
            package = name.endswith(".__init__")
            name = name.removesuffix(".__init__")
            self.modules[name] = Module(name, name.replace(".", "/") + ".py", package, source)
            self.names[name] = Names(self.modules[name])
        return self

    def canonical(self, dotted):
        """dotted with each step through a module's own import replaced by what it imports, so a private name has one
        identity however it is reached."""
        seen = set()
        while dotted not in seen:
            seen.add(dotted)
            parts = dotted.split(".")
            for count in range(1, len(parts)):
                here, step = ".".join(parts[:count]), parts[count]
                if f"{here}.{step}" in self.modules or here not in self.names: continue
                target = self.names[here].imported.get(step)
                if target and target != f"{here}.{step}":
                    dotted = ".".join([target, *parts[count + 1:]])
                    break
            else:
                break
        return dotted

    def private_of(self, owner, dotted):
        """dotted up to its first private part, when that is another component's, else None."""
        if not dotted: return None
        parts = self.canonical(dotted).split(".")
        if parts[0] == owner or parts[0] not in self.components: return None
        for count, part in enumerate(parts[1:], 2):
            if private(part): return ".".join(parts[:count])
        return None

    def klass(self, dotted):
        """(module name, ClassDef) of the class dotted names, or None."""
        module, _, name = self.canonical(dotted).rpartition(".")
        if module not in self.modules: return None
        for node in self.names[module].tree.body:
            if isinstance(node, ast.ClassDef) and node.name == name: return module, node
        return None

    def ancestors(self, module, node, seen=None):
        """[(module name, ClassDef)] of the classes node inherits from that the tree holds."""
        seen = set() if seen is None else seen
        found = []
        for base in node.bases:
            names = self.names[module]
            dotted = names.of(base) or (f"{module}.{base.id}" if isinstance(base, ast.Name) else None)
            each = self.klass(dotted) if dotted else None
            if each and id(each[1]) not in seen:
                seen.add(id(each[1]))
                found.append(each)
                found.extend(self.ancestors(*each, seen))
        return found

    def private_edges(self, module):
        """Another component's underscore names that module reaches."""
        owner, names = module.name.split(".")[0], self.names[module.name]
        found = []

        def take(line, dotted):
            dependency = self.private_of(owner, dotted)
            if dependency: found.append(Edge(PRIVATE, module.name, dependency, module.path, line))

        for line, name in names.imports:
            if isinstance(name, str) and not name.endswith(".*"): take(line, name)
        for node in names.nodes:
            if isinstance(node, ast.Attribute):
                if private(node.attr): take(node.lineno, names.of(node))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) > 1 \
                    and node.func.id in ("getattr", "setattr", "hasattr", "delattr"):
                word, base = literal(node.args[1]), names.of(node.args[0])
                if word and base and private(word): take(node.lineno, f"{base}.{word}")
            elif isinstance(node, ast.ClassDef):
                found.extend(self.inherited(module, node))
        return found + self.unresolved(module, {edge.dependency.rpartition(".")[2] for edge in found})

    def unresolved(self, module, reported):
        """An underscore attribute of an object the source does not name the type of, such as a parameter, when only
        another component defines that name."""
        owner, names = module.name.split(".")[0], self.names[module.name]
        found = []
        for node in names.nodes:
            if not isinstance(node, ast.Attribute) or not private(node.attr) or node.attr in NAMEDTUPLE \
                    or node.attr in reported or names.of(node): continue
            if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"): continue
            if isinstance(node.value, ast.Call) and getattr(node.value.func, "id", None) == "super": continue
            owners = self.definers.get(node.attr, set())
            if owners and owner not in owners:
                found.append(Edge(PRIVATE, module.name, f"?.{node.attr}", module.path, node.lineno))
        return found

    @functools.cached_property
    def definers(self):
        """{underscore name: the components that define it} as a function, class, attribute or module name."""
        found = {}
        for name in self.modules:
            for node in self.names[name].nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): word = node.name
                elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store): word = node.attr
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store): word = node.id
                else: continue
                if private(word): found.setdefault(word, set()).add(name.split(".")[0])
        return found

    def inherited(self, module, node):
        """The underscore attributes of another component's base that a class overrides or uses as its own."""
        owner = module.name.split(".")[0]
        foreign = {}
        for where, base in self.ancestors(module.name, node):
            if where.split(".")[0] == owner: continue
            for name in defined(base): foreign.setdefault(name, f"{where}.{base.name}.{name}")
        if not foreign: return []
        used = dict(defined(node))
        for child in ast.walk(node):
            if isinstance(child, ast.Attribute) and (
                    isinstance(child.value, ast.Name) and child.value.id in ("self", "cls")
                    or isinstance(child.value, ast.Call) and getattr(child.value.func, "id", None) == "super"):
                used.setdefault(child.attr, child.lineno)
        return [Edge(PRIVATE, module.name, foreign[name], module.path, line)
                for name, line in used.items() if private(name) and name in foreign]

    def cli_edges(self, module, cli="queuekeeper.cli"):
        """The command dispatcher, imported or reached from below it."""
        if module.name == cli: return []
        names = self.names[module.name]
        found = [(line, name) for line, name in names.imports
                 if isinstance(name, str) and (self.canonical(name) + ".").startswith(cli + ".")]
        found.extend((node.lineno, names.of(node)) for node in names.nodes
                     if isinstance(node, ast.Attribute) and self.canonical(names.of(node) or "") == cli)
        return [Edge(CLI, module.name, cli, module.path, line) for line, _name in found]

    def loader_edges(self, module):
        """Each place module loads code by a name or a file chosen as it runs. The dependency names how and in which
        function, so a second loader in an approved module is a new one."""
        names = self.names[module.name]
        found, literal_calls = [], set()

        def how(node):
            dotted = names.of(node) if isinstance(node, (ast.Name, ast.Attribute)) else None
            bare = node.attr if isinstance(node, ast.Attribute) else node.id
            last = dotted.rpartition(".")[2] if dotted else bare
            if last in ("import_module", "__import__"): return last
            if last in ("spec_from_file_location", "spec_from_loader", "module_from_spec", "exec_module",
                        "load_module", "SourceFileLoader"): return "module spec"
            if dotted in ("runpy.run_path", "runpy.run_module"): return "runpy"
            if isinstance(node, ast.Name) and node.id == "exec" or dotted == "builtins.exec": return "exec"
            if last == "entry_points": return "entry_points"
            return None

        def walk(node, inside):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inside = [*inside, node.name]
            if isinstance(node, ast.Call) and node.args and literal(node.args[0]) \
                    and isinstance(node.func, (ast.Name, ast.Attribute)) \
                    and how(node.func) in ("import_module", "__import__") and not literal(node.args[0]).startswith("."):
                literal_calls.add(id(node.func))    # A literal name is an import the other rules see.
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load) \
                    and id(node) not in literal_calls:
                kind = how(node)
                if kind:
                    where = ".".join(inside) or "<module>"
                    found.append(Edge(LOADER, module.name, f"{kind} in {where}", module.path, node.lineno))
            for child in ast.iter_child_nodes(node): walk(child, inside)

        walk(names.tree, [])
        return found

    def edges(self):
        """Every Edge of every module, the first of each identity."""
        found = {}
        for module in self.modules.values():
            for edge in (*self.private_edges(module), *self.cli_edges(module), *self.loader_edges(module)):
                if edge.identity not in found or edge.line < found[edge.identity].line: found[edge.identity] = edge
        return sorted(found.values(), key=lambda edge: edge.identity)


def features(workspace):
    """{visibility feature: its component} of queuekeeper-workspace.json: the one classification of the features."""
    return {item["visibility"]: name for name, item in workspace.items() if item.get("visibility")}


def uis(workspace):
    """The components that show the queue, by their role in the workspace: each visibility feature, and each
    interface to agents, such as the MCP server, and each library that the features draw from."""
    return tuple(sorted(name for name, item in workspace.items() if any(map(item.get, ("visibility", "interface", "library")))))


def pyprojects(workspace):
    """The pyproject.toml of the core and of each component, by its path in the checkout: what a release rewrites."""
    folders = [PurePosixPath(item["source"]).parent for item in workspace.values()]
    return ["pyproject.toml", *(f"{folder}/pyproject.toml" for folder in folders)]


# What a UI may use of the core that is no judgment: the views, the version, and its own feature's settings.
OPEN = frozenset({"queuekeeper", "queuekeeper.views", "queuekeeper.__version__", "queuekeeper.visibility"})
# How a UI's own long-running process, the dashboard's server, restarts itself when the checkout it runs from moves:
# running the process, which reads nothing of the queue; what the UI shows of it comes from a view (views.about).
# Beside it, the lasting path of a UI's own files, for another program's settings (installed.lasting).
# And what leaves a moved module's old name working (forwarding.forward).
RUNNING = frozenset({"queuekeeper.restartable", "queuekeeper.installed", "queuekeeper.forwarding"})
# The plugin hooks a UI may register its commands and hooks in; any other is a read of the core's.
REGISTERING = frozenset({"COMMANDS", "AFTER_EVENT", "HOST_COMMAND"})


def lent():
    """{name: core module} of each core module that an OPEN module imported for itself, and so holds under a name of its
    own, such as queuekeeper.views.health. It is no view."""
    root = Path(__file__).resolve().parents[2] / "src/python"
    found = {}
    for name in ("queuekeeper.views", "queuekeeper.visibility"):
        folder = root.joinpath(*name.split("."))
        package = folder.is_dir()
        path = folder / "__init__.py" if package else folder.with_suffix(".py")
        for word, target in Names(Module(name, path, package, path.read_text())).imported.items():
            place = root.joinpath(*target.split("."))
            if target.startswith("queuekeeper.") and (place.with_suffix(".py").is_file() or place.is_dir()):
                found[f"{name}.{word}"] = target
    return found


def core_reads(source, module, package=False, held=None):
    """The core modules, and plugin hooks other than REGISTERING, that a UI module reads other than through a view,
    under whatever name it has them. held is lent's answer, when the caller has it."""
    found, held = set(), lent() if held is None else held
    names = Names(Module(module, module, package, source))
    # A lower-case attribute of plugins is no hook, so it is no read.
    reached = [names.of(node) for node in names.nodes if isinstance(node, ast.Attribute)]
    reached = [name for name in reached if name and (not name.startswith("queuekeeper.plugins.")
                                                     or name.split(".")[2].isupper())]
    for name in [name for _line, name in names.imports] + reached:
        if not isinstance(name, str) or name.split(".")[0] != "queuekeeper": continue
        parts = name.split(".")
        borrowed = held.get(".".join(parts[:3]))
        if borrowed: parts = [*borrowed.split("."), *parts[3:]]
        top = ".".join(parts[:2])
        if top == "queuekeeper.plugins":
            if len(parts) > 2 and parts[2] not in REGISTERING: found.add(".".join(parts[:3]))
        elif top not in OPEN | RUNNING:
            found.add(top)
    return found


def ui_reads(root, workspace):
    """{UI module: sorted core_reads} of every UI module in the checkout at root that reads the core other than
    through a view. The UIs are those workspace's roles name (uis).

    The UIs read the core through queuekeeper.views alone (src/python/queuekeeper/views.py; the developer guide's
    "Python decides, the page draws"): a UI that judges the core's data itself can disagree with `qk`."""
    found, held = {}, lent()
    for owner in uis(workspace):
        for name, module in modules({owner: root / workspace[owner]["source"]}).items():
            reads = core_reads(module.source, name, module.package, held)
            if reads: found[name] = sorted(reads)
    return found


def defined(node):
    """{name: line} of the methods, class attributes and self attributes a class itself defines."""
    found = {}
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.setdefault(child.name, child.lineno)
        elif isinstance(child, (ast.Assign, ast.AnnAssign)):
            for target in child.targets if isinstance(child, ast.Assign) else [child.target]:
                if isinstance(target, ast.Name): found.setdefault(target.id, child.lineno)
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and isinstance(child.ctx, ast.Store) \
                and isinstance(child.value, ast.Name) and child.value.id == "self":
            found.setdefault(child.attr, child.lineno)
    return found


class Listed(NamedTuple):
    """One edge an architecture check lets stand, and why the design needs it."""
    rule: str
    source: str
    dependency: str
    reason: str

    @property
    def identity(self):
        return (self.rule, self.source, self.dependency)


def compare(edges, listed):
    """(the edges no entry names, the entries no edge matches)."""
    known = {entry.identity for entry in listed}
    found = {edge.identity for edge in edges}
    return ([edge for edge in edges if edge.identity not in known],
            [entry for entry in listed if entry.identity not in found])
