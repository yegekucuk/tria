import json
import logging
import xml.etree.ElementTree as ET
from pathlib import Path

from src.graph_builder import GraphBuilder
from src.parsers import get_parser
from src.writers import JsonWriter, MarkdownWriter, TOONWriter, XMLWriter


def _parse_files(files: dict[str, str]):
    docs = []
    for rel_path, content in files.items():
        p = Path(rel_path)
        parser = get_parser(p)
        docs.append(parser.parse(p, content))
    return docs


def _edge_map(graph):
    return {(e.source, e.relation, e.target): e.weight for e in graph.edges}


def test_python_internal_graph_and_external_filtering():
    docs = _parse_files({
        "pkg/__init__.py": "",
        "pkg/base.py": """
import json

class BaseService:
    def helper(self) -> None:
        json.dumps({})
""",
        "pkg/worker.py": """
from .base import BaseService as BS

class Worker(BS):
    def run(self, svc: BS) -> BS:
        self.helper()
        self.helper()
        svc.helper()
        return self
""",
        "main.py": """
from pkg.worker import Worker

def entrypoint() -> None:
    w = Worker()
    w.run(w)
""",
    })

    graph = GraphBuilder(docs).build()
    edges = _edge_map(graph)

    # Inheritance
    assert edges[("pkg/worker.py::Worker", "inherits", "pkg/base.py::BaseService")] == 1
    # Imports
    assert edges[("pkg/worker.py", "imports", "pkg/base.py::BaseService")] == 1
    assert edges[("main.py", "imports", "pkg/worker.py::Worker")] == 1
    # Inherited method call via self (called twice) + via typed param
    assert edges[("pkg/worker.py::Worker.run", "calls", "pkg/base.py::BaseService.helper")] == 3
    # Type annotations (param + return)
    assert edges[("pkg/worker.py::Worker.run", "uses_type", "pkg/base.py::BaseService")] == 2
    # Instantiation + method call on local var
    assert edges[("main.py::entrypoint", "instantiates", "pkg/worker.py::Worker")] == 1
    assert edges[("main.py::entrypoint", "calls", "pkg/worker.py::Worker.run")] == 1

    # No external/stdlib targets (e.g. json)
    for src, rel, tgt in edges:
        assert "json" not in tgt


def test_typescript_graph_relations():
    docs = _parse_files({
        "src/contracts.ts": """
export interface Runner {
    execute(): void;
}
export class BaseTask {
    log(): void {}
}
""",
        "src/app.ts": """
import { Runner, BaseTask } from './contracts';

export class Job extends BaseTask implements Runner {
    execute(): void {
        this.log();
    }
}

export const start = (r: Runner): Job => {
    const job = new Job();
    job.execute();
    r.execute();
    return job;
};
""",
    })

    graph = GraphBuilder(docs).build()
    edges = _edge_map(graph)

    assert edges[("src/app.ts", "imports", "src/contracts.ts::Runner")] == 1
    assert edges[("src/app.ts", "imports", "src/contracts.ts::BaseTask")] == 1
    assert edges[("src/app.ts::Job", "inherits", "src/contracts.ts::BaseTask")] == 1
    assert edges[("src/app.ts::Job", "implements", "src/contracts.ts::Runner")] == 1
    assert edges[("src/app.ts::Job.execute", "calls", "src/contracts.ts::BaseTask.log")] == 1
    assert edges[("src/app.ts::start", "instantiates", "src/app.ts::Job")] == 1
    assert edges[("src/app.ts::start", "calls", "src/app.ts::Job.execute")] == 1
    assert edges[("src/app.ts::start", "uses_type", "src/contracts.ts::Runner")] == 1
    assert edges[("src/app.ts::start", "uses_type", "src/app.ts::Job")] == 1


def test_java_graph_relations():
    docs = _parse_files({
        "src/com/example/Base.java": """
package com.example;

public interface Greeter {
    void greet();
}
""",
        "src/com/example/Impl.java": """
package com.example;

import java.util.List;

public class Impl implements Greeter {
    public void greet() {
        System.out.println("hi");
    }
}
""",
        "src/com/app/Main.java": """
package com.app;

import com.example.Impl;

public class Main {
    private Impl impl;

    public void run() {
        Impl x = new Impl();
        x.greet();
    }
}
""",
    })

    graph = GraphBuilder(docs).build()
    edges = _edge_map(graph)

    assert edges[("src/com/example/Impl.java::Impl", "implements", "src/com/example/Base.java::Greeter")] == 1
    assert edges[("src/com/app/Main.java", "imports", "src/com/example/Impl.java::Impl")] == 1
    assert edges[("src/com/app/Main.java::Main", "uses_type", "src/com/example/Impl.java::Impl")] == 1
    assert edges[("src/com/app/Main.java::Main.run", "instantiates", "src/com/example/Impl.java::Impl")] == 1
    assert edges[("src/com/app/Main.java::Main.run", "calls", "src/com/example/Impl.java::Impl.greet")] == 1

    # No java.util or System external targets
    for _, _, tgt in edges:
        assert "List" not in tgt
        assert "System" not in tgt


