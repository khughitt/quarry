# Quarry JSON output

Type: data model; document types 1. The CLI JSON formats are currently
unversioned. This describes emitted fields, omission rules and failures for
automation. The [CLI guide](cli.md) covers commands and diagnosis, and the
[literature guide](literature.md) defines publication-specific availability
fields. Ontology release versions describe their own data and do not
version this JSON format.

## Record

Plain `show` emits one record. Search results use the same record structure.

| Field | Meaning and allowed values |
| --- | --- |
| `id` | Canonical CURIE string for the returned record. |
| `resource` | Reporting resource ID string. |
| `kind` | dataset, record or publication. |
| `title` | Title string, possibly empty. |
| `date` | Optional provider-derived date string. Omitted when unknown. |
| `summary` | Optional summary string. Omitted when unknown. |
| `xrefs` | Always-present array of canonical cross-reference CURIE strings. |
| `publication` | Optional publication CURIE. Omitted when unknown. |
| `domain_fields` | Always-present object mapping domain or provider namespaces to string-valued field objects. |

Primary IDs and cross-references use canonical prefixes. Invalid primary
metadata causes `upstream_failed`. Provider-specific interpretation belongs
to the reporting adapter. Literature availability keys and the optional DOI
registration metadata `publisher` string live under `domain_fields.core`.

Biology metadata uses `domain_fields.biology`. Its optional `organism` is
provider organism-name text, optional `taxon` is an ncbitaxon CURIE, and
optional `technology` and `manufacturer` are provider platform-technology
and manufacturer strings. GEO and ENA can supply `organism` and `taxon`
(GEO platform records can also supply `technology` and `manufacturer`,
omitting `taxon` on multi-species platforms). BioStudies supplies the
organism label. Unavailable biology values are omitted. When none is
available, the biology entry is omitted as well.

Heliophysics metadata uses `domain_fields.heliophysics`. Whenever a
heliophysics resource supplies observation time, its records carry ISO 8601
UTC `start` and, when the observation is a span rather than an instant,
`end`—whether or not the search carried `--during` or `--at`. `Result.date`
remains the independent release or archive date (omitted when the resource
provides none). Adapters may include additional string-valued metadata keys
under `domain_fields.heliophysics` when supplied by the provider (such as
`instrument`, `observatory`, `provider`, `fileid`, `event_type`, `source_id`,
`spase_version`, `wavelength`, `jpip_uri`, `requested_at`, `series` and
`product`). Unavailable values are omitted. When none is available, the
heliophysics entry is omitted as well.

NASA ADS metadata uses `domain_fields.ads`. Its optional `citation_count` is a
nonnegative decimal integer string reported by ADS, preserving an explicit
`"0"`. Unavailable counts are omitted, and when no ADS field is available, the
`ads` entry is omitted as well.

## GEO sample metadata report

`show --samples` emits the canonical series `id`, `resource` equal to `geo`,
`sample_count` for the number of GEO sample records returned, and a `fields`
array. Fields include platform ID, sample type, `channel_count`,
`data_processing`, and source name, molecule, organism and submitter
characteristics by channel, when supplied.

| Field row key | Meaning |
| --- | --- |
| `field` | SOFT field name without the `!Sample_` prefix, including the channel suffix when present. |
| `key` | Lowercase, case-folded characteristic label, when a colon followed by whitespace separates it from its value. Unlabelled characteristics have no `key`. |
| `sample_count` | Number of sample records with a nonempty value in this field and, when present, under this characteristic key. |
| `distinct_count` | Number of distinct nonempty value strings. |
| `value_counts` | Object mapping trimmed submitted values to the number of sample records carrying each value. Each sample counts once per value and can carry several values. |
| `numeric_range` | Characteristic rows with a key and only signed or unsigned decimal values have `min` and `max` strings, ordered by numeric value. Units and free text remain in `value_counts`. |

An empty `fields` array means the returned samples supplied no nonempty
value for the reported fields. Totals count samples and do not infer
donors. Sample titles, descriptions and expression data are omitted.

`channel_count` and `data_processing` are the submitter's statements as GEO
serves them. Every `channel_count` is a positive integer; an empty,
non-integer or repeated one fails the request with `upstream_failed`. A
`data_processing` statement can span several values per sample. When either
row's `sample_count` is below the report's `sample_count`, the remaining
samples did not state it; a row that is absent means no sample did. Neither
case implies a single channel or unprocessed data. `value_counts` sorts
distinct `data_processing` lines by text, so the listing is not the order of
processing steps; `--sample-rows` keeps each sample's submission order.

