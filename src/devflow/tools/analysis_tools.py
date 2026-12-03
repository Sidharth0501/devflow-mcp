"""Read-only local code analysis tools with path-traversal protection."""

from __future__ import annotations

import ast
import logging
import os
import re
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from pydantic import ValidationError
from radon.complexity import cc_rank, cc_visit

from devflow.config import Settings, get_settings
from devflow.models import (
    ComplexityAnalysisResponse,
    DeadCodeResponse,
    FunctionComplexity,
    PathInput,
    TodoCommentsResponse,
    TodoItem,
    UnusedFunction,
    UnusedImport,
)
from devflow.utils import format_error, resolve_safe_path, validation_error_response

logger = logging.getLogger("devflow.analysis_tools")

_IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "dist",
    "build",
}

_TODO_COMMENT_RE = re.compile(
    r"(?:#|//|/\*|<!--)\s*\b(TODO|FIXME|HACK)\b[:\s-]*(.*)$",
    re.IGNORECASE,
)

_SKIP_TEXT_EXTENSIONS = {
    ".pyc", ".pyo", ".so", ".dll", ".exe", ".bin", ".png", ".jpg", ".jpeg",
    ".gif", ".ico", ".pdf", ".zip", ".gz", ".tar", ".whl", ".lock",
}


def _collect_files(
    target: Path,
    *,
    extensions: set[str] | None = None,
) -> list[Path]:
    """Collect readable files under *target*, skipping ignored/virtual directories."""
    if target.is_file():
        if extensions and target.suffix.lower() not in extensions:
            return []
        return [target]

    collected: list[Path] = []
    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS and not d.endswith(".egg-info"))
        for filename in sorted(files):
            file_path = Path(root) / filename
            suffix = file_path.suffix.lower()
            if extensions is not None:
                if suffix not in extensions:
                    continue
            elif suffix in _SKIP_TEXT_EXTENSIONS:
                continue
            collected.append(file_path)
    return collected


def _display_relative(file_path: Path, base_dir: Path) -> str:
    """Format a path relative to *base_dir* using forward slashes."""
    try:
        return file_path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return file_path.name


def _resolve_analysis_target(
    path: str,
    settings: Settings | None = None,
) -> tuple[Path, Path]:
    """Validate *path* via Pydantic + resolve_safe_path against allowed_base_dir."""
    validated = PathInput(path=path)
    cfg = settings or get_settings()
    base_dir = cfg.allowed_base_dir.resolve()
    resolved = resolve_safe_path(validated.path, base_dir=base_dir)
    if not resolved.exists():
        raise FileNotFoundError(f"Path '{validated.path}' does not exist.")
    return resolved, base_dir


def run_complexity_analysis(
    path: str = ".",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Compute cyclomatic complexity per function using radon and return the top 10."""
    try:
        target, base_dir = _resolve_analysis_target(path, settings=settings)
    except ValidationError as exc:
        return validation_error_response(exc)
    except ValueError as exc:
        return format_error("path_traversal_denied", str(exc))
    except FileNotFoundError as exc:
        return format_error("not_found", str(exc))

    py_files = _collect_files(target, extensions={".py"})
    all_functions: list[FunctionComplexity] = []

    for py_file in py_files:
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
            blocks = cc_visit(source)
        except (SyntaxError, OSError) as exc:
            logger.debug("Skipping %s during complexity scan: %s", py_file.name, exc)
            continue

        rel_path = _display_relative(py_file, base_dir)
        for block in blocks:
            # Skip Class nodes (their methods are already listed individually or as fullname).
            if getattr(block, "is_method", False) or block.__class__.__name__ == "Function":
                name = getattr(block, "fullname", None) or block.name
                all_functions.append(
                    FunctionComplexity(
                        file=rel_path,
                        name=name,
                        line=int(block.lineno),
                        complexity=int(block.complexity),
                        rank=str(cc_rank(block.complexity)),
                    )
                )

    all_functions.sort(key=lambda item: (-item.complexity, item.file, item.line))
    top_10 = all_functions[:10]

    return ComplexityAnalysisResponse(
        path=_display_relative(target, base_dir) if target != base_dir else ".",
        files_scanned=len(py_files),
        total_functions=len(all_functions),
        top_functions=top_10,
    ).model_dump()


class _ModuleUsageVisitor(ast.NodeVisitor):
    """Collect imported names, top-level functions, __all__ exports, and name usages."""

    def __init__(self) -> None:
        self.imports: list[tuple[int, str, str | None]] = []
        self.top_level_functions: list[tuple[int, str]] = []
        self.used_names: set[str] = set()
        self.used_attributes: set[str] = set()
        self.exported_names: set[str] = set()
        self._nesting_depth = 0

    def visit_Import(self, node: ast.Import) -> None:
        if self._nesting_depth == 0:
            for alias in node.names:
                bound_name = alias.asname or alias.name.split(".")[0]
                if bound_name != "_":
                    self.imports.append((node.lineno, bound_name, alias.name))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "__future__":
            return
        if self._nesting_depth == 0:
            for alias in node.names:
                if alias.name == "*":
                    continue
                bound_name = alias.asname or alias.name
                if bound_name != "_":
                    self.imports.append((node.lineno, bound_name, node.module))
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        is_top_level = self._nesting_depth == 0
        # Skip dunders, test functions, and decorated handlers (e.g. @mcp.tool, @fixture).
        if (
            is_top_level
            and not node.name.startswith("test_")
            and not (node.name.startswith("__") and node.name.endswith("__"))
            and not node.decorator_list
        ):
            self.top_level_functions.append((node.lineno, node.name))

        # Visit decorators, defaults, annotations, and body at depth + 1.
        self._nesting_depth += 1
        self.generic_visit(node)
        self._nesting_depth -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._nesting_depth += 1
        self.generic_visit(node)
        self._nesting_depth -= 1

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.used_names.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.used_attributes.add(node.attr)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "__all__":
                if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            self.exported_names.add(elt.value)
        self.generic_visit(node)


def run_dead_code_analysis(
    path: str = ".",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Use Python's ast module to find unused imports and unused top-level functions."""
    try:
        target, base_dir = _resolve_analysis_target(path, settings=settings)
    except ValidationError as exc:
        return validation_error_response(exc)
    except ValueError as exc:
        return format_error("path_traversal_denied", str(exc))
    except FileNotFoundError as exc:
        return format_error("not_found", str(exc))

    py_files = _collect_files(target, extensions={".py"})
    per_file_visitors: list[tuple[Path, _ModuleUsageVisitor]] = []
    project_used_names: set[str] = set()
    project_used_attrs: set[str] = set()

    for py_file in py_files:
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(py_file))
        except (SyntaxError, OSError) as exc:
            logger.debug("Skipping %s during AST scan: %s", py_file.name, exc)
            continue

        visitor = _ModuleUsageVisitor()
        visitor.visit(tree)
        per_file_visitors.append((py_file, visitor))
        project_used_names.update(visitor.used_names)
        project_used_names.update(visitor.exported_names)
        project_used_attrs.update(visitor.used_attributes)

    unused_imports: list[UnusedImport] = []
    unused_functions: list[UnusedFunction] = []

    for py_file, visitor in per_file_visitors:
        rel_path = _display_relative(py_file, base_dir)
        is_init = py_file.name == "__init__.py"

        if not is_init:
            for line, bound_name, module in visitor.imports:
                if bound_name not in visitor.used_names and bound_name not in visitor.exported_names:
                    unused_imports.append(
                        UnusedImport(
                            file=rel_path,
                            line=line,
                            name=bound_name,
                            module=module,
                        )
                    )

        for line, func_name in visitor.top_level_functions:
            if func_name == "main":
                continue
            if func_name not in project_used_names and func_name not in project_used_attrs:
                unused_functions.append(
                    UnusedFunction(
                        file=rel_path,
                        line=line,
                        name=func_name,
                    )
                )

    return DeadCodeResponse(
        path=_display_relative(target, base_dir) if target != base_dir else ".",
        files_scanned=len(py_files),
        unused_imports=unused_imports[:100],
        unused_functions=unused_functions[:100],
    ).model_dump()


