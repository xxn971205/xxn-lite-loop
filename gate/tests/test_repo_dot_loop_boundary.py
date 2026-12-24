"""Keep repository settings behind the worktree-aware resolver."""
import ast
import re
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[2] / "src/xxn_lite_loop"
EXCEPTIONS = {
    "doctor.py": (r'_SAMPLE_WIN_LONG_PATH = "C:\\Users\\demo\\.xxn-loop\\work\\team+api-1\\3.1#1\\team+api"',),
    "paths.py": (
        '_relative_path_segments(sub, ".xxn-loop", case_insensitive=True)',
        'root.lower().endswith("/.xxn-loop")',
    ),
    "design_convert.py": ('Path.home() / ".xxn-loop"',),
    "init_wizard.py": ('hints_target = (Path(scan["repo_root"]) / ".xxn-loop" / "hints.md") '
                       'if (will_write_repo and scan and scan["is_git_repo"] and resolved_verify) else None',),
}


def violations(filename, source):
    tree = ast.parse(source)
    allowed = {ast.dump(ast.parse(s).body[0]) for s in EXCEPTIONS.get(filename, ())}
    errors = []

    def visit(node):
        if allowed and isinstance(node, (ast.Assign, ast.Call, ast.BinOp)):
            shape = node if isinstance(node, ast.Assign) else ast.Expr(value=node)
            if ast.dump(shape) in allowed:
                return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literal = node.value.replace("\\", "/")
            if literal in {"~/.xxn-loop", "~/.xxn-loop/"}:
                return
            if re.match(r"^(?:[^\s`<>]*/)?\.xxn-loop(?:/[^\s`<>]*)?$", literal):
                errors.append(f"{filename}:{node.lineno} 仓内文件请用 resolve_repo_dot_loop_file / resolve_repo_dot_loop_files")
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return errors


class RepoReadBoundaryTest(unittest.TestCase):
    def test_all_package_reads_go_through_resolver(self):
        errors = []
        for path in PACKAGE.rglob("*.py"):
            name = path.relative_to(PACKAGE).as_posix()
            if name != "repo_dot_loop.py":
                errors.extend(violations(name, path.read_text(encoding="utf-8")))
        self.assertEqual(errors, [])

    def test_direct_paths_are_rejected_even_in_write_module(self):
        for code in ('repo / ".xxn-loop" / "future.yaml"', 'repo.joinpath(".xxn-loop/future.yaml")',
                     'open(f"{repo}/.xxn-loop/future.yaml")', 'os.path.join(root, ".xxn-loop", name)'):
            with self.subTest(code=code):
                errors = violations("init_wizard.py", code)
                self.assertEqual(len(errors), 1)
                self.assertIn("resolve_repo_dot_loop_file", errors[0])
