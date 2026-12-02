from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, MutableMapping
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from snakemake_contracts import contracts
from snakemake_contracts.contracts import (
    ContractError,
    list_modules,
    load_provides,
    load_python_exports,
    module_context,
    provides,
    validate_repo,
)


class FakeWorkflow:
    def __init__(self, snakefile: Path, config: MutableMapping[str, Any]) -> None:
        self.snakefile = snakefile
        self.config = config
        self.loaded: list[str] = []

    def configfile(self, path: str) -> None:
        self.loaded.append(path)
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(path)
        import yaml

        values = yaml.safe_load(config_path.read_text()) or {}
        self.config.update(values)


class ContractLibraryTests(unittest.TestCase):
    def test_load_provides_and_resolve_output_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            module_root = repo_root / "modules" / "alpha"
            module_root.mkdir(parents=True)
            (module_root / "Snakefile").write_text("rule all:\n    pass\n")
            (module_root / "provides.yaml").write_text("reads: reads.fastq\nreport: results/report.tsv\n")

            self.assertEqual(
                load_provides("alpha", repo_root),
                {"reads": "reads.fastq", "report": "results/report.tsv"},
            )
            self.assertEqual(
                provides("alpha", "report", repo_root),
                str(module_root / "out" / "results/report.tsv"),
            )

    def test_list_modules_and_validate_repo_use_real_repo_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)

            good = repo_root / "modules" / "good"
            good.mkdir(parents=True)
            (good / "Snakefile").write_text("rule all:\n    pass\n")
            (good / "provides.yaml").write_text("x: out/x.txt\n")

            ignored = repo_root / "modules" / "ignored"
            ignored.mkdir(parents=True)
            (ignored / "provides.yaml").write_text("bad: 123\n")

            self.assertEqual(list_modules(repo_root), ["good"])
            self.assertEqual(validate_repo(repo_root), [])


