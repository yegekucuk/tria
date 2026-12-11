import hashlib
from pathlib import Path
from datetime import datetime
from markdown_it import MarkdownIt

from src.ast_extractor import get_extractor
from src.data_models import Document

CODE_LANGUAGES = {"python", "javascript", "typescript", "java", "go"}


class BaseParser:
    """Base parser interface"""
    def parse(self, path: Path, content: str) -> Document:
        doc_id = hashlib.sha1(f"{path}{content}".encode()).hexdigest()[:16]
        lines = content.count('\n') + 1 if content else 0

        return Document(
            id=doc_id,
            path=path.as_posix(),
            language=self.get_language(path),
            size_bytes=len(content.encode()),
            lines=lines,
            content=content,
            meta={
                "last_modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat() if path.exists() else None
            }
        )

    def get_language(self, path: Path) -> str:
        return "unknown"


class CodeParser(BaseParser):
    """Tree-sitter backed parser for source code languages."""

    language_name: str = "unknown"

    def get_language(self, path: Path) -> str:
        return self.language_name

    def parse(self, path: Path, content: str) -> Document:
        doc = super().parse(path, content)
        extractor = get_extractor(self.language_name, path)
        if extractor is not None:
            extracted = extractor.extract(doc.path, content)
            classes = sorted({
                s.name for s in extracted.symbols if s.kind in ("class", "interface", "struct")
            })
            functions = sorted({
                s.name for s in extracted.symbols if s.kind in ("function", "method")
            })
            doc.meta.update({
                "classes": classes,
                "functions": functions,
                "symbols": extracted.symbols,
                "imports": extracted.imports,
                "references": extracted.references,
                "package": extracted.package,
            })
        else:
            doc.meta.update({
                "classes": [],
                "functions": [],
                "symbols": [],
                "imports": [],
                "references": [],
                "package": None,
            })
        return doc


class PythonParser(CodeParser):
    language_name = "python"


class JavaScriptParser(CodeParser):
    language_name = "javascript"


class TypeScriptParser(CodeParser):
    language_name = "typescript"


class JavaParser(CodeParser):
    language_name = "java"


class GoParser(CodeParser):
    language_name = "go"


class MarkdownParser(BaseParser):
    def get_language(self, path: Path) -> str:
        return "markdown"

    def parse(self, path: Path, content: str) -> Document:
        doc = super().parse(path, content)
        md = MarkdownIt()
        tokens = md.parse(content)
        headers = []
        for i, token in enumerate(tokens):
            if token.type == "heading_open":
                next_token = tokens[i + 1]
                if next_token.type == "inline":
                    headers.append(next_token.content)
        doc.meta["headers"] = headers
        doc.meta["content"] = content
        return doc


class DockerfileParser(BaseParser):
    def get_language(self, path: Path) -> str:
        return "dockerfile"

    def parse(self, path: Path, content: str) -> Document:
        doc = super().parse(path, content)
        image = None
        workdir = None
        entrypoint = None
        cmd = None
        env = {}
        for line in content.splitlines():
            line = line.strip()
            upper_line = line.upper()
            if upper_line.startswith('FROM ') and not image:
                image = line[5:].split(' AS ')[0].strip()
            elif upper_line.startswith('WORKDIR '):
                workdir = line[8:].strip()
            elif upper_line.startswith('ENTRYPOINT '):
                entrypoint = line[11:].strip()
            elif upper_line.startswith('CMD '):
                cmd = line[4:].strip()
            elif upper_line.startswith('ENV '):
                env_part = line[4:].strip()
                if '=' in env_part:
                    key, value = env_part.split('=', 1)
                    env[key.strip()] = value.strip()
                else:
                    parts = env_part.split(None, 1)
                    if len(parts) == 2:
                        env[parts[0]] = parts[1]
        doc.meta["image"] = image
        doc.meta["workdir"] = workdir
        doc.meta["entrypoint"] = entrypoint
        doc.meta["cmd"] = cmd
        doc.meta["env"] = env
        return doc


class LicenseParser(BaseParser):
    def get_language(self, path: Path) -> str:
        return "license"

    def parse(self, path, content):
        doc = super().parse(path, content)
        doc.meta["header"] = content.splitlines()[0].strip() if content.splitlines() else ""
        return doc


class TextParser(BaseParser):
    def get_language(self, path: Path) -> str:
        return "text"


class UnknownParser(BaseParser):
    def get_language(self, path: Path) -> str:
        return "unknown"


def get_parser(path: Path) -> BaseParser:
    """Returns appropriate parser based on file extension"""
    if path.name == "Dockerfile":
        return DockerfileParser()
    elif path.name == "LICENSE":
        return LicenseParser()

    ext = path.suffix.lower()
    parsers = {
        '.py': PythonParser(),
        '.js': JavaScriptParser(),
        '.jsx': JavaScriptParser(),
        '.mjs': JavaScriptParser(),
        '.cjs': JavaScriptParser(),
        '.ts': TypeScriptParser(),
        '.tsx': TypeScriptParser(),
        '.mts': TypeScriptParser(),
        '.cts': TypeScriptParser(),
        '.java': JavaParser(),
        '.go': GoParser(),
        '.md': MarkdownParser(),
        '.txt': TextParser(),
    }
    return parsers.get(ext, UnknownParser())
