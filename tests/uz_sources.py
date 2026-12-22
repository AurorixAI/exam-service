"""UZ-C3 В: the Russian phrases of a service that can reach a person as a refusal or as the ``message`` of an answer (found in the sources by ``ast``).

A phrase is a source when it stands (as a text, or as a template ``{0}`` for an f-string) in
  * a call of an error class or of a helper that raises one (``HTTPException``, ``CodedHTTPException``, ``ExamServiceError`` and its subclasses, ``_answer_error`` ...;
    a helper is any function that passes a parameter of its own to such a call, found by the closure);
  * ``JSONResponse(...)``;
  * a dictionary under the key ``message`` / ``detail`` / ``msg``, or ``message=`` / ``detail=`` of a call;
  * a constant named ``*_MESSAGE``, ``*_DETAIL``, ``*_TEXT``, ``MSG_*``;
  * the body of ``_answer_error``.
The files of AI reports and of the PDF (``NOT_ANSWERS``) are not looked at.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

CYRILLIC = re.compile("[А-Яа-яЁё]")
# ``PrintLayoutValidationError``: the router answers 422 with its text as it is (``HTTPException(422, str(exc))``)
SEEDS = {"HTTPException", "CodedHTTPException", "ExamServiceError", "StarletteHTTPException", "_answer_error", "PrintLayoutValidationError"}
# the texts of AI reports and of the PDF are not refusals: the layer does not translate them (they live in files nobody reads as an answer)
NOT_ANSWERS = ("src/domain/report_generator.py", "src/domain/print_pdf.py")
CONSTANT_NAME = re.compile(r"(_MESSAGE|_DETAIL|_TEXT)$|^_?MSG_")
DICT_KEYS = ("message", "detail", "msg")


def template(node: ast.AST):
    """The text of a string literal, or of an f-string with ``{0}``, ``{1}`` in the places of its values; ``None`` for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out, n = [], 0
        for part in node.values:
            if isinstance(part, ast.Constant):
                out.append(str(part.value))
            else:
                out.append("{%d}" % n)
                n += 1
        return "".join(out)
    return None


def russian_in(node: ast.AST) -> list:
    found = []

    def walk(n: ast.AST) -> None:
        text = template(n)
        if text is not None:
            if CYRILLIC.search(text):
                found.append((text, n.lineno))
            return
        for child in ast.iter_child_nodes(n):
            walk(child)

    walk(node)
    return found


def _called(call: ast.Call):
    return call.func.id if isinstance(call.func, ast.Name) else (call.func.attr if isinstance(call.func, ast.Attribute) else None)


def raising_names(trees) -> set:
    """The error classes (and the subclasses of them) and every function that hands a parameter of its own to one of them."""
    names = set(SEEDS)
    while True:
        new = set()
        for tree in trees:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name not in names and any(isinstance(b, ast.Name) and b.id in names for b in node.bases):
                    new.add(node.name)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name not in names:
                    params = {a.arg for a in node.args.args + node.args.kwonlyargs} - {"self", "cls"}
                    for call in ast.walk(node):
                        if isinstance(call, ast.Call) and _called(call) in names and any(isinstance(a, ast.Name) and a.id in params for a in ast.walk(call)):
                            new.add(node.name)
                            break
        if not new:
            return names
        names |= new


def sources(root: Path) -> dict:
    """``{phrase: [(kind, file, line)]}`` of the service in ``root`` (its ``src``)."""
    files = sorted(Path(root, "src").rglob("*.py"))
    trees = [(p, ast.parse(p.read_text(encoding="utf-8"))) for p in files]
    names = raising_names([t for _, t in trees])
    out: dict = {}

    def add(kind, text, path, line):
        out.setdefault(text, []).append((kind, str(path.relative_to(root)), line))

    for path, tree in trees:
        if str(path.relative_to(root)) in NOT_ANSWERS:
            continue
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

        def function_of(node):
            while node in parents:
                node = parents[node]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return node
            return None

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_answer_error":
                for text, line in russian_in(node):
                    add("_answer_error", text, path, line)
            if isinstance(node, ast.Call):
                name = _called(node)
                if name in names or name == "JSONResponse":
                    for text, line in russian_in(node):
                        add(name, text, path, line)
                    # a message built in a variable first (in the function, or a constant of the module): ``message = "..."; raise HTTPException(409, message)``
                    fn = function_of(node)
                    used = {a.id for a in ast.walk(node) if isinstance(a, ast.Name)}
                    for assign in list(ast.walk(fn) if fn else ()) + tree.body:
                        if isinstance(assign, ast.Assign) and any(isinstance(t, ast.Name) and t.id in used for t in assign.targets):
                            for text, line in russian_in(assign.value):
                                add(name + " via a variable", text, path, line)
                for kw in node.keywords:
                    if kw.arg in ("message", "detail") and name not in names:
                        for text, line in russian_in(kw.value):
                            add("keyword " + kw.arg, text, path, line)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and CONSTANT_NAME.search(t.id):
                        for text, line in russian_in(node.value):
                            add("constant " + t.id, text, path, line)
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value in DICT_KEYS:
                        for text, line in russian_in(value):
                            add("key " + key.value, text, path, line)
    return out