class ModuleContextTests(unittest.TestCase):
    def make_module(self, root: Path, name: str = "consumer") -> Path:
        module = root / "modules" / name
        module.mkdir(parents=True)
        snakefile = module / "Snakefile"
        snakefile.write_text("rule all:\n    pass\n")
        return snakefile

    def test_inherited_config_is_not_replaced_by_module_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            (snakefile.parent / "config.yaml").write_text("out: ignored\n")
            config: dict[str, Any] = {"out": "inherited"}
            workflow = FakeWorkflow(snakefile, config)

            context = module_context(workflow, config)

            self.assertEqual(workflow.loaded, [])
            self.assertEqual(context.out_dir, "inherited")

    def test_required_config_loads_absolute_path_and_mutates_context_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            config_path = snakefile.parent / "settings.yaml"
            config_path.write_text("cache: configured-cache\n")
            config: dict[str, Any] = {}
            workflow = FakeWorkflow(snakefile, config)

            context = module_context(workflow, config, configfile="settings.yaml")

            self.assertEqual(workflow.loaded, [str(config_path.resolve())])
            self.assertEqual(context.cache_dir, "configured-cache")

    def test_required_config_delegates_missing_file_error_to_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            workflow = FakeWorkflow(snakefile, {})

            with self.assertRaises(FileNotFoundError):
                module_context(workflow, workflow.config)

    def test_local_defaults_load_existing_config_but_tolerate_missing_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            configured_snakefile = self.make_module(root, "configured")
            configured_path = configured_snakefile.parent / "config.yaml"
            configured_path.write_text("data: input-data\n")
            configured_workflow = FakeWorkflow(configured_snakefile, {})

            configured = module_context(
                configured_workflow, configured_workflow.config, standalone="local-defaults"
            )
            self.assertEqual(configured_workflow.loaded, [str(configured_path.resolve())])
            self.assertEqual(configured.data_dir, "input-data")

            default_snakefile = self.make_module(root, "defaulted")
            default_workflow = FakeWorkflow(default_snakefile, {})
            defaulted = module_context(
                default_workflow, default_workflow.config, standalone="local-defaults"
            )
            self.assertEqual(default_workflow.loaded, [])
            self.assertEqual(defaulted.out_dir, str(default_snakefile.parent / "out"))
            self.assertEqual(defaulted.data_dir, str(default_snakefile.parent / "data"))
            self.assertEqual(defaulted.cache_dir, str(default_snakefile.parent / ".cache"))

    def test_directory_access_is_lazy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            config: dict[str, Any] = {"cache": "only-cache"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            self.assertEqual(context.cache_dir, "only-cache")
            with self.assertRaises(KeyError):
                _ = context.out_dir

    def test_out_is_lazy_supports_nested_paths_and_reports_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp), "alpha")
            config: dict[str, Any] = {"out": "/chosen/out"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            self.assertFalse((snakefile.parent / "provides.yaml").exists())
            (snakefile.parent / "provides.yaml").write_text(
                "reads: reads.fastq\nreport: results/report.tsv\n"
            )
            self.assertEqual(context.out("report"), "/chosen/out/results/report.tsv")
            with self.assertRaisesRegex(KeyError, r"alpha:missing.*reads.*report"):
                context.out("missing")

    def test_missing_provides_is_only_an_error_when_out_is_called(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            with self.assertRaises(FileNotFoundError):
                context.out("anything")

    def test_require_override_and_fallback_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snakefile = self.make_module(root)
            producer = self.make_module(root, "producer").parent
            (producer / "provides.yaml").write_text("reads: nested/reads.fastq\n")

            for override in (None, ""):
                config: dict[str, Any] = {"out": "unused", "reads": override}
                context = module_context(FakeWorkflow(snakefile, config), config)
                self.assertEqual(context.require("producer", "reads"), str(producer / "out/nested/reads.fastq"))

            absent: dict[str, Any] = {"out": "unused"}
            context = module_context(FakeWorkflow(snakefile, absent), absent)
            self.assertEqual(context.require("producer", "reads"), str(producer / "out/nested/reads.fastq"))

            overridden: dict[str, Any] = {"reads": "/external/reads.fastq"}
            context = module_context(FakeWorkflow(snakefile, overridden), overridden)
            self.assertEqual(context.require("producer", "reads"), "/external/reads.fastq")

    def test_contract_operations_reject_unsupported_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = Path(tmp) / "elsewhere" / "Snakefile"
            snakefile.parent.mkdir()
            snakefile.write_text("")
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            with self.assertRaisesRegex(ContractError, r"<repo>/modules/<module>"):
                context.out("x")
            with self.assertRaisesRegex(ContractError, r"<repo>/modules/<module>"):
                context.require("producer", "x")


    def storage_workflow(self, cache: str) -> SimpleNamespace:
        settings = SimpleNamespace(cache=cache)
        tagged = SimpleNamespace(get_settings=lambda: settings)
        return SimpleNamespace(storage_provider_settings={"cached-http": tagged})

    def test_public_http_resolves_policy_cache_and_remote_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(snakefile, config), config)
            workflow = self.storage_workflow("/provider/cache")

            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    context.public_http(workflow, policy="checked"),
                    {
                        "provider": "cached-http",
                        "public_cache": True,
                        "discard_response_cookies": True,
                        "cache": "/provider/cache",
                        "policy": "checked",
                        "check_interval": 86400,
                        "skip_remote_checks": False,
                    },
                )
                pinned = context.public_http(
                    workflow, policy="checked", check_remote=False, headers={"User-Agent": "x"}
                )
                self.assertEqual(
                    (pinned["policy"], pinned["skip_remote_checks"], pinned["headers"]),
                    ("immutable", True, {"User-Agent": "x"}),
                )

            environment = {
                "SNAKEMAKE_STORAGE_CACHED_HTTP_CACHE": "/env/cache",
                "SNAKEMAKE_STORAGE_CACHED_HTTP_POLICY": "offline",
                "SNAKEMAKE_STORAGE_CACHED_HTTP_SKIP_REMOTE_CHECKS": "1",
            }
            with mock.patch.dict(os.environ, environment, clear=True):
                settings = context.public_http(workflow, policy="immutable")
                self.assertEqual(
                    (settings["cache"], settings["policy"], settings["skip_remote_checks"]),
                    ("/env/cache", "offline", True),
                )
            with mock.patch.dict(os.environ, {"SNAKEMAKE_STORAGE_CACHED_HTTP_POLICY": "auto"}, clear=True):
                self.assertEqual(context.public_http(workflow, policy="immutable")["policy"], "immutable")

    def test_public_browser_serves_browser_entries_from_the_shared_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            (snakefile.parent / "downloads.yaml").write_text(
                "a:\n  lien_primaire: https://x/a.xlsx\n  lien_secondaire: https://x/page\n"
                "  format: xlsx\n  browser: true\n"
                "b:\n  lien_primaire: https://x/b.csv\n"
            )
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            with mock.patch.dict(os.environ, {}, clear=True):
                settings = context.public_browser(self.storage_workflow("/provider/cache"), policy="immutable")
            self.assertEqual(
                settings,
                {
                    "provider": "browser-http",
                    "public_cache": True,
                    "discard_response_cookies": True,
                    "cache": "/provider/cache",
                    "policy": "immutable",
                    "sources": {"https://x/a.xlsx": {"page": "https://x/page", "format": "xlsx", "browser": True}},
                },
            )
            self.assertEqual(sorted(context.downloads), ["a", "b"])

    def test_downloads_rejects_a_non_mapping_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snakefile = self.make_module(Path(tmp))
            (snakefile.parent / "downloads.yaml").write_text("a: just-a-string\n")
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(snakefile, config), config)

            with self.assertRaisesRegex(ContractError, "mapping of source keys"):
                _ = context.downloads


    def test_python_exports_are_listed_apart_from_the_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            consumer = self.make_module(root)
            producer = self.make_module(root, "producer").parent
            (producer / "scripts").mkdir()
            (producer / "provides.yaml").write_text(
                "table: table.parquet\npython:\n  lookups: scripts/lookups.py\n")
            self.assertEqual(load_provides("producer", root), {"table": "table.parquet"})
            config: dict[str, Any] = {"out": "out"}
            context = module_context(FakeWorkflow(consumer, config), config)
            path = context.python("producer", "lookups")
            self.assertEqual(path, str(producer / "scripts" / "lookups.py"))
            self.assertEqual(context.pythonpath(path, path), str((producer / "scripts").resolve()))
            with self.assertRaisesRegex(KeyError, "exports no python module 'other'"):
                context.python("producer", "other")
            (producer / "provides.yaml").write_text("python:\n  lookups: scripts/other.py\n")
            with self.assertRaisesRegex(ContractError, "<name>.py"):
                context.python("producer", "lookups")
            self.assertTrue(any("producer" in p for p in validate_repo(root)))


class ProvidesCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        contracts._parse_provides.cache_clear()
        self.addCleanup(contracts._parse_provides.cache_clear)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def provides_file(self, module: str, text: str) -> Path:
        directory = self.root / "modules" / module
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "provides.yaml"
        path.write_text(text)
        return path

    def test_each_provides_file_is_parsed_once(self) -> None:
        for module in ("alpha", "beta"):
            self.provides_file(module, "value: value.txt\npython:\n  lib: lib.py\n")
        with mock.patch.object(contracts, "_yaml_load", wraps=contracts._yaml_load) as parse:
            for _ in range(3):
                for module in ("alpha", "beta"):
                    load_provides(module, self.root)
                    load_python_exports(module, self.root)
                    provides(module, "value", self.root)
        self.assertEqual(parse.call_count, 2)

    def test_rewritten_or_deleted_file_is_read_again(self) -> None:
        path = self.provides_file("alpha", "old: old.txt\n")
        self.assertEqual(load_provides("alpha", self.root), {"old": "old.txt"})
        before = path.stat()
        path.write_text("new: new/file.txt\nmore: more.txt\n")
        # Keep the old mtime moving forward by a full second so that a coarse
        # filesystem clock cannot make the invalidation depend on timing.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
        self.assertEqual(load_provides("alpha", self.root), {"new": "new/file.txt", "more": "more.txt"})
        path.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "provides.yaml not found"):
            load_provides("alpha", self.root)
        with self.assertRaisesRegex(FileNotFoundError, "provides.yaml not found"):
            load_python_exports("alpha", self.root)

    def test_returned_mappings_are_never_shared(self) -> None:
        self.provides_file("alpha", "value: value.txt\npython:\n  lib: lib.py\n")
        outputs = load_provides("alpha", self.root)
        exports = load_python_exports("alpha", self.root)
        outputs["value"] = "changed.txt"
        outputs["extra"] = "extra.txt"
        exports["lib"] = "changed.py"
        exports["extra"] = "extra.py"
        self.assertEqual(load_provides("alpha", self.root), {"value": "value.txt"})
        self.assertEqual(load_python_exports("alpha", self.root), {"lib": "lib.py"})

    def test_errors_are_not_cached(self) -> None:
        path = self.provides_file("alpha", "value: [unclosed\n")
        for _ in range(2):
            with self.assertRaises(Exception) as caught:
                load_provides("alpha", self.root)
            self.assertNotIsInstance(caught.exception, ContractError)
        path.write_text("- not\n- a mapping\n")
        before = path.stat()
        for _ in range(2):
            with self.assertRaisesRegex(ContractError, "must contain a mapping of logical keys"):
                load_provides("alpha", self.root)
        path.write_text("value: value.txt\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
        self.assertEqual(load_provides("alpha", self.root), {"value": "value.txt"})
        # Content checks run on every call, from the cached raw mapping.
        path.write_text("value: 1\npython:\n  lib: other.py\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 2 * 10**9))
        for _ in range(2):
            with self.assertRaisesRegex(ContractError, "non-string keys/values"):
                load_provides("alpha", self.root)
            with self.assertRaisesRegex(ContractError, "an export must be the file <name>.py"):
                load_python_exports("alpha", self.root)


if __name__ == "__main__":
    unittest.main()