## GEO sample rows

`show --sample-rows` emits the canonical series `id`, `resource` equal to
`geo`, `sample_count`, and a `samples` array with one row per validated
GSM accession in response order.

| Sample row key | Meaning |
| --- | --- |
| `id` | Canonical sample CURIE, such as `geo:GSM1`. |
| `fields` | Object containing the submitted `title`, `channel_count`, `data_processing`, `source_name_ch<N>` and `characteristics_ch<N>` fields when present. Each key maps to an array of trimmed values in submission order, including repeats. |

Characteristics retain their submitted labels and text, including an explicit
empty value such as `tissue:`. Entirely blank or absent fields have no key,
except that a blank `channel_count` fails the request, and a sample without any of these fields has an empty `fields` object.
The full response must pass validation before any rows are emitted.

## Search report

The report contains `domain` (selected domain ID), `results` (record array),
`coverage` (one row per selected resource) and `warnings` (string array).

## Record-search coverage

| Coverage field | Meaning and allowed values |
| --- | --- |
| `resource` | Selected resource ID string. |
| `native` | Sent provider query string, or null when query preparation failed before it was built. Absent on a skipped row. |
| `match` | exact, expanded, native, doi, or none for a search with only filters. |
| `time` | overlap, start or nearest: how records met `--during` or `--at`. Present only when the search carried one; absent on a skipped row. |
| `total` | Provider-reported total, verified DOI count, or null when unknown. Absent on a skipped row. |
| `returned` | Integer count. Zero on failure. Absent on a skipped row. |
| `complete` | total, short-page, limited, failed or skipped. |
| `error` | Present on failure as an object with string `kind` and `detail`. |
| `reason` | Present on skipped rows as an explanatory string. |

Skipped rows contain only resource, match, complete and reason.
A failed row keeps its `time`. Failed rows
occur with `--allow-partial`, retain a nullable native query and total,
and carry returned 0. Duplicate IDs or a listing that cannot establish
completeness cause `incomplete_listing`. A caller-specified limit can produce
limited coverage. Provider warnings are gathered at report level.

DOI lookup coverage uses `match: "doi"`, including skipped and failed
rows. `native` exposes the provider candidate query or arXiv's
`id_list=<id>`. With `complete: "total"`, both `total` and `returned`
count verified records after the provider's candidates were checked to
exhaustion. Both are zero when the complete listing provides no verified
record. The report describes coverage of the selected indexes.

## File listing

The listing contains canonical record `id`, owning `resource` and a `files`
array. An empty array is allowed. For GEO series, `files` always includes the
HEAD-verified series matrix file(s) (`GSE<n>_series_matrix.txt.gz` or one
`GSE<n>-GPL<m>_series_matrix.txt.gz` per platform) ahead of listed
supplementary files, so default `--acquisition` and `--plan` selections for a
GEO series include its matrix file(s).

## File

| File field | Meaning and allowed values |
| --- | --- |
| `name` | File name string used by case-sensitive glob selection. |
| `urls` | Always-present array of location strings, including unsupported transports. |
| `size` | Optional integer byte count. Omitted when unknown. |
| `checksums` | Optional object of algorithm names to digest strings. Omitted when empty. |
| `media_type` | Optional media-type string. A listed directory can use inode/directory. |
| `license` | Optional provider licence text string. Omitted when unknown. |
| `verified` | Optional verification method string (`"head"` when a HEAD request returned HTTP 200 in this call). Omitted for URLs only listed from metadata. Set by GEO on series matrices and platform `GPL<n>.annot.gz` files. |
| `inventory` | Optional archive inventory, present only on archive rows (`.tar`, `.tar.gz`, `.tgz`, `.zip`, case-insensitive) when `--inventory` is requested. Either `{"source": "filelist.txt", "members": [...]}` (a nonempty array of `{"name": string, "size": integer byte count, "type": string}` objects) or `"unknown"` when no inventory exists or `suppl/filelist.txt` returned HTTP 404. |

