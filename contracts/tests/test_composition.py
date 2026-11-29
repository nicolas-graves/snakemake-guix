from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any
import unittest

import yaml

from snakemake_contracts import ContractError, RepositoryResolver


class CompositionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        for name in ("a", "b", "c"):
            self.repository(name, {"repository": {"id": name}, "same": {"owner_value": name}})

    def repository(self, name: str, config: dict[str, Any]) -> Path:
        root = self.base / name
        root.mkdir(exist_ok=True)
        (root / "config.yaml").write_text(yaml.safe_dump(config))
        return root

    def module(self, repo: str, name: str = "same", dependency: str | None = None) -> Path:
        directory = self.base / repo / "modules" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "provides.yaml").write_text("value: value.txt\npython:\n  library: library.py\n")
        (directory / "library.py").write_text(f"VALUE = {repo!r}\n")
        (directory / "publication_metrics.json").write_text(json.dumps({"owner": repo}))
        (directory / "Snakefile").write_text(
            "from pathlib import Path\n"
            "from snakemake_contracts import module_context\n"
            "from types import SimpleNamespace\n"
            "ctx = module_context(SimpleNamespace(snakefile=workflow.snakefile, configfile=workflow.configfile), config)\n"
            "__import__('json').dumps(config['__contracts__'])\n"
            f"dependency = ctx.require({dependency!r}, 'value')\n" if dependency else
            "from pathlib import Path\n"
            "from snakemake_contracts import module_context\n"
            "from types import SimpleNamespace\n"
            "ctx = module_context(SimpleNamespace(snakefile=workflow.snakefile, configfile=workflow.configfile), config)\n"
            "__import__('json').dumps(config['__contracts__'])\n"
            "dependency = []\n"
        )
        with (directory / "Snakefile").open("a") as stream:
            stream.write(
                "rule build:\n"
                "    input: dependency\n"
                "    output: ctx.out('value')\n"
                "    run:\n"
                "        Path(output[0]).write_text(config['owner_value'] + ''.join(Path(p).read_text() for p in input))\n"
            )
        return directory

    def config(self, name: str, **settings: Any) -> dict[str, Any]:
        path = self.base / name / "config.yaml"
        values = yaml.safe_load(path.read_text())
        values["repository"].update(settings)
        path.write_text(yaml.safe_dump(values))
        return dict(values)

    def test_owner_context_transitive_paths_and_source_only_requests(self) -> None:
        self.module("a")
        self.module("b")
        self.module("c")
        self.config("a", connections={"foreign": {"path": "../b"}})
        self.config("b", connections={"third": {"path": "../c"}, "back": {"path": "../a"}})
        resolver = RepositoryResolver(self.base / "a")
        a = resolver.request_module("same")
        result = resolver.resolve(a, "foreign::same", "value")
        b = resolver.request_module("foreign::same")
        self.assertIs(b, resolver.request_module("foreign::same"))
        self.assertEqual(b.config["owner_value"], "b")
        self.assertEqual(result, str(self.base / "b/modules/same/out/value.txt"))
        self.assertNotEqual(a.namespace, b.namespace)
        self.assertEqual(resolver.resolve(b, "third::same", "value"),
                         str(self.base / "c/modules/same/out/value.txt"))
        # Backward declarations are valid until data requests introduce a cycle.
        self.assertEqual(resolver.resolve(b, "back::same", "library", kind="python"),
                         str(self.base / "a/modules/same/library.py"))
        self.assertEqual(json.loads(Path(resolver.resolve(b, "same", "publication_metrics.json", kind="catalog")).read_text()),
                         {"owner": "b"})

    def test_unused_missing_connection_and_full_request_chain(self) -> None:
        self.module("a")
        self.module("b")
        self.config("a", connections={"foreign": {"path": "../b"}, "absent": {"path": "../missing"}})
        self.config("b", connections={"absent": {"path": "../missing"}})
        resolver = RepositoryResolver(self.base / "a")
        a = resolver.request_module("same")
        resolver.resolve(a, "foreign::same", "value")
        b = resolver.request_module("foreign::same")
        with self.assertRaisesRegex(ContractError, r"(?s)a::same.*foreign::same:value.*b::same.*absent::same:value.*missing"):
            resolver.resolve(b, "absent::same", "value")

    def test_reciprocal_module_requests_and_namespace_collisions(self) -> None:
        self.module("a")
        self.module("b")
        self.config("a", connections={"b": {"path": "../b"}})
        self.config("b", connections={"a": {"path": "../a"}})
        resolver = RepositoryResolver(self.base / "a")
        a, b = resolver.request_module("same"), resolver.request_module("b::same")
        resolver.resolve(a, "b::same", "value")
        # Only rule/output edges can prove a data cycle. Reciprocal module
        # requests may concern independent outputs and must be allowed.
        resolver.resolve(b, "a::same", "value")
        self.module("a", "x-y")
        self.module("a", "x.y")
        resolver.request_module("x-y")
        with self.assertRaisesRegex(ContractError, "namespace collision"):
            resolver.request_module("x.y")

    def test_output_collisions_include_symlinks_and_parent_directories(self) -> None:
        self.module("a")
        self.module("b")
        self.config("a", connections={"b": {"path": "../b"}})
        path = self.base / "b/config.yaml"
        values = yaml.safe_load(path.read_text())
        values["same"]["out"] = str(self.base / "a/modules/same/out/nested")
        path.write_text(yaml.safe_dump(values))
        resolver = RepositoryResolver(self.base / "a")
        resolver.request_module("same")
        with self.assertRaisesRegex(ContractError, "overlapping output"):
            resolver.request_module("b::same")

    def test_source_requests_do_not_register_jobs(self) -> None:
        self.module("a")
        self.module("b")
        self.config("a", connections={"b": {"path": "../b"}})
        resolver = RepositoryResolver(self.base / "a")
        a = resolver.request_module("same")
        resolver.resolve(a, "b::same", "library", kind="python")
        resolver.resolve(a, "b::same", "publication_metrics.json", kind="catalog")
        self.assertEqual(list(resolver.requested), [a.identity])

    def test_nested_connections_bindings_and_configuration_conflicts(self) -> None:
        self.module("a")
        self.module("b")
        (self.base / "a/vendor").mkdir()
        (self.base / "a/vendor/b").symlink_to(self.base / "b", target_is_directory=True)
        self.config("a", connections={"nested": {"path": "vendor/b"},
                                      "sibling": {"path": "../b"},
                                      "conflict": {"path": "../b", "configfile": "other.yaml"}},
                    bindings={"bound": "nested::same"})
        resolver = RepositoryResolver(self.base / "a")
        nested = resolver.request_module("bound")
        self.assertIs(nested, resolver.request_module("sibling::same"))
        with self.assertRaisesRegex(ContractError, "conflicting configurations"):
            resolver.request_module("conflict::same")
        # Plain transport metadata is JSON serializable and contains no root config.
        self.assertEqual(json.loads(json.dumps(nested.config["__contracts__"]))["project"], "b")

    def test_missing_keys_modules_and_symlink_collisions(self) -> None:
        self.module("a")
        self.module("b")
        self.config("a", connections={"b": {"path": "../b"}})
        resolver = RepositoryResolver(self.base / "a")
        a = resolver.request_module("same")
        with self.assertRaisesRegex(ContractError, "a::same.*b::same:missing"):
            resolver.resolve(a, "b::same", "missing")
        with self.assertRaisesRegex(ContractError, "(?s)b::absent:value.*missing module"):
            resolver.resolve(a, "b::absent", "value")
        (self.base / "a/modules/same/out").mkdir()
        (self.base / "b/modules/same/out").symlink_to(self.base / "a/modules/same/out", target_is_directory=True)
        with self.assertRaisesRegex(ContractError, "overlapping output destinations"):
            resolver.resolve(a, "b::same", "value")

    @unittest.skipUnless(shutil.which("snakemake"), "Snakemake integration requires the Snakemake executable")
    def test_real_snakemake_transitive_build_and_job_reconstruction(self) -> None:
        self.module("a", dependency="b::same")
        self.module("b", dependency="c::same")
        self.module("c")
        self.config("a", connections={"b": {"path": "../b"}, "unused": {"path": "missing"}})
        self.config("b", connections={"c": {"path": "../c"}})
        # A configured path containing a lexical symlink must match in rules and contracts.
        (self.base / "b/build").mkdir()
        (self.base / "b/linked").symlink_to("build", target_is_directory=True)
        path = self.base / "b/config.yaml"
        values = yaml.safe_load(path.read_text())
        values["same"]["out"] = "linked/custom"
        path.write_text(yaml.safe_dump(values))
        root = self.base / "a"
        (root / "Snakefile").write_text(
            "from pathlib import Path\n"
            "from snakemake_contracts import WorkflowAssembly\n"
            "configfile: 'config.yaml'\n"
            "assembly = WorkflowAssembly(workflow, Path(workflow.snakefile).parent, config)\n"
            "assembly.include('same')\n"
            "rule all:\n"
            "    default_target: True\n"
            "    input: assembly.require('same', 'value')\n"
        )
        env = dict(os.environ)
        env["XDG_CACHE_HOME"] = str(self.base / "cache")
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
        command = ["snakemake", "--cores", "1", "--scheduler", "greedy", "--profile", "none", "--workflow-profile", "none"]
        for options in (["-n", "--verbose"], ["--dag"], [], []):
            result = subprocess.run(command + options, cwd=root, env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            if options:
                self.assertFalse((root / "modules/same/out/value.txt").exists())
        self.assertIn("Nothing to be done", result.stdout + result.stderr)
        self.assertEqual((root / "modules/same/out/value.txt").read_text(), "abc")
        self.assertEqual((self.base / "b/linked/custom/value.txt").read_text(), "bc")
        # Two independent output symlinks may expose the same immutable input.
        value = root / "modules/same/out/value.txt"
        value.unlink()
        value.symlink_to(self.base / "c/modules/same/out/value.txt")
        result = subprocess.run(command + ["--list-rules"], cwd=root, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Top-level require still executes in an unused rule: module-boundary
        # laziness deliberately makes no stronger rule-level promise.
        module_file = root / "modules/same/Snakefile"
        original = module_file.read_text()
        self.module("a", "late")
        module_file.write_text(original.replace("    input: dependency", "    input: lambda wc: ctx.require('late', 'value')"))
        result = subprocess.run(command + ["-n"], cwd=root, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("late data request:", result.stdout + result.stderr)
        module_file.write_text(original + "\nrule unused:\n    input: ctx.require('unused::same', 'value')\n")
        result = subprocess.run(command + ["-n"], cwd=root, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unused::same:value", result.stdout + result.stderr)
        module_file.write_text(original)
        # A repository declaration may point back to an already active owner.
        # The small workflow interface must retain the root's effective config,
        # including values not present in its on-disk YAML.
        self.module("a", "seed")
        self.module("c", dependency="back::seed")
        self.config("c", connections={"back": {"path": "../a"}})
        root_file = root / "Snakefile"
        root_file.write_text(root_file.read_text().replace(
            "assembly = WorkflowAssembly", "config['seed'] = {'owner_value': 'OVERRIDE', 'out': 'chosen'}\nassembly = WorkflowAssembly"))
        value.unlink()
        result = subprocess.run(command, cwd=root, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(value.read_text(), "abcOVERRIDE")
        self.assertEqual((root / "chosen/value.txt").read_text(), "OVERRIDE")
        # A real rule-output cycle, rather than reciprocal module declarations.
        self.module("c", dependency="back::same")
        self.config("c", connections={"back": {"path": "../a"}})
        result = subprocess.run(command + ["-n"], cwd=root, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dependency cycle:", result.stdout + result.stderr)
        self.assertIn("c__same_build", result.stdout + result.stderr)

    def test_owner_overlay_selects_separate_builds(self) -> None:
        self.module("a")
        (self.base / "a/composed.yaml").write_text(
            "repository:\n  extends: config.yaml\n  build_root: builds/composed\n")
        resolver = RepositoryResolver(self.base / "a", configfile="composed.yaml")
        a = resolver.request_module("same")
        self.assertEqual(a.config["owner_value"], "a")
        self.assertEqual(a.config["out"], str(self.base / "a/builds/composed/same/out"))
        self.assertEqual(resolver.provides("same", "value"), str(Path(a.config["out"]) / "value.txt"))


if __name__ == "__main__":
    unittest.main()
