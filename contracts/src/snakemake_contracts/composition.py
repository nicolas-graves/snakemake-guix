"""Repository-owned resolution and a queue of Snakemake module imports.

No root Snakefile is imported to discover another repository's configuration.
Assembly state belongs to one workflow, never to the Python process.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from .contracts import ContractError, _yaml_load, load_provides, load_python_exports, mangle

CONTEXT_KEY = "__contracts__"


def absolute(path: str | Path, base: Path) -> Path:
    """Normalize lexical paths, preserving symlinked build directory spelling."""
    return Path(os.path.abspath(base / path))


def mapping_file(path: Path) -> dict[str, Any]:
    try:
        data = _yaml_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ContractError(f"{path}: invalid YAML") from exc
    if not isinstance(data, dict):
        raise ContractError(f"{path}: expected a mapping")
    return data


def repository_config(root: Path, filename: str, stack: tuple[Path, ...] = ()) -> dict[str, Any]:
    """Load a project-owned configuration overlay by reference."""
    path = (root / filename).resolve()
    if path in stack:
        raise ContractError("configuration cycle: " + " -> ".join(map(str, (*stack, path))))
    values = mapping_file(path)
    settings = values.get("repository", {})
    if not isinstance(settings, dict):
        raise ContractError(f"{path}: repository settings must be a mapping")
    if parent := settings.get("extends"):
        base = repository_config(root, parent, (*stack, path))
        values = {**base, **values, "repository": {**base.get("repository", {}), **settings}}
        values["repository"].pop("extends", None)
    return values


@dataclass
class RepositoryContext:
    root: Path
    identity: str
    config: dict[str, Any]
    configfile: str

    @property
    def settings(self) -> dict[str, Any]:
        return dict(self.config.get("repository", {}))


@dataclass
class ModuleInstance:
    repository: RepositoryContext
    name: str
    config: dict[str, Any]
    namespace: str

    @property
    def identity(self) -> tuple[str, str]:
        return self.repository.identity, self.name

    @property
    def directory(self) -> Path:
        return self.repository.root / "modules" / self.name

    def output(self, key: str) -> str:
        outputs = load_provides(self.name, self.repository.root)
        if key not in outputs:
            raise ContractError(f"{self.repository.identity}::{self.name}:{key} not declared; "
                                f"available keys: {sorted(outputs)}")
        relative = Path(outputs[key])
        if relative.is_absolute() or ".." in relative.parts:
            raise ContractError(f"{self.name}:{key}: output must stay inside its out directory")
        return str(Path(self.config["out"]) / relative)


class RepositoryResolver:
    """Resolve explicit connections lazily; memoize project/module identities."""

    def __init__(self, root: str | Path, config: Mapping[str, Any] | None = None,
                 *, configfile: str = "config.yaml") -> None:
        self.repositories: dict[Path, RepositoryContext] = {}
        self.identities: dict[str, Path] = {}
        self.instances: dict[tuple[str, str], ModuleInstance] = {}
        self.namespaces: dict[str, tuple[str, str]] = {}
        self.edges: dict[tuple[str, str], dict[tuple[str, str], str]] = {}
        self.requested: dict[tuple[str, str], ModuleInstance] = {}
        self.chains: dict[tuple[str, str], list[str]] = {}
        self.root = self._repository(Path(root), config, configfile)

    def _repository(self, root: Path, config: Mapping[str, Any] | None,
                    configfile: str) -> RepositoryContext:
        root = root.resolve()
        existing = self.repositories.get(root)
        if existing is not None:
            if existing.configfile != configfile or (config is not None and dict(config) != existing.config):
                raise ContractError(f"conflicting configurations for repository {existing.identity} at {root}")
            return existing
        if not root.is_dir():
            raise ContractError(f"missing repository checkout {root}")
        values = dict(config) if config is not None else repository_config(root, configfile)
        settings = values.get("repository", {})
        if not isinstance(settings, dict):
            raise ContractError(f"{root}: repository settings must be a mapping")
        identity = settings.get("id", root.name)
        if not isinstance(identity, str) or not identity:
            raise ContractError(f"{root}: repository.id must be a nonempty string")
        if identity in self.identities and self.identities[identity] != root:
            raise ContractError(f"project identity {identity!r} claims both {self.identities[identity]} and {root}")
        repo = RepositoryContext(root, identity, values, configfile)
        self.repositories[root] = repo
        self.identities[identity] = root
        return repo

    def _producer(self, owner: RepositoryContext, reference: str) -> tuple[RepositoryContext, str]:
        binding = owner.settings.get("bindings", {}).get(reference, reference)
        if "::" not in binding:
            return owner, binding
        connection, module = binding.split("::", 1)
        declaration = owner.settings.get("connections", {}).get(connection)
        if not isinstance(declaration, dict) or "path" not in declaration:
            raise ContractError(f"{owner.identity}: undeclared connection {connection!r}")
        unknown = set(declaration) - {"path", "configfile"}
        if unknown:
            raise ContractError(f"{owner.identity}: unsupported connection fields {sorted(unknown)}")
        repo = self._repository(absolute(declaration["path"], owner.root), None,
                                declaration.get("configfile", "config.yaml"))
        return repo, module

    def module(self, repository: RepositoryContext, name: str) -> ModuleInstance:
        if not name or Path(name).name != name or name in {".", ".."}:
            raise ContractError(f"invalid module name {name!r}")
        identity = repository.identity, name
        if identity in self.instances:
            return self.instances[identity]
        directory = repository.root / "modules" / name
        if not (directory / "Snakefile").is_file():
            raise ContractError(f"{repository.identity}::{name}: missing module at {directory}")
        # Keep local rule names familiar. Foreign names always carry project identity.
        namespace = mangle(name) if repository is self.root else f"{mangle(repository.identity)}__{mangle(name)}"
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", namespace):
            raise ContractError(f"invalid rule namespace {namespace!r} for {identity}")
        if namespace in self.namespaces and self.namespaces[namespace] != identity:
            raise ContractError(f"rule namespace collision {namespace!r}: {self.namespaces[namespace]} and {identity}")
        values = dict(repository.config.get(name) or {})
        selections = repository.config.get("module_defaults", {}).get(name)
        if selections:
            filename, fields = selections["file"], selections["fields"]
            if Path(filename).name != filename or filename in {".", ".."}:
                raise ContractError(f"{name}: defaults file must be module-local")
            defaults = mapping_file(directory / filename)
            values = {**{key: defaults[key] for key in fields}, **values}
        for key in repository.settings.get("shared", ["regions"]):
            if key in repository.config:
                values[key] = repository.config[key]
        for key, sub in (("out", "out"), ("data", "data"), ("cache", ".cache")):
            build_root = repository.settings.get("build_root")
            location = (Path(build_root) / name / sub) if build_root else values.get(key, directory / sub)
            values[key] = str(absolute(location, repository.root))
        values[CONTEXT_KEY] = {"root": str(repository.root), "configfile": repository.configfile,
                               "project": repository.identity, "module": name}
        instance = ModuleInstance(repository, name, values, namespace)
        self.namespaces[namespace] = identity
        self.instances[identity] = instance
        return instance

    def _activate(self, instance: ModuleInstance) -> None:
        for other in self.requested.values():
            if other.identity == instance.identity:
                return
            left, right = Path(instance.config["out"]).resolve(), Path(other.config["out"]).resolve()
            if left == right or left in right.parents or right in left.parents:
                raise ContractError(f"overlapping output destinations: {instance.identity} at "
                                    f"{instance.config['out']} and {other.identity} at {other.config['out']}")
        self.requested[instance.identity] = instance

    def request_module(self, reference: str, *, owner: RepositoryContext | None = None) -> ModuleInstance:
        try:
            repository, name = self._producer(owner or self.root, reference)
            instance = self.module(repository, name)
            self._activate(instance)
            self.chains.setdefault(instance.identity, [f"{repository.identity}::{name}"])
            return instance
        except (OSError, KeyError, ValueError, ContractError) as exc:
            raise ContractError(f"request chain: {(owner or self.root).identity} -> {reference}\n{exc}") from exc

    def locate(self, reference: str) -> ModuleInstance:
        repository, name = self._producer(self.root, reference)
        return self.module(repository, name)

    def provides(self, producer: str, key: str) -> str:
        try:
            return self.request_module(producer).output(key)
        except (OSError, KeyError, ValueError, ContractError) as exc:
            raise ContractError(f"request chain: {self.root.identity} -> {producer}:{key}\n{exc}") from exc

    def source(self, producer: str, name: str, *, kind: str) -> str:
        """Locate exports/catalogs using the same connection and binding rules."""
        try:
            repo, module = self._producer(self.root, producer)
            instance = self.module(repo, module)
            return self._source(instance, name, kind)
        except (OSError, KeyError, ValueError, ContractError) as exc:
            raise ContractError(f"request chain: {self.root.identity} -> {producer}:{name} ({kind})\n{exc}") from exc

    def _source(self, instance: ModuleInstance, key: str, kind: str) -> str:
        if kind == "python":
            exports = load_python_exports(instance.name, instance.repository.root)
            if key not in exports:
                raise ContractError(f"{instance.identity}: no Python export {key!r}; available: {sorted(exports)}")
            return str(instance.directory / exports[key])
        if kind != "catalog":
            raise ContractError(f"unknown request kind {kind!r}")
        if Path(key).name != key or key in {".", ".."}:
            raise ContractError(f"invalid catalog filename {key!r}")
        path = instance.directory / key
        if not path.is_file():
            raise ContractError(f"missing catalog {path}")
        return str(path)

    def resolve(self, consumer: ModuleInstance, producer: str, key: str,
                *, kind: str = "data") -> str:
        label = f"{consumer.repository.identity}::{consumer.name} -> {producer}:{key} ({kind})"
        chain = self.chains.get(consumer.identity, []) + [label]
        try:
            repo, name = self._producer(consumer.repository, producer)
            instance = self.module(repo, name)
            if kind != "data":
                return self._source(instance, key, kind)
            result = instance.output(key)
            self.edges.setdefault(consumer.identity, {})[instance.identity] = label
            self.chains.setdefault(instance.identity, chain)
            self._activate(instance)
            return result
        except (ContractError, OSError, KeyError, ValueError) as exc:
            raise ContractError("request chain: " + " -> ".join(chain) + f"\n{exc}") from exc

    def inspect(self) -> list[dict[str, str]]:
        return [{"project": item.repository.identity, "module": item.name,
                 "checkout": str(item.repository.root), "out": item.config["out"],
                 "namespace": item.namespace} for item in self.requested.values()]


class WorkflowAssembly:
    """Import a growing module closure, once per instance, before DAG planning.

    Requests during a module import enqueue producers. Imports occur after that
    module returns, at the root modifier, using Snakemake's module/use-rule API.
    """

    def __init__(self, workflow: Any, root: str | Path, config: Mapping[str, Any],
                 *, configfile: str = "config.yaml") -> None:
        if getattr(workflow, "_contracts_assembly", None) is not None:
            raise ContractError("one WorkflowAssembly is allowed per workflow")
        self.workflow = workflow
        self.resolver = RepositoryResolver(root, config, configfile=configfile)
        self.imported: set[tuple[str, str]] = set()
        self.rule_owners: dict[str, ModuleInstance] = {}
        # Output claims of the rules checked so far, and the owned rules still to check.
        self._outputs: dict[Path, tuple[ModuleInstance, str]] = {}
        self._unchecked: list[Any] = []
        self.requests: list[dict[str, str]] = []
        self.transport: dict[str, Any] = {"importing": False, "registered": [], "repositories": {}}
        workflow._contracts_assembly = self

    def include(self, *modules: str) -> None:
        for name in modules:
            self.resolver.request_module(name)
        while pending := [i for i in self.resolver.requested.values() if i.identity not in self.imported]:
            instance = pending[0]
            self.imported.add(instance.identity)
            if instance.namespace in self.workflow.modules:
                raise ContractError(f"Snakemake module namespace collision: {instance.namespace}")
            self.workflow.module(name=instance.namespace, snakefile=str(instance.directory / "Snakefile"),
                                 config=instance.config)
            selected = instance.repository.settings.get("rules", {}).get(instance.name, ["*"])
            default_target = self.workflow.default_target
            # Rules are only ever appended to workflow.rules.
            mark = len(list(self.workflow.rules))
            self.transport["repositories"].update({str(repo.root): {"config": repo.config, "configfile": repo.configfile}
                                                   for repo in self.resolver.repositories.values()})
            # Plain configuration data transports requests even through the
            # small WorkflowLike interface. The project config is referenced,
            # never recursively copied into each dependency's configuration.
            instance.config[CONTEXT_KEY].update(
                config=instance.repository.config, requests=self.requests, state=self.transport)
            self.transport["importing"] = True
            try:
                self.workflow.modules[instance.namespace].use_rules(selected, name_modifier=instance.namespace + "_*")
            except ContractError as exc:
                chain = " -> ".join(self.resolver.chains.get(instance.identity, []))
                raise ContractError(f"request chain: {chain}\n{exc}") from exc
            finally:
                self.workflow.default_target = default_target
                self.transport["importing"] = False
            self.transport["registered"].append(list(instance.identity))
            for rule in list(self.workflow.rules)[mark:]:
                self.rule_owners[rule.name] = instance
                self._unchecked.append(rule)
            while self.requests:
                request = self.requests.pop(0)
                if request.get("kind") == "directory":
                    self.resolver.request_module(request["producer"], owner=instance.repository)
                else:
                    self.resolver.resolve(instance, request["producer"], request["key"], kind=request.get("kind", "data"))
        self._check_rule_outputs()
        self._check_rule_cycles()

    def _check_rule_outputs(self) -> None:
        # Only rules registered since the last successful check are examined, in
        # registration order, against the claims of all earlier ones. A rule that
        # raises stays unchecked, with the rules after it, until a check succeeds.
        checked = 0
        try:
            for rule in self._unchecked:
                owner = self.rule_owners.get(rule.name)
                if owner is not None:
                    self._claim_outputs(rule, owner)
                checked += 1
        finally:
            del self._unchecked[:checked]

    def _claim_outputs(self, rule: Any, owner: ModuleInstance) -> None:
        for path in rule.output:
            if str(path).startswith(("http://", "https://", "s3://")):
                continue
            output = Path(str(path))
            # Resolve the writable parent tree, not a symlink artifact's
            # final component: distinct ln -sf outputs can expose one source.
            physical = output.parent.resolve() / output.name
            if physical in self._outputs and self._outputs[physical][0].identity != owner.identity:
                other, other_rule = self._outputs[physical]
                raise ContractError(f"output collision: {other.identity} ({other_rule}) and "
                                    f"{owner.identity} ({rule.name}) claim {path}")
            self._outputs[physical] = owner, rule.name

    def _check_rule_cycles(self) -> None:
        # Reciprocal module requests can connect different, acyclic rules.
        # Only exact registered output/input edges prove a static data cycle.
        # Snakemake checks wildcard/dynamic cycles when planning selected jobs.
        rules = list(self.workflow.rules)
        producers = {str(path): rule.name for rule in rules for path in rule.output}
        graph = {rule.name: [(producers[str(path)], str(path)) for path in rule.input
                            if not callable(path) and str(path) in producers] for rule in rules}
        done: set[str] = set()

        def visit(name: str, stack: list[str], paths: list[str]) -> None:
            if name in stack:
                raise ContractError("dependency cycle: " + " -> ".join(
                    f"{rule} [{path}]" for rule, path in zip(stack, paths)) + f" -> {name}")
            if name in done:
                return
            for producer, path in graph[name]:
                visit(producer, stack + [name], paths + [path])
            done.add(name)

        for name in graph:
            visit(name, [], [])

    def require(self, producer: str, key: str) -> str:
        """Resolve a root request and register its producer closure immediately."""
        path = self.resolver.provides(producer, key)
        self.include()
        return path

    def catalog(self, producer: str, filename: str = "publication_metrics.json") -> str:
        return self.resolver.source(producer, filename, kind="catalog")