Known optional fields are emitted even when their values are empty strings
or zero. Listing URLs alone does not establish retrieval permission or uptime.
Under `--inventory`, GEO populates `GSE<n>_RAW.tar`'s `size` from the
`filelist.txt` `Archive` row when unset without setting `verified: "head"`,
omits `filelist.txt`'s un-zoned `Time` column, and never emits archive members
as top-level `File` rows. A missing `filelist.txt` (HTTP 404) yields
`inventory: "unknown"`, never an empty member list; a malformed `filelist.txt`
body or non-404 HTTP failure raises `upstream_failed`. Neither `verified` nor
`inventory` enters acquisition requests or static plans.

## Acquisition request

The request contains `title` (record title, falling back to its CURIE),
`locator` (accession: followed by the canonical record CURIE) and
`resources` (a nonempty array of selected resources).

## Acquisition resource

| Selected resource field | Meaning and allowed values |
| --- | --- |
| `name` | Unique file name string within this request. |
| `url` | One validated HTTP(S) location string, preferring HTTPS. |
| `expected` | Optional sha256: followed by 64 lowercase hexadecimal digits. |

Empty selections fail with `no_files` and repeated names with
`duplicate_file_name`. URL validation refuses userinfo, fragments, missing
hosts, whitespace/control/non-ASCII characters, malformed path escapes,
invalid ports, port zero and invalid bracketed hosts. A selected file without
a suitable URL causes `unsupported_transport`. A malformed published
SHA-256 causes `upstream_failed`. Other checksum algorithms are omitted
from the request. Licence metadata remains in the ordinary file listing.

## Term

| Term field | Meaning and allowed values |
| --- | --- |
| `id`, `label`, `resource` | Required canonical CURIE, label text and reporting resource ID. |
| `definition` | Optional text, omitted when unknown. |
| `synonyms` | Optional nonempty array of synonym objects. |
| `xrefs` | Optional nonempty canonical CURIE array. |
| `obsolete` | Present only when true. Absence means false. |
| `replaced_by` | Optional replacement CURIE, omitted when unknown. |
| `consider` | Optional nonempty alternative CURIE array. |

Unusable primary IDs fail. Unusable optional cross-references are omitted
with warnings. Search can return reduced terms without definitions.

## Synonym

A synonym has `text` (string) and `scope` (exact, related, narrow or broad).

## Release

A release always has `resource` (ID string), `version` (provider version
string or null) and `loaded` (provider load-time string or null).
OLS may derive a missing version from a date in its version IRI.

## Term show

Term show contains `term`, `release` and `warnings` (string array).

## Term ancestors

Ancestors contains a reduced `term` with id and label, `relation` equal to
is_a, an `ancestors` array of id/label pairs, `release` and `warnings`.
The output has no domain field. Imported ontology terms can occur.

## Term search

Term search contains `domain`, `terms` (term array), `coverage` and
`warnings`.

## Term coverage

Each term coverage row has `resource`, `native` (query-string
parameters excluding paging), `exact` (boolean), `total` and `returned`
(integer counts), `complete` (total or limited), and a `release` object.
Term search has no partial-failure mode.

## Identifier normalization result

The object has `id`, the canonical CURIE string. No bare-accession match
causes `unknown_id`, and several matches cause `ambiguous_id`.

## Identifier resolution result

The object has canonical `id` and a nonempty `urls` array of resolver URL
strings. A scheme without a URL format causes `no_resolver`.

## Domains list

Domains list has a `domains` array. Each row has `id` and `summary` strings,
`includes` (domain ID array), effective `resources` (resource ID array)
and `beliefs_contract` (the name of the beliefs domain contract the domain
corresponds to, or null). The name is the only thing a domain declares about
the contract: quarry does not read beliefs. Included domains contribute
resources once.

## Resources list

Resources list has selected `domain` and `resources` rows. Each row has
`id`, `name`, `roles` (role array) and `prefixes` (owned canonical-prefix
array, including local declarations). Role/route filters narrow the rows.

## Resource show

Resource show emits `id`, `name`, `adapter` (Python module string, or null for
roles without verbs),
`roles`, `prefixes`, `routes`, `local_prefixes`, `bare_normalize`, `fairsharing`
and `pitfalls`. Roles and routes are nonempty. Prefixes and pitfalls can be
empty. `bare_normalize` is a boolean indicating whether `id normalize` may infer
this resource's owned prefixes from bare accessions (default `true`; when
`false`, callers supply qualified CURIEs). `fairsharing` is a string or null.
Here prefixes contains the explicit registry-prefix array. Local declarations
are separate in local_prefixes.