def test_go_graph_relations():
    docs = _parse_files({
        "pkg/model/user.go": """
package model

type Base struct{}

type User struct {
    Base
}

func (u *User) Save() {}
""",
        "cmd/main.go": """
package main

import (
    "fmt"
    "github.com/acme/app/pkg/model"
)

func main() {
    fmt.Println("start")
    u := model.User{}
    u.Save()
}
""",
    })

    graph = GraphBuilder(docs).build()
    edges = _edge_map(graph)

    assert edges[("pkg/model/user.go::User", "inherits", "pkg/model/user.go::Base")] == 1
    assert edges[("cmd/main.go", "imports", "pkg/model/user.go")] == 1
    assert edges[("cmd/main.go::main", "instantiates", "pkg/model/user.go::User")] == 1
    assert edges[("cmd/main.go::main", "calls", "pkg/model/user.go::User.Save")] == 1

    for _, _, tgt in edges:
        assert "fmt" not in tgt


def test_all_writers_emit_relations(tmp_path):
    docs = _parse_files({
        "a.py": "def helper():\n    pass\n",
        "b.py": "from a import helper\n\ndef run():\n    helper()\n",
    })
    graph = GraphBuilder(docs).build()
    logger = logging.getLogger("test_writers")

    # JSON
    json_out = tmp_path / "out.json"
    JsonWriter(logger).write(str(tmp_path), docs, str(json_out), code_graph=graph)
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert "relations" in data
    assert {"source": "b.py::run", "relation": "calls", "target": "a.py::helper", "weight": 1} in data["relations"]

    # TOON
    toon_out = tmp_path / "out.toon"
    TOONWriter(logger).write(str(tmp_path), docs, str(toon_out), code_graph=graph)
    toon_txt = toon_out.read_text(encoding="utf-8")
    assert "architecture:" in toon_txt
    assert "file_aliases:" in toon_txt
    assert "f0: a.py" in toon_txt
    assert "f1: b.py" in toon_txt
    assert "relations[" in toon_txt
    assert "{source,relation,target,weight}:" in toon_txt
    assert "f1::run,calls,f0::helper,1" in toon_txt

    # Markdown
    md_out = tmp_path / "out.md"
    MarkdownWriter(logger).write(str(tmp_path), docs, str(md_out), code_graph=graph)
    md_txt = md_out.read_text(encoding="utf-8")
    assert "## Architecture Overview" in md_txt
    assert "## Relations" in md_txt
    assert "| `b.py::run` | `calls` | `a.py::helper` | 1 |" in md_txt

    # XML
    xml_out = tmp_path / "out.xml"
    XMLWriter(logger).write(str(tmp_path), docs, str(xml_out), code_graph=graph)
    root = ET.fromstring(xml_out.read_text(encoding="utf-8"))
    arch_elem = root.find("./architecture")
    assert arch_elem is not None
    assert arch_elem.attrib.get("granularity") == "symbol"
    rel_edges = root.findall("./relations/edge")
    assert any(
        e.attrib == {"source": "b.py::run", "relation": "calls", "target": "a.py::helper", "weight": "1"}
        for e in rel_edges
    )


