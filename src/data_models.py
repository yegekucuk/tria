from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, asdict, field


@dataclass
class Symbol:
    """Represents a defined code entity (class, interface, struct, function, method)."""
    id: str
    name: str
    kind: str  # "class", "interface", "struct", "function", "method"
    file_path: str
    parent: Optional[str] = None
    line: int = 0
    signature: Optional[str] = None
    docstring: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ImportRef:
    """Represents an extracted import statement from a source file."""
    module: str
    names: List[Tuple[str, str]] = field(default_factory=list)  # (original_name, alias)
    alias: Optional[str] = None
    is_relative: bool = False
    level: int = 0


@dataclass
class RawReference:
    """Represents an unresolved reference from a symbol (or file) to another symbol."""
    source: str
    relation: str  # "inherits", "implements", "calls", "instantiates", "uses_type"
    target_name: str
    receiver: Optional[str] = None
    receiver_type: Optional[str] = None


@dataclass
class Edge:
    """Represents a resolved, weighted, directed relation between two repo entities."""
    source: str
    relation: str  # "imports", "inherits", "implements", "calls", "instantiates", "uses_type"
    target: str
    weight: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CodeGraph:
    """Repository-wide internal dependency and reference graph."""
    edges: List[Edge] = field(default_factory=list)
    granularity: str = "symbol"
    entry_points: List[str] = field(default_factory=list)
    core_nodes: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "granularity": self.granularity,
            "total_edges": len(self.edges),
            "entry_points": list(self.entry_points),
            "core_nodes": list(self.core_nodes),
            "edges": [edge.to_dict() for edge in self.edges],
        }


@dataclass
class Document:
    """Represents a parsed file"""
    id: str
    path: str
    language: str
    size_bytes: int
    lines: int
    content: str
    meta: Dict[str, Any]

    def to_dict(self):
        return asdict(self)


@dataclass
class Chunk:
    """Represents a chunk of content"""
    doc_id: str
    path: str
    content: str
    start_line: int
    end_line: int
    summary: Optional[str] = None
