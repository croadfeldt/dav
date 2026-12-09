#!/usr/bin/env python3
"""Engine dependency gate. Every third-party module the engine imports must be
declared in engine/requirements.txt, the file the engine image installs from.

Why: run_corpus.py imported httpx, which no requirement named. It reached the
image only through fastmcp. fastmcp 4 dropped it, the next image build had no
httpx, and every run that selects a use-case set failed at the import.

Skipped: the standard library, the engine's own packages, the engine's tests
(pytest is not a runtime dependency), and imports inside a try block that
handles ImportError (optional by design).
Exit non-zero if an import has no requirement. Standard library only. Wire into CI."""
import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "engine" / "src"
REQUIREMENTS = ROOT / "engine" / "requirements.txt"
# Import name -> distribution name, where the two differ.
DISTRIBUTION = {"yaml": "pyyaml"}


def declared(text):
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.add(re.split(r"[<>=!~;\[ ]", line, maxsplit=1)[0].lower().replace("_", "-"))
    return names


def first_party(src):
    return {p.name for p in src.iterdir() if p.is_dir()}


def handles_import_error(node):
    return any(h.type is None or "ImportError" in ast.dump(h.type) or "ModuleNotFoundError" in ast.dump(h.type)
               for h in node.handlers)


def undeclared(src, requirements_text):
    have, own, missing = declared(requirements_text), first_party(src), []
    for path in sorted(src.rglob("*.py")):
        if "tests" in path.relative_to(src).parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        optional = {id(n) for t in ast.walk(tree) if isinstance(t, ast.Try) and handles_import_error(t)
                    for part in t.body for n in ast.walk(part)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module.split(".")[0]]
            else:
                continue
            if id(node) in optional:
                continue
            for module in modules:
                if module in sys.stdlib_module_names or module in own:
                    continue
                if DISTRIBUTION.get(module, module).lower().replace("_", "-") not in have:
                    missing.append((path, node.lineno, module))
    return missing


def self_test():
    """The gate must refuse the requirements file as it was before httpx was declared."""
    text = REQUIREMENTS.read_text(encoding="utf-8")
    without = "\n".join(l for l in text.splitlines() if not l.strip().lower().startswith("httpx"))
    found = {m for _, _, m in undeclared(SRC, without)}
    if found != {"httpx"}:
        print(f"SELF-TEST FAIL: with httpx removed the gate reported {sorted(found)}, expected ['httpx']")
        return 1
    print("self-test: with httpx removed from the requirements, the gate reports httpx")
    return 0


def main():
    if "--self-test" in sys.argv:
        return self_test()
    missing = undeclared(SRC, REQUIREMENTS.read_text(encoding="utf-8"))
    for path, line, module in missing:
        print(f"FAIL {path.relative_to(ROOT)}:{line}: imports {module}, "
              f"which {REQUIREMENTS.relative_to(ROOT)} does not declare")
    print(f"engine imports checked, {len(missing)} undeclared")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
