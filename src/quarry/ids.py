"""Identifiers as CURIEs, with the registry and the parsing taken from refs: Bioregistry's
canonical prefixes from refs' pinned snapshot, refs' shared local schemes, and this
catalog's own local declarations. Prefix lookup is case-insensitive and accepts
synonyms; local ids are kept as given and matched against the prefix's pattern.

Refs raises `RefsError`; this module is the boundary that turns it into `QuarryError`
with the same kind."""
from __future__ import annotations

from collections.abc import Iterable

import refs.ids
from refs.dialect import check_pattern
from refs.errors import RefsError
from refs.ids import Curie, Scheme
from refs.registry import Collision, LocalScheme, Registry

from quarry.catalog import Catalog, Finding
from quarry.errors import QuarryError

__all__ = ["Collision", "Curie", "LocalScheme", "Registry", "Scheme", "check_ids", "collisions",
           "doi_key", "local_schemes", "normalize", "parse", "parse_doi", "registry_for", "resolve"]

# refs words these two refusals for any caller; quarry points at its own command.
_BARE_ACCESSION = "`quarry id normalize` takes a bare accession"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _quarry_error(error: RefsError, text: str) -> QuarryError:
    if error.kind == "ambiguous_id":
        return QuarryError("ambiguous_id", f"{text!r} needs a prefix; {_BARE_ACCESSION}")
    if error.kind == "not_a_curie":
        return QuarryError("not_a_curie", f"{text!r} is not <prefix>:<id>; {_BARE_ACCESSION}")
    if error.kind == "unsupported_pattern":
        # Only a refused scheme raises this at parse time, and refs words it "<prefix>: <reason>".
        prefix, _, reason = error.detail.partition(": ")
        return QuarryError(error.kind, f"refs refuses every id under {prefix}: its upstream pattern "
                                       f"has no portable form ({reason})")
    return QuarryError(error.kind, error.detail)


def pattern_refusal(pattern: str) -> RefsError | None:
    """Why `pattern` is outside refs' pattern dialect (kind `unsupported_pattern`, with the
    position), or None when it is inside."""
    try:
        check_pattern(pattern)
    except RefsError as error:
        if error.kind != "unsupported_pattern":
            raise
        return error
    return None


def local_schemes(catalog: Catalog) -> list[LocalScheme]:
    """Every local prefix the catalog's resources declare whose pattern is in refs' dialect,
    in catalog order. One outside the dialect is left out here, as a colliding one is, and
    `catalog.check` reports it."""
    return [LocalScheme(prefix, resource.name, local.pattern, local.uri_format, local.why)
            for resource in catalog.resources.values() for prefix, local in resource.local_prefixes.items()
            if pattern_refusal(local.pattern) is None]


def collisions(catalog: Catalog, base: Registry | None = None) -> list[Collision]:
    """The conflicts between the catalog's local declarations and `base` (refs' default
    registry unless given), and among the declarations themselves."""
    return (base or Registry.default()).collisions(local_schemes(catalog))


def registry_for(catalog: Catalog, base: Registry | None = None) -> Registry:
    """`base` (refs' default registry unless given) plus the catalog's conflict-free local
    declarations. A declaration that shadows a registry prefix, repeats an earlier one or has
    a pattern outside refs' dialect is left out here and reported by `catalog.check`, so
    `with_local` only ever sees clean declarations."""
    base = base or Registry.default()
    kept: list[LocalScheme] = []
    for scheme in local_schemes(catalog):
        if not base.collisions([*kept, scheme]):
            kept.append(scheme)
    try:
        return base.with_local(kept)
    except RefsError as error:
        raise QuarryError(error.kind, error.detail) from error


def _scheme(registry: Registry, prefix: str) -> Scheme:
    try:
        return registry.scheme(prefix)
    except RefsError as error:
        raise _quarry_error(error, prefix) from error


def parse(text: str, registry: Registry) -> Curie:
    try:
        return refs.ids.parse(text, registry)
    except RefsError as error:
        raise _quarry_error(error, text) from error


def parse_doi(text: str, registry: Registry) -> Curie:
    """Parse a DOI name or doi: CURIE, keeping the local spelling."""
    local = text[4:] if doi_key(text[:4]) == "doi:" else text
    if not local.startswith("10.") or not local.partition("/")[2]:
        raise QuarryError("malformed", f"{text!r} is not a DOI name or doi: CURIE")
    return parse(f"doi:{local}", registry)


def doi_key(text: str) -> str:
    """The DOI comparison key: fold ASCII letters and preserve all other characters."""
    return text.translate(_ASCII_LOWER)


def check_ids(texts: Iterable[str], registry: Registry) -> list[Finding]:
    findings = []
    for text in texts:
        try:
            parse(text, registry)
        except QuarryError as error:
            findings.append(Finding(error.kind, text, error.detail))
    return findings


def _matches(scheme: Scheme, local: str) -> bool:
    try:
        return scheme.pattern is not None and scheme.matches(local)
    except RefsError as error:
        raise QuarryError(error.kind, error.detail) from error


def normalize(text: str, registry: Registry, owned: Iterable[str]) -> Curie:
    _, separator, _ = text.partition(":")
    if separator:
        return parse(text, registry)
    prefixes = set()
    for prefix in owned:
        canonical = registry.canonical(prefix)
        if canonical is None:
            raise QuarryError("unknown_prefix", f"{prefix!r} is not a known prefix")
        prefixes.add(canonical)
    matches = sorted(p for p in prefixes if _matches(_scheme(registry, p), text))
    if not matches:
        raise QuarryError("unknown_id", f"{text!r} matches no prefix a catalog resource owns")
    if len(matches) > 1:
        raise QuarryError("ambiguous_id", f"{text!r} matches {', '.join(matches)}; write it as <prefix>:{text}")
    return Curie(matches[0], text)


def resolve(curie: Curie, registry: Registry) -> list[str]:
    uri = _scheme(registry, curie.prefix).uri_format
    return [uri.replace("$1", curie.local)] if uri else []
