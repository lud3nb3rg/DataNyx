"""DataNyx: describe data to an AI agent without showing it the data."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace

from .keys import Evidence, apply_evidence
from .privacy import KeyPolicy
from .renderers import RENDERERS
from .schema import DataSchema
from .selection import apply_selection
from .sources import Source, SourceError, describe_folder, resolve_source, table_folder_source
from .sources.files import remote_url
from .text import DEFAULT_MODEL

__version__ = "0.2.0"


def extract(
    target: str,
    source: str | None = None,
    policy: KeyPolicy | None = None,
    namespace: str | None = None,
    recursive: bool = False,
) -> DataSchema:
    """Build a value-free schema for a file path, "-" for stdin, a database URL or a folder.

    `namespace` picks a database schema; the database's default is used otherwise.
    For a folder, every readable file in it is described (and in its subfolders,
    when `recursive` is set); `source` then limits which files are read.
    """
    target = remote_url(target) or target  # A URL may be named by an environment variable.
    policy = _with_evidence(policy or KeyPolicy(), target)
    try:
        schema = _read(target, source, policy, namespace, recursive)
    except RecursionError:
        raise SourceError("input is too deeply nested") from None
    schema = apply_selection(schema, policy)
    if _wants_evidence(policy) and policy.evidence is not None:
        schema = apply_evidence(schema, policy.evidence)
    missing = _missing_hints(schema, policy)
    return replace(schema, notes=(*schema.notes, *missing)) if missing else schema


def _wants_evidence(policy: KeyPolicy) -> bool:
    return bool(policy.infer_keys or policy.column_hints or policy.public_columns)


def _with_evidence(policy: KeyPolicy, target: str) -> KeyPolicy:
    """The policy with somewhere to gather evidence from the values, when a hint drawn from them was asked for."""
    if not _wants_evidence(policy) or policy.evidence is not None:
        return policy
    evidence = Evidence(keys=policy.infer_keys, profiles=policy.column_hints, public=policy.public_columns)
    if policy.public_columns and not os.path.isdir(target):
        # So `orders.status` can name a single file. Used only to match a declaration; never output (a URL's query is dropped).
        evidence.file = os.path.basename(target.split("?")[0].replace("\\", "/"))
    return replace(policy, evidence=evidence)


def _read(target: str, source: str | None, policy: KeyPolicy, namespace: str | None, recursive: bool) -> DataSchema:
    """The schema of a file, a database, a table stored as a folder (Delta, Iceberg) or a folder of files."""
    if not os.path.isdir(target):
        return resolve_source(target, source).extract(target, policy, namespace)
    if namespace is not None:
        raise SourceError("a schema can only be selected for SQL databases")
    table_source = table_folder_source(target, source)
    if table_source is not None:
        return table_source.extract(target, policy, namespace)
    return describe_folder(target, source, policy, recursive)


def _missing_hints(schema: DataSchema, policy: KeyPolicy) -> list[str]:
    """Notes for each hint that was asked for but that this source couldn't give."""
    notes: list[str] = []
    if _wants_evidence(policy) and policy.evidence is not None:
        if policy.public_columns and not policy.evidence.tables:
            notes.append("no values were listed for public columns: this kind of source can't give them without reading rows")
        if policy.column_hints and not any(_has_profile(e) for e in schema.entities):
            notes.append("no column hints: this kind of source can't give them without reading rows, or no table had enough rows")
        if policy.infer_keys and not any(e.foreign_keys or e.inferred_unique_keys or _has_unique(e) for e in schema.entities):
            notes.append("no unique columns or joins were inferred; this kind of source may not support it, or no key-looking column qualified")
    if policy.scale_hints and not any(entity.scale for entity in schema.entities):
        notes.append("no row-count hints: this kind of source can't give one without reading it")
    return notes


def _has_profile(entity) -> bool:
    node = getattr(entity.node, "items", entity.node)
    return any(field.profile for field in getattr(node, "fields", {}).values())


def _has_unique(entity) -> bool:
    node = getattr(entity.node, "items", entity.node)
    return any(field.unique for field in getattr(node, "fields", {}).values())


def render(schema: DataSchema, output_format: str = "json-schema") -> str:
    """Render a schema in one of the formats listed in `RENDERERS`."""
    return RENDERERS[output_format](schema)


def schema_of(
    target: str,
    output_format: str = "json-schema",
    *,
    source: str | None = None,
    map_paths: Iterable[str] = (),
    keep_names: Iterable[str] = (),
    namespace: str | None = None,
    recursive: bool = False,
) -> str:
    """The schema of `target` as text, in one call.

    >>> print(datanyx.schema_of("customers.csv", "text"))

    Raises `SourceError` with a message that never quotes the data. Use `extract` and
    `render` instead to get the schema as objects, or to see its `notes`.
    """
    policy = KeyPolicy(map_paths=frozenset(map_paths), keep_names=frozenset(keep_names))
    schema = extract(target, source, policy, namespace, recursive)
    return render(schema, output_format)


def anonymize_text(
    text: str,
    *,
    model: str = DEFAULT_MODEL,
    hide: Iterable[str] = (),
    keep: Iterable[str] = (),
    keep_entity: Iterable[str] = (),
) -> str:
    """`text` with names and identifiers replaced by placeholders such as <PERSON_1>.

    Needs `datanyx[text]` and a spaCy model. Best effort: review the result.
    """
    from .text import Detector, PatternDetector, SecretDetector, SpacyDetector, anonymize

    detectors: list[Detector] = [PatternDetector(), SecretDetector(), SpacyDetector(model)]
    return anonymize(text, detectors, hide, keep, keep_entity)


def synthesize(schema: DataSchema, rows: int = 100, seed: int | None = 0, messy: bool = False):
    """Fake data matching `schema`, as a list of `datanyx.synth.Table`. See `datanyx.synth`.

    `messy` adds the flaws real data has (padded text, "n/a" among numbers, repeated rows), all invented."""
    from .synth import synthesize as generate

    return generate(schema, rows, seed, messy)


__all__ = [
    "DataSchema",
    "KeyPolicy",
    "Source",
    "SourceError",
    "anonymize_text",
    "extract",
    "render",
    "schema_of",
    "synthesize",
]