def run_todo_search(
    path: str = ".",
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Find TODO, FIXME, and HACK comments with file path and line number."""
    cfg = settings or get_settings()
    try:
        target, base_dir = _resolve_analysis_target(path, settings=cfg)
    except ValidationError as exc:
        return validation_error_response(exc)
    except ValueError as exc:
        return format_error("path_traversal_denied", str(exc))
    except FileNotFoundError as exc:
        return format_error("not_found", str(exc))

    files = _collect_files(target)
    items: list[TodoItem] = []
    char_budget = cfg.max_output_chars
    used_chars = 0
    truncated = False

    for file_path in files:
        try:
            raw_bytes = file_path.read_bytes()
        except OSError:
            continue
        # Skip binary files containing null bytes.
        if b"\x00" in raw_bytes[:4096]:
            continue

        text = raw_bytes.decode("utf-8", errors="replace")
        rel_path = _display_relative(file_path, base_dir)

        for lineno, line in enumerate(text.splitlines(), start=1):
            match = _TODO_COMMENT_RE.search(line)
            if not match:
                continue
            tag = match.group(1).upper()
            comment_text = re.sub(r"\s*(?:\*/|-->)\s*$", "", match.group(2).strip())
            entry_size = len(rel_path) + len(comment_text) + 20
            if used_chars + entry_size > char_budget:
                truncated = True
                break
            used_chars += entry_size
            items.append(
                TodoItem(
                    file=rel_path,
                    line=lineno,
                    tag=tag,
                    text=comment_text,
                )
            )
        if truncated:
            break

    return TodoCommentsResponse(
        path=_display_relative(target, base_dir) if target != base_dir else ".",
        files_scanned=len(files),
        count=len(items),
        truncated=truncated,
        items=items,
    ).model_dump()


def register_analysis_tools(mcp: FastMCP) -> None:
    """Register local read-only code-analysis tools on the FastMCP server instance."""

    @mcp.tool()
    def analyze_repo_complexity(path: str = ".") -> dict[str, Any]:
        """Compute cyclomatic complexity for Python functions using radon (top 10).

        Args:
            path: Directory or file path inside the allowed base directory (default '.').
        """
        return run_complexity_analysis(path=path)

    @mcp.tool()
    def find_dead_code(path: str = ".") -> dict[str, Any]:
        """Find unused imports and unreferenced top-level functions using Python's ast module.

        Args:
            path: Directory or file path inside the allowed base directory (default '.').
        """
        return run_dead_code_analysis(path=path)

    @mcp.tool()
    def find_todo_comments(path: str = ".") -> dict[str, Any]:
        """Find TODO, FIXME, and HACK comments with file path and line number.

        Args:
            path: Directory or file path inside the allowed base directory (default '.').
        """
        return run_todo_search(path=path)
