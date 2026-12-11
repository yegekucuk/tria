"""Repository-wide symbol resolution and internal multi-relation graph builder."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple

from src.data_models import CodeGraph, Document, Edge, ImportRef, RawReference, Symbol


JS_TS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")


class GraphBuilder:
    """Builds a repo-internal, multi-relation weighted directed graph from parsed documents."""

    def __init__(self, documents: List[Document]):
        self.documents = documents
        self.files_by_path: Dict[str, Document] = {}
        self.symbols_by_id: Dict[str, Symbol] = {}
        self.file_symbols: Dict[str, Dict[str, Symbol]] = defaultdict(dict)
        self.class_methods: Dict[str, Dict[str, Symbol]] = defaultdict(dict)
        self.class_bases: Dict[str, List[str]] = defaultdict(list)

        # Language-specific module/package lookup indices
        self.py_module_to_file: Dict[str, str] = {}
        self.java_package_files: Dict[str, List[str]] = defaultdict(list)
        self.go_dir_files: Dict[str, List[str]] = defaultdict(list)

        # Per-file resolved import bindings:
        #   symbol_bindings[file_path][local_alias] = target_symbol_id
        #   module_bindings[file_path][local_alias] = target_file_path (or list of files for Go/Java pkg)
        self.symbol_bindings: Dict[str, Dict[str, str]] = defaultdict(dict)
        self.module_bindings: Dict[str, Dict[str, List[str]]] = defaultdict(dict)

        self._index_documents()

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    def _index_documents(self) -> None:
        for doc in self.documents:
            posix_path = Path(doc.path).as_posix()
            self.files_by_path[posix_path] = doc

            # Register symbols
            symbols: List[Symbol] = doc.meta.get("symbols", [])
            for sym in symbols:
                self.symbols_by_id[sym.id] = sym
                if sym.parent:
                    parent_id = f"{posix_path}::{sym.parent}"
                    self.class_methods[parent_id][sym.name] = sym
                else:
                    self.file_symbols[posix_path][sym.name] = sym

            # Language-specific module maps
            if doc.language == "python":
                p = PurePosixPath(posix_path)
                if p.name == "__init__.py":
                    mod_parts = p.parts[:-1]
                else:
                    mod_parts = p.with_suffix("").parts
                if mod_parts:
                    self.py_module_to_file[".".join(mod_parts)] = posix_path

            elif doc.language == "java":
                pkg = doc.meta.get("package") or ""
                self.java_package_files[pkg].append(posix_path)

            elif doc.language == "go":
                dir_key = PurePosixPath(posix_path).parent.as_posix()
                self.go_dir_files[dir_key].append(posix_path)

    # ------------------------------------------------------------------
    # Public build entry point
    # ------------------------------------------------------------------

    def build(self, granularity: str = "symbol") -> CodeGraph:
        if granularity not in ("symbol", "file"):
            raise ValueError(
                f"Unsupported granularity: {granularity!r}. Expected 'symbol' or 'file'."
            )

        self.symbol_bindings.clear()
        self.module_bindings.clear()
        self.class_bases.clear()

        edge_counts: Counter[Tuple[str, str, str]] = Counter()

        # Pass 1: Resolve imports -> emit `imports` edges and populate bindings
        for doc in self.documents:
            posix_path = Path(doc.path).as_posix()
            imports: List[ImportRef] = doc.meta.get("imports", [])
            for imp in imports:
                self._resolve_import(posix_path, doc.language, imp, edge_counts)

        # Pass 2: Resolve inheritance/implementation first so method lookup can walk bases
        for doc in self.documents:
            posix_path = Path(doc.path).as_posix()
            refs: List[RawReference] = doc.meta.get("references", [])
            for ref in refs:
                if ref.relation in ("inherits", "implements"):
                    target_id = self._resolve_type_or_symbol(posix_path, doc.language, ref.target_name)
                    if target_id and target_id != ref.source:
                        edge_counts[(ref.source, ref.relation, target_id)] += 1
                        self.class_bases[ref.source].append(target_id)

        # Pass 3: Resolve remaining references (calls, instantiates, uses_type)
        for doc in self.documents:
            posix_path = Path(doc.path).as_posix()
            refs: List[RawReference] = doc.meta.get("references", [])
            for ref in refs:
                if ref.relation in ("inherits", "implements"):
                    continue
                resolved = self._resolve_reference(posix_path, doc.language, ref)
                if resolved is None:
                    continue
                relation, target_id = resolved
                if target_id == ref.source and relation != "calls":
                    continue
                edge_counts[(ref.source, relation, target_id)] += 1

        if granularity == "file":
            edge_counts = self._collapse_to_file_granularity(edge_counts)

        edges = [
            Edge(source=src, relation=rel, target=tgt, weight=weight)
            for (src, rel, tgt), weight in sorted(edge_counts.items())
        ]
        entry_points, core_nodes = self._compute_navigation_summaries(edges)
        return CodeGraph(
            edges=edges,
            granularity=granularity,
            entry_points=entry_points,
            core_nodes=core_nodes,
        )

    @staticmethod
    def _strip_symbol_suffix(node_id: str) -> str:
        return node_id.split("::", 1)[0]

    @classmethod
    def _collapse_to_file_granularity(
        cls,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> Counter[Tuple[str, str, str]]:
        collapsed: Counter[Tuple[str, str, str]] = Counter()
        for (src, rel, tgt), weight in edge_counts.items():
            src_file = cls._strip_symbol_suffix(src)
            tgt_file = cls._strip_symbol_suffix(tgt)
            if src_file == tgt_file:
                continue
            collapsed[(src_file, rel, tgt_file)] += weight
        return collapsed

    @staticmethod
    def _compute_navigation_summaries(
        edges: List[Edge],
        limit: int = 10,
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        in_degree: Counter[str] = Counter()
        out_degree: Counter[str] = Counter()
        nodes: Set[str] = set()

        for edge in edges:
            if edge.source == edge.target:
                continue
            nodes.add(edge.source)
            nodes.add(edge.target)
            out_degree[edge.source] += 1
            in_degree[edge.target] += 1

        entry_points = sorted(
            (n for n in nodes if in_degree[n] == 0 and out_degree[n] > 0),
            key=lambda n: (-out_degree[n], n),
        )[:limit]

        core_node_ids = sorted(
            (n for n in nodes if in_degree[n] > 0),
            key=lambda n: (-in_degree[n], -out_degree[n], n),
        )[:limit]
        core_nodes = [
            {
                "id": n,
                "in_degree": in_degree[n],
                "out_degree": out_degree[n],
            }
            for n in core_node_ids
        ]

        return entry_points, core_nodes

    # ------------------------------------------------------------------
    # Import resolution
    # ------------------------------------------------------------------

    def _resolve_import(
        self,
        file_path: str,
        language: str,
        imp: ImportRef,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> None:
        if language == "python":
            self._resolve_python_import(file_path, imp, edge_counts)
        elif language in ("javascript", "typescript"):
            self._resolve_js_import(file_path, imp, edge_counts)
        elif language == "java":
            self._resolve_java_import(file_path, imp, edge_counts)
        elif language == "go":
            self._resolve_go_import(file_path, imp, edge_counts)

    def _resolve_python_import(
        self,
        file_path: str,
        imp: ImportRef,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> None:
        base_module = imp.module
        if imp.is_relative:
            cur_parts = list(PurePosixPath(file_path).parent.parts)
            # level 1 = current package, level 2 = parent, etc.
            up = max(0, imp.level - 1)
            if up > len(cur_parts):
                return
            prefix_parts = cur_parts[: len(cur_parts) - up] if up > 0 else cur_parts
            mod_parts = [p for p in imp.module.split(".") if p]
            base_module = ".".join(prefix_parts + mod_parts)

        target_file = self.py_module_to_file.get(base_module)

        if not imp.names:
            # `import a.b` or `import a.b as c`
            if target_file and target_file != file_path:
                edge_counts[(file_path, "imports", target_file)] += 1
                alias = imp.alias or base_module.split(".")[0]
                self.module_bindings[file_path][alias] = [target_file]
            return

        # `from a.b import X as Y`
        for orig_name, alias in imp.names:
            if orig_name == "*":
                if target_file and target_file != file_path:
                    edge_counts[(file_path, "imports", target_file)] += 1
                    for sname, sym in self.file_symbols.get(target_file, {}).items():
                        self.symbol_bindings[file_path][sname] = sym.id
                continue

            # 1. Check if orig_name is a symbol inside target_file
            if target_file and orig_name in self.file_symbols.get(target_file, {}):
                sym = self.file_symbols[target_file][orig_name]
                if sym.file_path != file_path:
                    edge_counts[(file_path, "imports", sym.id)] += 1
                self.symbol_bindings[file_path][alias] = sym.id
                continue

            # 2. Check if `base_module.orig_name` is a submodule file
            sub_mod = f"{base_module}.{orig_name}" if base_module else orig_name
            sub_file = self.py_module_to_file.get(sub_mod)
            if sub_file and sub_file != file_path:
                edge_counts[(file_path, "imports", sub_file)] += 1
                self.module_bindings[file_path][alias] = [sub_file]
                continue

            # 3. Fallback: target_file exists (e.g., importing a constant/re-export)
            if target_file and target_file != file_path:
                edge_counts[(file_path, "imports", target_file)] += 1

    def _resolve_js_path(self, file_path: str, spec: str) -> Optional[str]:
        candidates: List[PurePosixPath] = []
        if spec.startswith("."):
            base_dir = PurePosixPath(file_path).parent
            joined = PurePosixPath(*self._normalize_posix_parts(base_dir.parts + PurePosixPath(spec).parts))
            candidates.append(joined)
        else:
            # Support common repo-internal aliases like `@/foo` or `src/foo`
            cleaned = spec[2:] if spec.startswith(("@/", "~/")) else spec
            candidates.append(PurePosixPath(cleaned))
            if not cleaned.startswith("src/"):
                candidates.append(PurePosixPath("src") / cleaned)

        for cand in candidates:
            c_str = cand.as_posix()
            if c_str in self.files_by_path:
                return c_str
            for ext in JS_TS_EXTENSIONS:
                with_ext = f"{c_str}{ext}"
                if with_ext in self.files_by_path:
                    return with_ext
            for ext in JS_TS_EXTENSIONS:
                idx = f"{c_str}/index{ext}"
                if idx in self.files_by_path:
                    return idx
        return None

    @staticmethod
    def _normalize_posix_parts(parts: Tuple[str, ...]) -> List[str]:
        stack: List[str] = []
        for part in parts:
            if part in ("", "."):
                continue
            if part == "..":
                if stack:
                    stack.pop()
            else:
                stack.append(part)
        return stack

    def _resolve_js_import(
        self,
        file_path: str,
        imp: ImportRef,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> None:
        target_file = self._resolve_js_path(file_path, imp.module)
        if not target_file or target_file == file_path:
            return

        if imp.alias:
            edge_counts[(file_path, "imports", target_file)] += 1
            self.module_bindings[file_path][imp.alias] = [target_file]

        if not imp.names and not imp.alias:
            edge_counts[(file_path, "imports", target_file)] += 1
            return

        for orig_name, alias in imp.names:
            target_syms = self.file_symbols.get(target_file, {})
            if orig_name in target_syms:
                sym = target_syms[orig_name]
                edge_counts[(file_path, "imports", sym.id)] += 1
                self.symbol_bindings[file_path][alias] = sym.id
            elif orig_name == "default" and alias in target_syms:
                sym = target_syms[alias]
                edge_counts[(file_path, "imports", sym.id)] += 1
                self.symbol_bindings[file_path][alias] = sym.id
            elif orig_name == "default" and len(target_syms) == 1:
                sym = next(iter(target_syms.values()))
                edge_counts[(file_path, "imports", sym.id)] += 1
                self.symbol_bindings[file_path][alias] = sym.id
            else:
                edge_counts[(file_path, "imports", target_file)] += 1

    def _resolve_java_import(
        self,
        file_path: str,
        imp: ImportRef,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> None:
        pkg_files = self.java_package_files.get(imp.module, [])
        if not pkg_files:
            return

        for orig_name, alias in imp.names:
            if orig_name == "*":
                for pf in pkg_files:
                    if pf == file_path:
                        continue
                    for sname, sym in self.file_symbols.get(pf, {}).items():
                        self.symbol_bindings[file_path][sname] = sym.id
                continue

            for pf in pkg_files:
                if orig_name in self.file_symbols.get(pf, {}):
                    sym = self.file_symbols[pf][orig_name]
                    if pf != file_path:
                        edge_counts[(file_path, "imports", sym.id)] += 1
                    self.symbol_bindings[file_path][alias] = sym.id
                    break

    def _resolve_go_import(
        self,
        file_path: str,
        imp: ImportRef,
        edge_counts: Counter[Tuple[str, str, str]],
    ) -> None:
        # Match longest repo directory suffix against the Go import path
        matched_files: List[str] = []
        best_len = -1
        for dir_key, gfiles in self.go_dir_files.items():
            if dir_key == ".":
                continue
            if imp.module == dir_key or imp.module.endswith(f"/{dir_key}"):
                if len(dir_key) > best_len:
                    best_len = len(dir_key)
                    matched_files = gfiles

        if not matched_files:
            return

        alias = imp.alias or imp.module.rsplit("/", 1)[-1]
        self.module_bindings[file_path][alias] = matched_files
        for gf in matched_files:
            if gf != file_path:
                edge_counts[(file_path, "imports", gf)] += 1

    # ------------------------------------------------------------------
    # Reference resolution
    # ------------------------------------------------------------------

    def _same_package_files(self, file_path: str, language: str) -> List[str]:
        if language == "java":
            pkg = self.files_by_path[file_path].meta.get("package") or ""
            return [f for f in self.java_package_files.get(pkg, []) if f != file_path]
        if language == "go":
            dir_key = PurePosixPath(file_path).parent.as_posix()
            return [f for f in self.go_dir_files.get(dir_key, []) if f != file_path]
        return []

    def _resolve_type_or_symbol(self, file_path: str, language: str, name: str) -> Optional[str]:
        if not name:
            return None

        # Dotted name like `mod.Class` or `pkg.Type`
        if "." in name:
            head, tail = name.split(".", 1)
            if head in self.module_bindings.get(file_path, {}):
                for target_file in self.module_bindings[file_path][head]:
                    if tail in self.file_symbols.get(target_file, {}):
                        return self.file_symbols[target_file][tail].id
            # Also try resolving `head` as a class and `tail` as its method/member
            head_sym = self._resolve_type_or_symbol(file_path, language, head)
            if head_sym:
                method = self._lookup_method(head_sym, tail)
                if method:
                    return method.id
            return None

        # 1. Same file top-level symbol
        if name in self.file_symbols.get(file_path, {}):
            return self.file_symbols[file_path][name].id

        # 2. Imported symbol binding
        if name in self.symbol_bindings.get(file_path, {}):
            return self.symbol_bindings[file_path][name]

        # 3. Same-package files (Java / Go)
        for peer in self._same_package_files(file_path, language):
            if name in self.file_symbols.get(peer, {}):
                return self.file_symbols[peer][name].id

        return None

    def _lookup_method(
        self,
        class_id: str,
        method_name: str,
        skip_self: bool = False,
        visited: Optional[Set[str]] = None,
    ) -> Optional[Symbol]:
        if visited is None:
            visited = set()
        if class_id in visited:
            return None
        visited.add(class_id)

        if not skip_self:
            methods = self.class_methods.get(class_id, {})
            if method_name in methods:
                return methods[method_name]

        for base_id in self.class_bases.get(class_id, []):
            found = self._lookup_method(base_id, method_name, skip_self=False, visited=visited)
            if found is not None:
                return found
        return None

    def _resolve_reference(
        self,
        file_path: str,
        language: str,
        ref: RawReference,
    ) -> Optional[Tuple[str, str]]:
        # Direct (unqualified or dotted) reference without a separate receiver
        if ref.receiver is None:
            target_id = self._resolve_type_or_symbol(file_path, language, ref.target_name)
            if target_id is None:
                return None
            relation = ref.relation
            target_sym = self.symbols_by_id.get(target_id)
            if relation == "calls" and target_sym and target_sym.kind in ("class", "struct"):
                relation = "instantiates"
            return (relation, target_id)

        # Receiver-based call: `self.m()`, `this.m()`, `super.m()`, `mod.fn()`, `obj.m()`
        # 1. self / this / super
        if ref.receiver in ("self", "this", "super") and ref.receiver_type:
            class_id = f"{file_path}::{ref.receiver_type}"
            method = self._lookup_method(
                class_id,
                ref.target_name,
                skip_self=(ref.receiver == "super"),
            )
            if method is not None:
                return (ref.relation, method.id)
            return None

        # 2. Module / package alias call: `mod.func()` or `mod.Class()`
        if ref.receiver in self.module_bindings.get(file_path, {}):
            for target_file in self.module_bindings[file_path][ref.receiver]:
                if ref.target_name in self.file_symbols.get(target_file, {}):
                    sym = self.file_symbols[target_file][ref.target_name]
                    rel = "instantiates" if (ref.relation == "calls" and sym.kind in ("class", "struct")) else ref.relation
                    return (rel, sym.id)

        # 3. Known receiver type (from type annotation or local instantiation)
        if ref.receiver_type:
            class_id = self._resolve_type_or_symbol(file_path, language, ref.receiver_type)
            if class_id:
                method = self._lookup_method(class_id, ref.target_name)
                if method is not None:
                    return (ref.relation, method.id)

        # 4. Static method call on a class name: `MyClass.from_dict()`
        recv_class_id = self._resolve_type_or_symbol(file_path, language, ref.receiver)
        if recv_class_id:
            method = self._lookup_method(recv_class_id, ref.target_name)
            if method is not None:
                return (ref.relation, method.id)

        return None