def test_signatures_and_docstrings_multilang():
    docs = _parse_files({
        "service.py": '''
class RepoReader:
    """
    Reads repository files from disk.
    Second line should be ignored.
    """
    def read_files(
        self,
        max_files: int = 1000,
    ) -> list[str]:
        """Load files up to max_files."""
        return []

    @classmethod
    def from_path(cls, root: str) -> "RepoReader":
        return cls()
''',
        "runner.ts": '''
/**
 * Contract for executable tasks.
 * Extra details here.
 */
export interface Runner {
    execute(): void;
}

// Runs a concrete job
export class Job implements Runner {
    /** Execute the job cleanly. */
    execute(retries: number = 3): void {}
}

// Bootstraps the application
export const start = (r: Runner): Job => {
    return new Job();
};
''',
        "src/com/example/Worker.java": '''
package com.example;

/**
 * Coordinates worker execution.
 */
public class Worker {
    // Runs the task
    public void run() {}

    /** Computes a result string. */
    public String compute(int count, String prefix) {
        return prefix + count;
    }
}
''',
        "pkg/store/user.go": '''
package store

// User represents an account record.
// Second comment line.
type User struct{}

// Save persists the user to storage.
func (u *User) Save(force bool) error {
    return nil
}

// NewUser creates a default user.
func NewUser(name string) *User {
    return &User{}
}
''',
    })

    by_path = {d.path: {s.id: s for s in d.meta["symbols"]} for d in docs}

    # Python
    py_syms = by_path["service.py"]
    assert py_syms["service.py::RepoReader"].docstring == "Reads repository files from disk."
    assert py_syms["service.py::RepoReader.read_files"].signature == "read_files(max_files: int = 1000) -> list[str]"
    assert py_syms["service.py::RepoReader.read_files"].docstring == "Load files up to max_files."
    assert py_syms["service.py::RepoReader.from_path"].signature == 'from_path(root: str) -> "RepoReader"'

    # TypeScript
    ts_syms = by_path["runner.ts"]
    assert ts_syms["runner.ts::Runner"].docstring == "Contract for executable tasks."
    assert ts_syms["runner.ts::Job"].docstring == "Runs a concrete job"
    assert ts_syms["runner.ts::Job.execute"].signature == "execute(retries: number = 3): void"
    assert ts_syms["runner.ts::Job.execute"].docstring == "Execute the job cleanly."
    assert ts_syms["runner.ts::start"].signature == "start(r: Runner): Job"
    assert ts_syms["runner.ts::start"].docstring == "Bootstraps the application"

    # Java
    java_syms = by_path["src/com/example/Worker.java"]
    assert java_syms["src/com/example/Worker.java::Worker"].docstring == "Coordinates worker execution."
    assert java_syms["src/com/example/Worker.java::Worker.run"].signature == "run()"
    assert java_syms["src/com/example/Worker.java::Worker.run"].docstring == "Runs the task"
    assert java_syms["src/com/example/Worker.java::Worker.compute"].signature == "compute(int count, String prefix) -> String"
    assert java_syms["src/com/example/Worker.java::Worker.compute"].docstring == "Computes a result string."

    # Go
    go_syms = by_path["pkg/store/user.go"]
    assert go_syms["pkg/store/user.go::User"].docstring == "User represents an account record."
    assert go_syms["pkg/store/user.go::User.Save"].signature == "Save(force bool) -> error"
    assert go_syms["pkg/store/user.go::User.Save"].docstring == "Save persists the user to storage."
    assert go_syms["pkg/store/user.go::NewUser"].signature == "NewUser(name string) -> *User"
    assert go_syms["pkg/store/user.go::NewUser"].docstring == "NewUser creates a default user."


def test_graph_file_vs_symbol_granularity_and_navigation():
    docs = _parse_files({
        "core.py": """
class Core:
    def a(self):
        self.b()

    def b(self):
        pass

def util():
    pass
""",
        "mid.py": """
from core import Core, util

def step1():
    c = Core()
    c.a()
    util()

def step2():
    util()
    step1()
""",
        "cli.py": """
from mid import step1, step2

def main():
    step1()
    step2()
""",
    })

    builder = GraphBuilder(docs)
    sym_graph = builder.build(granularity="symbol")
    file_graph = builder.build(granularity="file")

    assert sym_graph.granularity == "symbol"
    assert file_graph.granularity == "file"

    # Symbol mode retains same-file calls (Core.a -> Core.b, step2 -> step1)
    sym_edges = _edge_map(sym_graph)
    assert sym_edges[("core.py::Core.a", "calls", "core.py::Core.b")] == 1
    assert sym_edges[("mid.py::step2", "calls", "mid.py::step1")] == 1

    # File mode drops all self-file edges and sums cross-file weights per (src, rel, tgt)
    file_edges = _edge_map(file_graph)
    for src, _rel, tgt in file_edges:
        assert "::" not in src and "::" not in tgt
        assert src != tgt

    # mid.py imports Core and util from core.py -> summed weight = 2
    assert file_edges[("mid.py", "imports", "core.py")] == 2
    # mid.py calls Core.a (1) + util (2) -> summed weight = 3
    assert file_edges[("mid.py", "calls", "core.py")] == 3
    assert file_edges[("mid.py", "instantiates", "core.py")] == 1
    # cli.py imports step1, step2 (2) and calls step1, step2 (2)
    assert file_edges[("cli.py", "imports", "mid.py")] == 2
    assert file_edges[("cli.py", "calls", "mid.py")] == 2

    # Navigation summaries in file granularity
    assert file_graph.entry_points == ["cli.py"]
    assert file_graph.core_nodes[0]["id"] == "core.py"
    assert file_graph.core_nodes[0]["in_degree"] == 3  # imports, calls, instantiates from mid.py
    assert file_graph.core_nodes[0]["out_degree"] == 0
    assert file_graph.core_nodes[1] == {"id": "mid.py", "in_degree": 2, "out_degree": 3}

    # CodeGraph.to_dict() includes new fields
    as_dict = file_graph.to_dict()
    assert as_dict["granularity"] == "file"
    assert as_dict["total_edges"] == len(file_graph.edges)
    assert as_dict["entry_points"] == ["cli.py"]
    assert as_dict["core_nodes"] == file_graph.core_nodes

    # Unsupported granularity raises ValueError
    try:
        builder.build(granularity="module")
        assert False, "Expected ValueError for invalid granularity"
    except ValueError:
        pass