Allowed roles are identifier-scheme, vocabulary, ontology, data-model,
repository, knowledgebase and literature-index. Resource IDs and domain IDs
are catalog names. Catalog loading rejects missing required keys, mistyped
fields and unknown keys. Validation rejects unknown roles, invalid prefix
ownership and incomplete pitfalls.

## Local prefix

The local-prefix map is keyed by prefix. Each value contains `pattern` (refs-dialect
pattern string), `uri_format` (string with a $1 substitution) and `why`
(explanatory string).

## Pitfall

A pitfall has nonempty string `summary`, `handling`
and `evidence`. Public evidence retains probe facts and usable references.

## Route

| Route field | Meaning and allowed values |
| --- | --- |
| `kind` | rest, query-endpoint, bulk or local-tool. |
| `url` | Route base/location string. |
| `min_interval` | Numeric minimum seconds between requests for this service. |
| `service` | Shared throttle identifier string. |
| `auth` | none, optional-key or required-key. |
| `reports_total` | Boolean describing provider total support. |
| `key_env` | Credential environment-variable name string, or null. |
| `keyed_min_interval` | Numeric seconds when a key is supplied, or null. |
| `key_param`, `key_header` | Query/header placement name strings, or null. |
| `key_scheme` | Optional credential header scheme (`bearer`), or null. When `bearer`, the route must be authenticated with `key_env`, `key_header` set to `Authorization`, and no `key_param`; the client sends `Authorization: Bearer <token>`. |
| `page_cap` | Integer page cap, or null. |

All route fields are emitted, including null optional fields. Authenticated
routes require a key variable and a query/header placement. A route with
`key_scheme = "bearer"` requires an authenticated `Authorization` header route
without `key_param`; omitting `key_scheme` preserves raw key placement. A
missing required credential is refused before transport. Names are exposed,
credential values are redacted from request traces and errors.

## Skills build result

The object has `written` and `unchanged`, both arrays of paths relative to
the checkout root. It reports catalog-generated skill regions. Missing skills,
invalid markers or an invalid catalog cause failure.

## Findings and errors

A validation failure from check or id check emits
`{"findings": [{"kind": "...", "where": "...", "detail": "..."}]}` on stdout
with exit 1. Each field is a string identifying the violation, input/path
and explanation. Success is silent.

A runtime failure emits `{"error": {"kind": "...", "detail": "..."}}` on
stderr with exit 1. Wrong command usage emits text on stderr with exit 2.
Pretty mode renders human text for the same outcomes. Check diagnosis is
documented in the [CLI guide](cli.md#diagnose-output-and-failures) and
[developer guide](../AGENTS.md#diagnosing-checks).

## Acquisition plan and successor protocol

Plans have `title`, `locator`, `resource`, `native`, `parameters` and ordered
`seeds`. Each seed has a URL, a member path and an optional expected SHA-256
digest. Static plans retain the lookup metadata and selected file names.
Traversal plans additionally carry `traversal`, `traversal_identity` and
per-host `politeness` hints in seconds. Retrieval bounds belong to science.
The query locator is `instrument:quarry/RESOURCE/HEX`, using the SHA-256
of the RFC 8785 JSON for normalized parameters.

`quarry successors` speaks JSON Lines on standard input and output. Open
with `{"plan":...}` for an identity reply. A reconstructed plan mismatch adds
a `drift` message to that reply and ends the exchange. A data frame contains
`items` with 1–128 ordered objects containing `seq`, `request` and the local
held response `path`. The reply begins with `identity` and `count`. For each
sequence the worker emits zero or more `{seq,child}` frames then
`{seq,done:true}`, or `{seq,error}` on provider refusal. Identity drift ends
the exchange. Before committing a recovery prefix, send `{"sync":true}` and
require a reply with the same identity and `"synced":true`. Closing standard
input finishes the operation. The identity
hash covers the traversal name, executed adapter source and catalog resource
bytes, each framed with its length in eight unsigned big-endian bytes.

The BioStudies traversal seeds `counts/before.json` with the numbered
ArrayExpress facet query at size 1. It follows the returned cursor chain in
`listings/page-{ordinal}.json` and requests one `studies/{accession}.json`
member per listing hit. The terminal listing requests `counts/after.json`
with the same numbered query as the seed. Quarry checks each held response
and Science replays the request graph. The Data projection checks the whole
member set and requires both exact counts to equal the number of distinct
accessions. The resulting evidence describes retrieval from the live index
over the recorded interval.
