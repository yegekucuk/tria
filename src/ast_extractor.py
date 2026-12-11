"""Multi-language AST extraction built on tree-sitter."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import tree_sitter as ts

from src.data_models import ImportRef, RawReference, Symbol


@dataclass
class ExtractionResult:
    """Symbols, imports, and unresolved references extracted from a single file."""
    symbols: List[Symbol] = field(default_factory=list)
    imports: List[ImportRef] = field(default_factory=list)
    references: List[RawReference] = field(default_factory=list)
    package: Optional[str] = None


def _load_language(module_name: str, attr: str = "language") -> Optional[ts.Language]:
    """Safely load a tree-sitter grammar if installed."""
    try:
        mod = __import__(module_name)
        lang_fn = getattr(mod, attr)
        return ts.Language(lang_fn())
    except Exception:
        return None


_LANGUAGE_CACHE: Dict[str, Optional[ts.Language]] = {}


def get_ts_language(lang_key: str) -> Optional[ts.Language]:
    """Return cached tree-sitter Language for a language key."""
    if lang_key in _LANGUAGE_CACHE:
        return _LANGUAGE_CACHE[lang_key]

    loaders: Dict[str, Tuple[str, str]] = {
        "python": ("tree_sitter_python", "language"),
        "javascript": ("tree_sitter_javascript", "language"),
        "typescript": ("tree_sitter_typescript", "language_typescript"),
        "tsx": ("tree_sitter_typescript", "language_tsx"),
        "java": ("tree_sitter_java", "language"),
        "go": ("tree_sitter_go", "language"),
    }
    spec = loaders.get(lang_key)
    lang = _load_language(spec[0], spec[1]) if spec else None
    _LANGUAGE_CACHE[lang_key] = lang
    return lang


class BaseTreeSitterExtractor:
    """Base class for language-specific tree-sitter symbol & reference extractors."""

    lang_key: str = ""

    def __init__(self, lang_key: Optional[str] = None):
        self.lang_key = lang_key or self.lang_key

    def extract(self, file_path: str, content: str) -> ExtractionResult:
        language = get_ts_language(self.lang_key)
        if language is None or not content:
            return ExtractionResult()

        source_bytes = content.encode("utf-8", errors="replace")
        parser = ts.Parser(language)
        tree = parser.parse(source_bytes)
        result = ExtractionResult()
        self._extract_tree(file_path, source_bytes, tree.root_node, result)
        return result

    def _text(self, source_bytes: bytes, node: Optional[ts.Node]) -> str:
        if node is None:
            return ""
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _normalize_ws(self, text: str) -> str:
        return " ".join(text.split())

    def _normalize_params(self, text: str) -> str:
        s = self._normalize_ws(text)
        return s.replace("( ", "(").replace(" )", ")").replace(" ,", ",")

    def _truncate(self, text: str, max_len: int = 120) -> str:
        if len(text) <= max_len:
            return text
        return text[: max_len - 3].rstrip() + "..."

    def _clean_doc_comment(self, raw: str) -> Optional[str]:
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("/**"):
                s = s[3:].strip()
            elif s.startswith("/*"):
                s = s[2:].strip()
            if s.endswith("*/"):
                s = s[:-2].strip()
            if s.startswith("///"):
                s = s[3:].strip()
            elif s.startswith("//"):
                s = s[2:].strip()
            elif s.startswith("*"):
                s = s[1:].strip()
            if s:
                return self._truncate(self._normalize_ws(s))
        return None

    def _extract_leading_comment(
        self,
        source_bytes: bytes,
        node: ts.Node,
        wrapper_types: Tuple[str, ...] = (),
    ) -> Optional[str]:
        comment_types = ("comment", "line_comment", "block_comment")
        target: Optional[ts.Node] = node
        while target is not None:
            prev = target.prev_named_sibling
            if prev is not None and prev.type in comment_types:
                if target.start_point[0] - prev.end_point[0] <= 1:
                    comments = [prev]
                    cur = prev
                    while cur.prev_named_sibling is not None:
                        p2 = cur.prev_named_sibling
                        if p2.type in comment_types and cur.start_point[0] - p2.end_point[0] <= 1:
                            if not self._text(source_bytes, p2).lstrip().startswith("/*"):
                                comments.append(p2)
                                cur = p2
                                continue
                        break
                    comments.reverse()
                    raw = "\n".join(self._text(source_bytes, c) for c in comments)
                    cleaned = self._clean_doc_comment(raw)
                    if cleaned:
                        return cleaned
            parent = target.parent
            if parent is not None and parent.type in wrapper_types:
                target = parent
            else:
                break
        return None

    def _extract_tree(
        self,
        file_path: str,
        source_bytes: bytes,
        root: ts.Node,
        result: ExtractionResult,
    ) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Python Extractor
# ---------------------------------------------------------------------------

class PythonExtractor(BaseTreeSitterExtractor):
    lang_key = "python"

    def _extract_tree(
        self,
        file_path: str,
        source_bytes: bytes,
        root: ts.Node,
        result: ExtractionResult,
    ) -> None:
        self._walk(
            node=root,
            file_path=file_path,
            source_bytes=source_bytes,
            result=result,
            current_source=file_path,
            current_class=None,
            var_types={},
            class_fields={},
        )

    def _extract_type_names(self, source_bytes: bytes, type_node: Optional[ts.Node]) -> List[str]:
        if type_node is None:
            return []
        names: List[str] = []

        def visit(n: ts.Node) -> None:
            if n.type == "identifier":
                names.append(self._text(source_bytes, n))
            elif n.type == "attribute":
                names.append(self._text(source_bytes, n))
            else:
                for child in n.children:
                    visit(child)

        visit(type_node)
        return names

    def _primary_type_name(self, source_bytes: bytes, type_node: Optional[ts.Node]) -> Optional[str]:
        names = self._extract_type_names(source_bytes, type_node)
        wrappers = {"Optional", "List", "Sequence", "Iterable", "Set", "FrozenSet", "Tuple", "Union"}
        for name in names:
            short = name.split(".")[-1]
            if short not in wrappers:
                return name
        return names[0] if names else None

    def _extract_python_docstring(self, source_bytes: bytes, body: Optional[ts.Node]) -> Optional[str]:
        if body is None:
            return None
        for child in body.named_children:
            if child.type == "comment":
                continue
            if child.type == "expression_statement":
                expr = child.named_children[0] if child.named_children else None
                if expr is not None and expr.type == "string":
                    raw = self._text(source_bytes, expr).strip()
                    i = 0
                    while i < len(raw) and raw[i] in "rRuUfFbB":
                        i += 1
                    raw = raw[i:]
                    if raw.startswith('"""') and raw.endswith('"""') and len(raw) >= 6:
                        raw = raw[3:-3]
                    elif raw.startswith("'''") and raw.endswith("'''") and len(raw) >= 6:
                        raw = raw[3:-3]
                    elif (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
                        raw = raw[1:-1]
                    for line in raw.splitlines():
                        s = self._normalize_ws(line)
                        if s:
                            return self._truncate(s)
            break
        return None

    def _extract_python_signature(self, source_bytes: bytes, node: ts.Node, func_name: str) -> str:
        params_node = node.child_by_field_name("parameters")
        param_parts: List[str] = []
        if params_node is not None:
            for child in params_node.children:
                if child.type in ("(", ")", ",", "comment"):
                    continue
                ptxt = self._normalize_ws(self._text(source_bytes, child))
                if not ptxt:
                    continue
                if not param_parts and (ptxt in ("self", "cls") or ptxt.startswith("self:") or ptxt.startswith("cls:")):
                    continue
                param_parts.append(ptxt)
        sig = f"{func_name}({', '.join(param_parts)})"
        ret_node = node.child_by_field_name("return_type")
        if ret_node is not None:
            ret_txt = self._normalize_ws(self._text(source_bytes, ret_node))
            if ret_txt:
                sig = f"{sig} -> {ret_txt}"
        return self._truncate(sig)

    def _handle_import(self, source_bytes: bytes, node: ts.Node, result: ExtractionResult) -> None:
        if node.type == "import_statement":
            for child in node.children:
                if child.type == "dotted_name":
                    mod = self._text(source_bytes, child)
                    result.imports.append(ImportRef(module=mod, alias=mod.split(".")[0]))
                elif child.type == "aliased_import":
                    name_node = child.child_by_field_name("name")
                    alias_node = child.child_by_field_name("alias")
                    mod = self._text(source_bytes, name_node)
                    alias = self._text(source_bytes, alias_node) or mod.split(".")[0]
                    result.imports.append(ImportRef(module=mod, alias=alias))
        elif node.type == "import_from_statement":
            mod_node = node.child_by_field_name("module_name")
            is_relative = False
            level = 0
            module_name = ""
            if mod_node is not None:
                if mod_node.type == "relative_import":
                    is_relative = True
                    for c in mod_node.children:
                        if c.type == "import_prefix":
                            level = len(self._text(source_bytes, c))
                        elif c.type == "dotted_name":
                            module_name = self._text(source_bytes, c)
                else:
                    module_name = self._text(source_bytes, mod_node)

            names: List[Tuple[str, str]] = []
            for child in node.children:
                if child == mod_node:
                    continue
                if child.type == "dotted_name":
                    orig = self._text(source_bytes, child)
                    names.append((orig, orig))
                elif child.type == "aliased_import":
                    orig = self._text(source_bytes, child.child_by_field_name("name"))
                    alias = self._text(source_bytes, child.child_by_field_name("alias")) or orig
                    names.append((orig, alias))
                elif child.type == "wildcard_import":
                    names.append(("*", "*"))

            result.imports.append(
                ImportRef(
                    module=module_name,
                    names=names,
                    is_relative=is_relative,
                    level=level,
                )
            )

    def _walk(
        self,
        node: ts.Node,
        file_path: str,
        source_bytes: bytes,
        result: ExtractionResult,
        current_source: str,
        current_class: Optional[str],
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> None:
        ntype = node.type

        if ntype in ("import_statement", "import_from_statement"):
            self._handle_import(source_bytes, node, result)
            return

        if ntype == "class_definition":
            name_node = node.child_by_field_name("name")
            class_name = self._text(source_bytes, name_node)
            if not class_name:
                return
            class_id = f"{file_path}::{class_name}"
            body = node.child_by_field_name("body")
            result.symbols.append(
                Symbol(
                    id=class_id,
                    name=class_name,
                    kind="class",
                    file_path=file_path,
                    parent=current_class,
                    line=node.start_point[0] + 1,
                    docstring=self._extract_python_docstring(source_bytes, body),
                )
            )
            class_fields.setdefault(class_name, {})

            # Superclasses -> inherits
            supers = node.child_by_field_name("superclasses")
            if supers is not None:
                for arg in supers.children:
                    if arg.type in ("identifier", "attribute"):
                        result.references.append(
                            RawReference(
                                source=class_id,
                                relation="inherits",
                                target_name=self._text(source_bytes, arg),
                            )
                        )
                    elif arg.type == "subscript":
                        val = arg.child_by_field_name("value")
                        if val is not None:
                            result.references.append(
                                RawReference(
                                    source=class_id,
                                    relation="inherits",
                                    target_name=self._text(source_bytes, val),
                                )
                            )

            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(
                    node=body,
                    file_path=file_path,
                    source_bytes=source_bytes,
                    result=result,
                    current_source=class_id,
                    current_class=class_name,
                    var_types=dict(var_types),
                    class_fields=class_fields,
                )
            return

        if ntype == "function_definition":
            name_node = node.child_by_field_name("name")
            func_name = self._text(source_bytes, name_node)
            if not func_name:
                return
            if current_class:
                func_id = f"{file_path}::{current_class}.{func_name}"
                kind = "method"
            else:
                func_id = f"{file_path}::{func_name}"
                kind = "function"

            body = node.child_by_field_name("body")
            result.symbols.append(
                Symbol(
                    id=func_id,
                    name=func_name,
                    kind=kind,
                    file_path=file_path,
                    parent=current_class,
                    line=node.start_point[0] + 1,
                    signature=self._extract_python_signature(source_bytes, node, func_name),
                    docstring=self._extract_python_docstring(source_bytes, body),
                )
            )

            local_vars = dict(var_types)

            # Parameter type annotations
            params = node.child_by_field_name("parameters")
            if params is not None:
                for p in params.children:
                    if p.type in ("typed_parameter", "typed_default_parameter"):
                        type_node = p.child_by_field_name("type")
                        for tname in self._extract_type_names(source_bytes, type_node):
                            result.references.append(
                                RawReference(source=func_id, relation="uses_type", target_name=tname)
                            )
                        # Track param local type
                        pname = None
                        for pc in p.children:
                            if pc.type == "identifier":
                                pname = self._text(source_bytes, pc)
                                break
                        primary_t = self._primary_type_name(source_bytes, type_node)
                        if pname and primary_t:
                            local_vars[pname] = primary_t

            # Return type annotation
            ret_type = node.child_by_field_name("return_type")
            if ret_type is not None:
                for tname in self._extract_type_names(source_bytes, ret_type):
                    result.references.append(
                        RawReference(source=func_id, relation="uses_type", target_name=tname)
                    )

            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(
                    node=body,
                    file_path=file_path,
                    source_bytes=source_bytes,
                    result=result,
                    current_source=func_id,
                    current_class=current_class,
                    var_types=local_vars,
                    class_fields=class_fields,
                )
            return

        if ntype == "assignment":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            type_node = node.child_by_field_name("type")

            if type_node is not None:
                for tname in self._extract_type_names(source_bytes, type_node):
                    result.references.append(
                        RawReference(source=current_source, relation="uses_type", target_name=tname)
                    )
                primary_t = self._primary_type_name(source_bytes, type_node)
                if primary_t and left is not None:
                    left_txt = self._text(source_bytes, left)
                    if left.type == "identifier":
                        var_types[left_txt] = primary_t
                        if current_class and current_source == f"{file_path}::{current_class}":
                            class_fields.setdefault(current_class, {})[left_txt] = primary_t
                    elif left.type == "attribute" and left_txt.startswith("self.") and current_class:
                        attr_name = left_txt[5:]
                        class_fields.setdefault(current_class, {})[attr_name] = primary_t

            # Track `x = SomeClass(...)` or `self.x = SomeClass(...)`
            if left is not None and right is not None and right.type == "call":
                callee = right.child_by_field_name("function")
                if callee is not None and callee.type in ("identifier", "attribute"):
                    callee_txt = self._text(source_bytes, callee)
                    left_txt = self._text(source_bytes, left)
                    if left.type == "identifier":
                        var_types[left_txt] = callee_txt
                    elif left.type == "attribute" and left_txt.startswith("self.") and current_class:
                        attr_name = left_txt[5:]
                        class_fields.setdefault(current_class, {})[attr_name] = callee_txt

        if ntype == "call":
            func_node = node.child_by_field_name("function")
            if func_node is not None:
                if func_node.type == "identifier":
                    result.references.append(
                        RawReference(
                            source=current_source,
                            relation="calls",
                            target_name=self._text(source_bytes, func_node),
                        )
                    )
                elif func_node.type == "attribute":
                    obj_node = func_node.child_by_field_name("object")
                    attr_node = func_node.child_by_field_name("attribute")
                    obj_txt = self._text(source_bytes, obj_node)
                    attr_txt = self._text(source_bytes, attr_node)
                    if attr_txt:
                        receiver = obj_txt
                        receiver_type: Optional[str] = None
                        if obj_txt == "self" and current_class:
                            receiver = "self"
                            receiver_type = current_class
                        elif obj_txt.startswith("super("):
                            receiver = "super"
                            receiver_type = current_class
                        elif obj_txt.startswith("self.") and current_class:
                            field_name = obj_txt[5:]
                            receiver_type = class_fields.get(current_class, {}).get(field_name)
                        elif obj_txt in var_types:
                            receiver_type = var_types[obj_txt]

                        result.references.append(
                            RawReference(
                                source=current_source,
                                relation="calls",
                                target_name=attr_txt,
                                receiver=receiver,
                                receiver_type=receiver_type,
                            )
                        )

        for child in node.children:
            self._walk(
                node=child,
                file_path=file_path,
                source_bytes=source_bytes,
                result=result,
                current_source=current_source,
                current_class=current_class,
                var_types=var_types,
                class_fields=class_fields,
            )


# ---------------------------------------------------------------------------
# JavaScript / TypeScript Extractor
# ---------------------------------------------------------------------------

class JSBaseExtractor(BaseTreeSitterExtractor):
    lang_key = "javascript"

    def _extract_tree(
        self,
        file_path: str,
        source_bytes: bytes,
        root: ts.Node,
        result: ExtractionResult,
    ) -> None:
        self._walk(
            node=root,
            file_path=file_path,
            source_bytes=source_bytes,
            result=result,
            current_source=file_path,
            current_class=None,
            var_types={},
            class_fields={},
        )

    def _strip_quotes(self, text: str) -> str:
        return text.strip().strip("'\"`")

    def _extract_type_names(self, source_bytes: bytes, node: Optional[ts.Node]) -> List[str]:
        if node is None:
            return []
        names: List[str] = []

        def visit(n: ts.Node) -> None:
            if n.type in ("type_identifier", "nested_type_identifier"):
                names.append(self._text(source_bytes, n))
            else:
                for child in n.children:
                    visit(child)

        visit(node)
        return names

    def _handle_import(self, source_bytes: bytes, node: ts.Node, result: ExtractionResult) -> None:
        source_node = node.child_by_field_name("source")
        if source_node is None:
            return
        mod = self._strip_quotes(self._text(source_bytes, source_node))
        is_relative = mod.startswith(".")
        names: List[Tuple[str, str]] = []
        alias: Optional[str] = None

        def collect(n: ts.Node) -> None:
            nonlocal alias
            if n.type == "import_clause":
                for c in n.children:
                    if c.type == "identifier":
                        name = self._text(source_bytes, c)
                        names.append(("default", name))
                    else:
                        collect(c)
            elif n.type == "namespace_import":
                for c in n.children:
                    if c.type == "identifier":
                        alias = self._text(source_bytes, c)
            elif n.type == "named_imports":
                for c in n.children:
                    if c.type == "import_specifier":
                        orig = self._text(source_bytes, c.child_by_field_name("name"))
                        al = self._text(source_bytes, c.child_by_field_name("alias")) or orig
                        if orig:
                            names.append((orig, al))
            elif n.type == "export_clause":
                for c in n.children:
                    if c.type == "export_specifier":
                        orig = self._text(source_bytes, c.child_by_field_name("name"))
                        al = self._text(source_bytes, c.child_by_field_name("alias")) or orig
                        if orig:
                            names.append((orig, al))

        for child in node.children:
            collect(child)

        result.imports.append(
            ImportRef(module=mod, names=names, alias=alias, is_relative=is_relative)
        )

    def _extract_js_signature(self, source_bytes: bytes, func_node: ts.Node, name: str) -> str:
        params_node = func_node.child_by_field_name("parameters")
        if params_node is not None:
            params_txt = self._normalize_params(self._text(source_bytes, params_node))
        else:
            param_node = func_node.child_by_field_name("parameter")
            if param_node is not None:
                params_txt = f"({self._normalize_ws(self._text(source_bytes, param_node))})"
            else:
                params_txt = "()"
        sig = f"{name}{params_txt}"
        ret_node = func_node.child_by_field_name("return_type")
        if ret_node is not None:
            ret_txt = self._normalize_ws(self._text(source_bytes, ret_node))
            if ret_txt:
                if not ret_txt.startswith(":"):
                    ret_txt = f": {ret_txt}"
                sig = f"{sig}{ret_txt}"
        return self._truncate(sig)

    def _handle_class_or_interface(
        self,
        node: ts.Node,
        file_path: str,
        source_bytes: bytes,
        result: ExtractionResult,
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> None:
        name_node = node.child_by_field_name("name")
        cname = self._text(source_bytes, name_node)
        if not cname:
            return
        kind = "interface" if node.type == "interface_declaration" else "class"
        cid = f"{file_path}::{cname}"
        result.symbols.append(
            Symbol(
                id=cid,
                name=cname,
                kind=kind,
                file_path=file_path,
                line=node.start_point[0] + 1,
                docstring=self._extract_leading_comment(source_bytes, node, ("export_statement",)),
            )
        )
        class_fields.setdefault(cname, {})

        # Heritage: extends / implements
        for child in node.children:
            if child.type in ("class_heritage", "extends_type_clause"):
                for sub in child.children:
                    if sub.type == "extends_clause":
                        val = sub.child_by_field_name("value")
                        if val is not None:
                            result.references.append(
                                RawReference(source=cid, relation="inherits", target_name=self._text(source_bytes, val))
                            )
                        else:
                            for tname in self._extract_type_names(source_bytes, sub):
                                result.references.append(
                                    RawReference(source=cid, relation="inherits", target_name=tname)
                                )
                    elif sub.type == "implements_clause":
                        for tname in self._extract_type_names(source_bytes, sub):
                            result.references.append(
                                RawReference(source=cid, relation="implements", target_name=tname)
                            )
                    elif child.type == "extends_type_clause" and sub.type in ("type_identifier", "generic_type", "nested_type_identifier"):
                        for tname in self._extract_type_names(source_bytes, sub):
                            result.references.append(
                                RawReference(source=cid, relation="inherits", target_name=tname)
                            )

        body = node.child_by_field_name("body")
        if body is not None:
            self._walk(
                node=body,
                file_path=file_path,
                source_bytes=source_bytes,
                result=result,
                current_source=cid,
                current_class=cname,
                var_types=dict(var_types),
                class_fields=class_fields,
            )

    def _collect_param_and_return_types(
        self,
        node: ts.Node,
        source_bytes: bytes,
        func_id: str,
        result: ExtractionResult,
        local_vars: Dict[str, str],
    ) -> None:
        params = node.child_by_field_name("parameters")
        if params is not None:
            for p in params.children:
                if p.type in ("required_parameter", "optional_parameter"):
                    pat = p.child_by_field_name("pattern")
                    t_ann = p.child_by_field_name("type")
                    tnames = self._extract_type_names(source_bytes, t_ann)
                    for tn in tnames:
                        result.references.append(
                            RawReference(source=func_id, relation="uses_type", target_name=tn)
                        )
                    if pat is not None and tnames:
                        local_vars[self._text(source_bytes, pat)] = tnames[0]

        ret = node.child_by_field_name("return_type")
        if ret is not None:
            for tn in self._extract_type_names(source_bytes, ret):
                result.references.append(
                    RawReference(source=func_id, relation="uses_type", target_name=tn)
                )

    def _walk(
        self,
        node: ts.Node,
        file_path: str,
        source_bytes: bytes,
        result: ExtractionResult,
        current_source: str,
        current_class: Optional[str],
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> None:
        ntype = node.type

        if ntype == "import_statement":
            self._handle_import(source_bytes, node, result)
            return

        if ntype == "export_statement" and node.child_by_field_name("source") is not None:
            self._handle_import(source_bytes, node, result)
            return

        if ntype in ("class_declaration", "interface_declaration"):
            self._handle_class_or_interface(node, file_path, source_bytes, result, var_types, class_fields)
            return

        if ntype == "function_declaration":
            name_node = node.child_by_field_name("name")
            fname = self._text(source_bytes, name_node)
            if not fname:
                return
            fid = f"{file_path}::{fname}"
            result.symbols.append(
                Symbol(
                    id=fid,
                    name=fname,
                    kind="function",
                    file_path=file_path,
                    line=node.start_point[0] + 1,
                    signature=self._extract_js_signature(source_bytes, node, fname),
                    docstring=self._extract_leading_comment(source_bytes, node, ("export_statement",)),
                )
            )
            local_vars = dict(var_types)
            self._collect_param_and_return_types(node, source_bytes, fid, result, local_vars)
            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(body, file_path, source_bytes, result, fid, current_class, local_vars, class_fields)
            return

        if ntype == "method_definition":
            name_node = node.child_by_field_name("name")
            mname = self._text(source_bytes, name_node)
            if not mname:
                return
            fid = f"{file_path}::{current_class}.{mname}" if current_class else f"{file_path}::{mname}"
            result.symbols.append(
                Symbol(
                    id=fid,
                    name=mname,
                    kind="method",
                    file_path=file_path,
                    parent=current_class,
                    line=node.start_point[0] + 1,
                    signature=self._extract_js_signature(source_bytes, node, mname),
                    docstring=self._extract_leading_comment(source_bytes, node),
                )
            )
            local_vars = dict(var_types)
            self._collect_param_and_return_types(node, source_bytes, fid, result, local_vars)
            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(body, file_path, source_bytes, result, fid, current_class, local_vars, class_fields)
            return

        if ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            t_ann = node.child_by_field_name("type")
            vname = self._text(source_bytes, name_node)

            if t_ann is not None:
                tnames = self._extract_type_names(source_bytes, t_ann)
                for tn in tnames:
                    result.references.append(
                        RawReference(source=current_source, relation="uses_type", target_name=tn)
                    )
                if vname and tnames:
                    var_types[vname] = tnames[0]

            # Handle CommonJS require('...')
            if val_node is not None and val_node.type == "call_expression":
                fn = val_node.child_by_field_name("function")
                if fn is not None and self._text(source_bytes, fn) == "require":
                    args = val_node.child_by_field_name("arguments")
                    if args is not None:
                        for arg in args.children:
                            if arg.type == "string":
                                mod = self._strip_quotes(self._text(source_bytes, arg))
                                result.imports.append(
                                    ImportRef(
                                        module=mod,
                                        alias=vname if name_node and name_node.type == "identifier" else None,
                                        is_relative=mod.startswith("."),
                                    )
                                )
                                return

            # Arrow function or function expression assigned to a variable
            if val_node is not None and val_node.type in ("arrow_function", "function_expression", "function"):
                if vname and name_node is not None and name_node.type == "identifier":
                    fid = f"{file_path}::{vname}"
                    result.symbols.append(
                        Symbol(
                            id=fid,
                            name=vname,
                            kind="function",
                            file_path=file_path,
                            line=node.start_point[0] + 1,
                            signature=self._extract_js_signature(source_bytes, val_node, vname),
                            docstring=self._extract_leading_comment(
                                source_bytes,
                                node,
                                ("lexical_declaration", "variable_declaration", "export_statement"),
                            ),
                        )
                    )
                    local_vars = dict(var_types)
                    self._collect_param_and_return_types(val_node, source_bytes, fid, result, local_vars)
                    body = val_node.child_by_field_name("body")
                    if body is not None:
                        self._walk(body, file_path, source_bytes, result, fid, current_class, local_vars, class_fields)
                    return

            # Track `const x = new Foo()`
            if val_node is not None and val_node.type == "new_expression" and vname:
                ctor = val_node.child_by_field_name("constructor")
                if ctor is not None:
                    var_types[vname] = self._text(source_bytes, ctor)

        if ntype == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None:
                result.references.append(
                    RawReference(
                        source=current_source,
                        relation="instantiates",
                        target_name=self._text(source_bytes, ctor),
                    )
                )

        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    result.references.append(
                        RawReference(
                            source=current_source,
                            relation="calls",
                            target_name=self._text(source_bytes, fn),
                        )
                    )
                elif fn.type == "member_expression":
                    obj = fn.child_by_field_name("object")
                    prop = fn.child_by_field_name("property")
                    obj_txt = self._text(source_bytes, obj)
                    prop_txt = self._text(source_bytes, prop)
                    if prop_txt:
                        receiver = obj_txt
                        receiver_type: Optional[str] = None
                        if obj_txt == "this" and current_class:
                            receiver = "this"
                            receiver_type = current_class
                        elif obj_txt == "super" and current_class:
                            receiver = "super"
                            receiver_type = current_class
                        elif obj_txt in var_types:
                            receiver_type = var_types[obj_txt]
                        result.references.append(
                            RawReference(
                                source=current_source,
                                relation="calls",
                                target_name=prop_txt,
                                receiver=receiver,
                                receiver_type=receiver_type,
                            )
                        )

        for child in node.children:
            self._walk(
                node=child,
                file_path=file_path,
                source_bytes=source_bytes,
                result=result,
                current_source=current_source,
                current_class=current_class,
                var_types=var_types,
                class_fields=class_fields,
            )


class TypeScriptExtractor(JSBaseExtractor):
    lang_key = "typescript"


class TSXExtractor(JSBaseExtractor):
    lang_key = "tsx"


# ---------------------------------------------------------------------------
# Java Extractor
# ---------------------------------------------------------------------------

class JavaExtractor(BaseTreeSitterExtractor):
    lang_key = "java"

    def _extract_tree(
        self,
        file_path: str,
        source_bytes: bytes,
        root: ts.Node,
        result: ExtractionResult,
    ) -> None:
        self._walk(
            node=root,
            file_path=file_path,
            source_bytes=source_bytes,
            result=result,
            current_source=file_path,
            current_class=None,
            var_types={},
            class_fields={},
        )

    def _extract_type_names(self, source_bytes: bytes, node: Optional[ts.Node]) -> List[str]:
        if node is None:
            return []
        names: List[str] = []

        def visit(n: ts.Node) -> None:
            if n.type in ("type_identifier", "scoped_type_identifier"):
                names.append(self._text(source_bytes, n))
            else:
                for child in n.children:
                    visit(child)

        visit(node)
        return names

    def _extract_java_signature(self, source_bytes: bytes, node: ts.Node, name: str) -> str:
        params_node = node.child_by_field_name("parameters")
        params_txt = self._normalize_params(self._text(source_bytes, params_node)) if params_node is not None else "()"
        sig = f"{name}{params_txt}"
        ret_node = node.child_by_field_name("type")
        if ret_node is not None:
            ret_txt = self._normalize_ws(self._text(source_bytes, ret_node))
            if ret_txt and ret_txt != "void":
                sig = f"{sig} -> {ret_txt}"
        return self._truncate(sig)

    def _walk(
        self,
        node: ts.Node,
        file_path: str,
        source_bytes: bytes,
        result: ExtractionResult,
        current_source: str,
        current_class: Optional[str],
        var_types: Dict[str, str],
        class_fields: Dict[str, Dict[str, str]],
    ) -> None:
        ntype = node.type

        if ntype == "package_declaration":
            for child in node.children:
                if child.type in ("scoped_identifier", "identifier"):
                    result.package = self._text(source_bytes, child)
            return

        if ntype == "import_declaration":
            is_wildcard = any(c.type == "asterisk" for c in node.children)
            for child in node.children:
                if child.type in ("scoped_identifier", "identifier"):
                    full = self._text(source_bytes, child)
                    if is_wildcard:
                        result.imports.append(ImportRef(module=full, names=[("*", "*")]))
                    else:
                        parts = full.rsplit(".", 1)
                        if len(parts) == 2:
                            result.imports.append(ImportRef(module=parts[0], names=[(parts[1], parts[1])]))
                        else:
                            result.imports.append(ImportRef(module=full))
            return

        if ntype in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
            name_node = node.child_by_field_name("name")
            cname = self._text(source_bytes, name_node)
            if not cname:
                return
            kind = "interface" if ntype == "interface_declaration" else "class"
            cid = f"{file_path}::{cname}"
            result.symbols.append(
                Symbol(
                    id=cid,
                    name=cname,
                    kind=kind,
                    file_path=file_path,
                    line=node.start_point[0] + 1,
                    docstring=self._extract_leading_comment(source_bytes, node),
                )
            )
            class_fields.setdefault(cname, {})

            super_node = node.child_by_field_name("superclass")
            if super_node is not None:
                for tn in self._extract_type_names(source_bytes, super_node):
                    result.references.append(RawReference(source=cid, relation="inherits", target_name=tn))

            iface_node = node.child_by_field_name("interfaces")
            if iface_node is not None:
                for tn in self._extract_type_names(source_bytes, iface_node):
                    result.references.append(RawReference(source=cid, relation="implements", target_name=tn))

            # interface extends
            for child in node.children:
                if child.type == "extends_interfaces":
                    for tn in self._extract_type_names(source_bytes, child):
                        result.references.append(RawReference(source=cid, relation="inherits", target_name=tn))

            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(body, file_path, source_bytes, result, cid, cname, dict(var_types), class_fields)
            return

        if ntype == "field_declaration":
            type_node = node.child_by_field_name("type")
            tnames = self._extract_type_names(source_bytes, type_node)
            for tn in tnames:
                result.references.append(RawReference(source=current_source, relation="uses_type", target_name=tn))
            if tnames and current_class:
                for child in node.children:
                    if child.type == "variable_declarator":
                        vname = self._text(source_bytes, child.child_by_field_name("name"))
                        if vname:
                            class_fields.setdefault(current_class, {})[vname] = tnames[0]

        if ntype in ("method_declaration", "constructor_declaration"):
            name_node = node.child_by_field_name("name")
            mname = self._text(source_bytes, name_node)
            if not mname:
                return
            fid = f"{file_path}::{current_class}.{mname}" if current_class else f"{file_path}::{mname}"
            result.symbols.append(
                Symbol(
                    id=fid,
                    name=mname,
                    kind="method",
                    file_path=file_path,
                    parent=current_class,
                    line=node.start_point[0] + 1,
                    signature=self._extract_java_signature(source_bytes, node, mname),
                    docstring=self._extract_leading_comment(source_bytes, node),
                )
            )
            local_vars = dict(var_types)
            if current_class:
                local_vars.update(class_fields.get(current_class, {}))

            ret_node = node.child_by_field_name("type")
            for tn in self._extract_type_names(source_bytes, ret_node):
                result.references.append(RawReference(source=fid, relation="uses_type", target_name=tn))

            params = node.child_by_field_name("parameters")
            if params is not None:
                for p in params.children:
                    if p.type == "formal_parameter":
                        pt = p.child_by_field_name("type")
                        pn = p.child_by_field_name("name")
                        tnames = self._extract_type_names(source_bytes, pt)
                        for tn in tnames:
                            result.references.append(RawReference(source=fid, relation="uses_type", target_name=tn))
                        if pn is not None and tnames:
                            local_vars[self._text(source_bytes, pn)] = tnames[0]

            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(body, file_path, source_bytes, result, fid, current_class, local_vars, class_fields)
            return

        if ntype == "local_variable_declaration":
            type_node = node.child_by_field_name("type")
            tnames = self._extract_type_names(source_bytes, type_node)
            for tn in tnames:
                result.references.append(RawReference(source=current_source, relation="uses_type", target_name=tn))
            if tnames:
                for child in node.children:
                    if child.type == "variable_declarator":
                        vname = self._text(source_bytes, child.child_by_field_name("name"))
                        if vname:
                            var_types[vname] = tnames[0]

        if ntype == "object_creation_expression":
            type_node = node.child_by_field_name("type")
            for tn in self._extract_type_names(source_bytes, type_node):
                result.references.append(RawReference(source=current_source, relation="instantiates", target_name=tn))

        if ntype == "method_invocation":
            name_node = node.child_by_field_name("name")
            obj_node = node.child_by_field_name("object")
            mname = self._text(source_bytes, name_node)
            if mname:
                if obj_node is None:
                    result.references.append(
                        RawReference(
                            source=current_source,
                            relation="calls",
                            target_name=mname,
                            receiver="this" if current_class else None,
                            receiver_type=current_class,
                        )
                    )
                else:
                    obj_txt = self._text(source_bytes, obj_node)
                    receiver_type: Optional[str] = None
                    if obj_txt == "this":
                        receiver_type = current_class
                    elif obj_txt == "super":
                        receiver_type = current_class
                    elif obj_txt in var_types:
                        receiver_type = var_types[obj_txt]
                    result.references.append(
                        RawReference(
                            source=current_source,
                            relation="calls",
                            target_name=mname,
                            receiver=obj_txt,
                            receiver_type=receiver_type,
                        )
                    )

        for child in node.children:
            self._walk(child, file_path, source_bytes, result, current_source, current_class, var_types, class_fields)


# ---------------------------------------------------------------------------
# Go Extractor
# ---------------------------------------------------------------------------

class GoExtractor(BaseTreeSitterExtractor):
    lang_key = "go"

    def _extract_tree(
        self,
        file_path: str,
        source_bytes: bytes,
        root: ts.Node,
        result: ExtractionResult,
    ) -> None:
        self._walk(
            node=root,
            file_path=file_path,
            source_bytes=source_bytes,
            result=result,
            current_source=file_path,
            current_class=None,
            var_types={},
        )

    def _extract_type_names(self, source_bytes: bytes, node: Optional[ts.Node]) -> List[str]:
        if node is None:
            return []
        names: List[str] = []

        def visit(n: ts.Node) -> None:
            if n.type in ("type_identifier", "qualified_type"):
                names.append(self._text(source_bytes, n))
            else:
                for child in n.children:
                    visit(child)

        visit(node)
        return names

    def _extract_go_signature(self, source_bytes: bytes, node: ts.Node, name: str) -> str:
        params_node = node.child_by_field_name("parameters")
        params_txt = self._normalize_params(self._text(source_bytes, params_node)) if params_node is not None else "()"
        sig = f"{name}{params_txt}"
        res_node = node.child_by_field_name("result")
        if res_node is not None:
            res_txt = self._normalize_ws(self._text(source_bytes, res_node))
            if res_txt:
                sig = f"{sig} -> {res_txt}"
        return self._truncate(sig)

    def _walk(
        self,
        node: ts.Node,
        file_path: str,
        source_bytes: bytes,
        result: ExtractionResult,
        current_source: str,
        current_class: Optional[str],
        var_types: Dict[str, str],
    ) -> None:
        ntype = node.type

        if ntype == "package_clause":
            for c in node.children:
                if c.type == "package_identifier":
                    result.package = self._text(source_bytes, c)
            return

        if ntype == "import_spec":
            path_node = node.child_by_field_name("path")
            name_node = node.child_by_field_name("name")
            mod = self._text(source_bytes, path_node).strip('"')
            alias = self._text(source_bytes, name_node) or mod.rsplit("/", 1)[-1]
            if mod:
                result.imports.append(ImportRef(module=mod, alias=alias))
            return

        if ntype == "type_spec":
            name_node = node.child_by_field_name("name")
            type_node = node.child_by_field_name("type")
            tname = self._text(source_bytes, name_node)
            if tname and type_node is not None:
                kind = "struct" if type_node.type == "struct_type" else (
                    "interface" if type_node.type == "interface_type" else "class"
                )
                tid = f"{file_path}::{tname}"
                result.symbols.append(
                    Symbol(
                        id=tid,
                        name=tname,
                        kind=kind,
                        file_path=file_path,
                        line=node.start_point[0] + 1,
                        docstring=self._extract_leading_comment(source_bytes, node, ("type_declaration",)),
                    )
                )
                if type_node.type == "struct_type":
                    for child in type_node.children:
                        if child.type == "field_declaration_list":
                            for f in child.children:
                                if f.type == "field_declaration":
                                    fname = f.child_by_field_name("name")
                                    ftype = f.child_by_field_name("type")
                                    for tn in self._extract_type_names(source_bytes, ftype):
                                        rel = "inherits" if fname is None else "uses_type"
                                        result.references.append(RawReference(source=tid, relation=rel, target_name=tn))
                return

        if ntype in ("function_declaration", "method_declaration"):
            name_node = node.child_by_field_name("name")
            fname = self._text(source_bytes, name_node)
            if not fname:
                return
            recv_class: Optional[str] = None
            local_vars = dict(var_types)
            if ntype == "method_declaration":
                recv = node.child_by_field_name("receiver")
                if recv is not None:
                    for p in recv.children:
                        if p.type == "parameter_declaration":
                            pt = p.child_by_field_name("type")
                            pn = p.child_by_field_name("name")
                            tnames = self._extract_type_names(source_bytes, pt)
                            if tnames:
                                recv_class = tnames[0]
                                if pn is not None:
                                    local_vars[self._text(source_bytes, pn)] = recv_class

            fid = f"{file_path}::{recv_class}.{fname}" if recv_class else f"{file_path}::{fname}"
            result.symbols.append(
                Symbol(
                    id=fid,
                    name=fname,
                    kind="method" if recv_class else "function",
                    file_path=file_path,
                    parent=recv_class,
                    line=node.start_point[0] + 1,
                    signature=self._extract_go_signature(source_bytes, node, fname),
                    docstring=self._extract_leading_comment(source_bytes, node),
                )
            )

            params = node.child_by_field_name("parameters")
            if params is not None:
                for p in params.children:
                    if p.type == "parameter_declaration":
                        pt = p.child_by_field_name("type")
                        pn = p.child_by_field_name("name")
                        tnames = self._extract_type_names(source_bytes, pt)
                        for tn in tnames:
                            result.references.append(RawReference(source=fid, relation="uses_type", target_name=tn))
                        if pn is not None and tnames:
                            local_vars[self._text(source_bytes, pn)] = tnames[0]

            res_node = node.child_by_field_name("result")
            for tn in self._extract_type_names(source_bytes, res_node):
                result.references.append(RawReference(source=fid, relation="uses_type", target_name=tn))

            body = node.child_by_field_name("body")
            if body is not None:
                self._walk(body, file_path, source_bytes, result, fid, recv_class, local_vars)
            return

        if ntype == "short_var_declaration":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None:
                l_ids = [self._text(source_bytes, c) for c in left.children if c.type == "identifier"]
                r_exprs = [c for c in right.children if c.type != ","]
                if len(l_ids) == 1 and len(r_exprs) == 1:
                    r0 = r_exprs[0]
                    if r0.type == "composite_literal":
                        tnames = self._extract_type_names(source_bytes, r0.child_by_field_name("type"))
                        if tnames:
                            var_types[l_ids[0]] = tnames[0]
                    elif r0.type == "unary_expression":
                        for c in r0.children:
                            if c.type == "composite_literal":
                                tnames = self._extract_type_names(source_bytes, c.child_by_field_name("type"))
                                if tnames:
                                    var_types[l_ids[0]] = tnames[0]

        if ntype == "composite_literal":
            tnames = self._extract_type_names(source_bytes, node.child_by_field_name("type"))
            for tn in tnames:
                result.references.append(RawReference(source=current_source, relation="instantiates", target_name=tn))

        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    result.references.append(
                        RawReference(source=current_source, relation="calls", target_name=self._text(source_bytes, fn))
                    )
                elif fn.type == "selector_expression":
                    operand = fn.child_by_field_name("operand")
                    fld = fn.child_by_field_name("field")
                    op_txt = self._text(source_bytes, operand)
                    fld_txt = self._text(source_bytes, fld)
                    if fld_txt:
                        result.references.append(
                            RawReference(
                                source=current_source,
                                relation="calls",
                                target_name=fld_txt,
                                receiver=op_txt,
                                receiver_type=var_types.get(op_txt),
                            )
                        )

        for child in node.children:
            self._walk(child, file_path, source_bytes, result, current_source, current_class, var_types)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_EXTRACTORS: Dict[str, Callable[[], BaseTreeSitterExtractor]] = {
    "python": PythonExtractor,
    "javascript": JSBaseExtractor,
    "typescript": TypeScriptExtractor,
    "tsx": TSXExtractor,
    "java": JavaExtractor,
    "go": GoExtractor,
}


def get_extractor(language: str, path: Optional[Path] = None) -> Optional[BaseTreeSitterExtractor]:
    """Return a tree-sitter extractor for the given language/file path."""
    if path is not None and path.suffix.lower() == ".tsx":
        return TSXExtractor()
    factory = _EXTRACTORS.get(language)
    return factory() if factory else None