def test_writers_architecture_signatures_and_toon_compression(tmp_path):
    docs = _parse_files({
        "src/core/engine.py": '''
class Engine:
    """Core processing engine."""
    def run(self, limit: int = 10) -> bool:
        """Execute up to limit steps."""
        return True
''',
        "src/app/cli.py": '''
from src.core.engine import Engine

def main() -> int:
    """CLI entrypoint."""
    eng = Engine()
    eng.run()
    return 0
''',
    })
    graph = GraphBuilder(docs).build(granularity="symbol")
    file_graph = GraphBuilder(docs).build(granularity="file")
    logger = logging.getLogger("test_writers_full")

    # 1. JSON
    json_out = tmp_path / "out.json"
    JsonWriter(logger).write(str(tmp_path), docs, str(json_out), code_graph=graph)
    jdata = json.loads(json_out.read_text(encoding="utf-8"))
    assert jdata["architecture"]["granularity"] == "symbol"
    assert "src/app/cli.py::main" in jdata["architecture"]["entry_points"]
    assert any(cn["id"] == "src/core/engine.py::Engine" for cn in jdata["architecture"]["core_nodes"])
    engine_file = next(f for f in jdata["files"] if f["path"] == "src/core/engine.py")
    assert engine_file["metadata"]["classes"] == ["Engine"]
    assert engine_file["metadata"]["functions"] == ["run"]
    assert "Engine.run(limit: int = 10) -> bool — Execute up to limit steps." in engine_file["metadata"]["signatures"]
    assert "class Engine — Core processing engine." in engine_file["metadata"]["signatures"]

    # 2. Markdown
    md_out = tmp_path / "out.md"
    MarkdownWriter(logger).write(str(tmp_path), docs, str(md_out), code_graph=graph)
    md_txt = md_out.read_text(encoding="utf-8")
    assert md_txt.index("## Architecture Overview") < md_txt.index("## Files")
    assert "**Granularity:** symbol" in md_txt
    assert "### Entry Points" in md_txt
    assert "### Core Nodes" in md_txt
    assert "`Engine.run(limit: int = 10) -> bool` — Execute up to limit steps." in md_txt
    assert "| `src/app/cli.py::main` | `calls` | `src/core/engine.py::Engine.run` | 1 |" in md_txt

    # 3. XML
    xml_out = tmp_path / "out.xml"
    XMLWriter(logger).write(str(tmp_path), docs, str(xml_out), code_graph=graph)
    root = ET.fromstring(xml_out.read_text(encoding="utf-8"))
    child_tags = [c.tag for c in root]
    assert child_tags.index("architecture") < child_tags.index("files")
    assert root.find("./architecture").attrib["granularity"] == "symbol"
    ep_nodes = [n.text for n in root.findall("./architecture/entry_points/node")]
    assert "src/app/cli.py::main" in ep_nodes
    cn_nodes = root.findall("./architecture/core_nodes/node")
    assert any(n.attrib["id"] == "src/core/engine.py::Engine" for n in cn_nodes)
    xml_sigs = [s.text for s in root.findall("./files/file/metadata/signatures/signature")]
    assert "Engine.run(limit: int = 10) -> bool — Execute up to limit steps." in xml_sigs

    # 4. TOON (symbol & file granularity + alias compression)
    toon_out = tmp_path / "out.toon"
    TOONWriter(logger).write(str(tmp_path), docs, str(toon_out), code_graph=graph)
    toon_txt = toon_out.read_text(encoding="utf-8")
    assert toon_txt.index("architecture:") < toon_txt.index("files[")
    assert "granularity: symbol" in toon_txt
    assert "file_aliases:" in toon_txt
    assert "f0: src/app/cli.py" in toon_txt
    assert "f1: src/core/engine.py" in toon_txt
    assert "f0::main,calls,f1::Engine.run,1" in toon_txt
    assert "f0::main,instantiates,f1::Engine,1" in toon_txt
    assert "Engine.run(limit: int = 10) -> bool — Execute up to limit steps." in toon_txt

    toon_file_out = tmp_path / "out_file.toon"
    TOONWriter(logger).write(str(tmp_path), docs, str(toon_file_out), code_graph=file_graph)
    toon_file_txt = toon_file_out.read_text(encoding="utf-8")
    assert "granularity: file" in toon_file_txt
    assert "f0,calls,f1,1" in toon_file_txt
    assert "f0,imports,f1,1" in toon_file_txt
    assert "f0,instantiates,f1,1" in toon_file_txt
