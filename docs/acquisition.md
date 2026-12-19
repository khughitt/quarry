# Acquisition plans and successor protocol

Type: data model, protocol; document types 1. Acquisition plan JSON formats are
currently unversioned; `quarry successors` implements protocol
`quarry-successors-v1`. This defines static and traversal plan schemas, the
offline successor exchange between `science acquire` and `quarry successors`,
and their drift and refusal contracts. The [CLI guide](cli.md#generate-an-acquisition-plan)
covers plan generation commands, and the [JSON model](output.md) covers general
CLI envelopes, `files --acquisition` requests and runtime error formats.

## Plan envelope

Both static plans (`quarry files <CURIE> --plan`) and traversal plans
(`quarry plan <resource> --parameters <path>`) emit one JSON object with no
`null` fields and no retrieval bounds (retrieval bounds belong to `science`).
Both `--json` and pretty modes emit JSON on stdout (runtime error formatting on
stderr still follows the selected output mode; see
[Runtime CLI errors](#runtime-cli-errors)).

| Field | Applies to | Meaning and allowed values |
| --- | --- | --- |
| `title` | All plans | Plan title string: record title (falling back to canonical CURIE) on static plans, or `"<resource> acquisition"` on traversal plans. |
| `locator` | All plans | Dataset locator string: `accession:<CURIE>` on static plans, or `instrument:quarry/<resource>/<hex>` on traversal plans where `<hex>` is the lowercase SHA-256 of the RFC 8785 canonical JSON of normalized `parameters`. |
| `resource` | All plans | Owning catalog resource ID string. |
| `native` | All plans | Provider request provenance array. On static plans: ordered HTTP lookup objects `{"method": string, "url": string[, "body": string]}` recorded during file lookup with credentials redacted (`body` omitted unless the lookup sent `native_body`). On traversal plans: ordered array of seed URL strings (`[url, ...]`). |
| `parameters` | All plans | Normalized input parameter object. On static plans: `{"curie": "<canonical CURIE>", "files": [<glob>, ...]}` (`files` is `[]` when no `--file` globs were passed). On traversal plans: the resource-specific normalized parameter object (exact required keys only). |
| `seeds` | All plans | Nonempty ordered array of seed request objects (`{url, member[, expected]}`). |
| `traversal` | Traversal only | Traversal version name string (`<resource>-v1`). Omitted on static plans. |
| `traversal_identity` | Traversal only | `sha256:<64 lowercase hex>` digest over `traversal` (UTF-8), the executed `src/quarry/adapters/<stem>.py` source bytes, and `src/quarry/catalog/resources/<resource>.toml` bytes, each prefixed by its 8-byte unsigned big-endian byte length. Omitted on static plans. |
| `politeness` | Traversal only | Single-entry object `{hostname: min_interval}` mapping the primary route URL's hostname to its catalog `min_interval` in seconds. Omitted on static plans. |

Static plans convert `files --acquisition` requests without loss by renaming
each selected resource's `name` to `member` in `seeds`. Neither `verified` nor
`inventory` enters static plans.

## Seed, request and child objects

One JSON object shape is used for every element of `plan.seeds`, every `request`
object inside a `quarry successors` batch item, and every `child` object
emitted by `quarry successors`.

| Field | Meaning and allowed values |
| --- | --- |
| `url` | Required HTTP(S) URL string to retrieve (validated by acquisition URL rules on static plans). |
| `member` | Required relative member path string within the acquired dataset (for static plans, the unique file `name` from `files --acquisition`). |
| `expected` | Optional `sha256:<64 lowercase hex>` digest string. Omitted when no SHA-256 expectation is known at that stage (for example, static files without a published SHA-256 or traversal requests outside SILSO's manifest-derived children). |

## Traversal providers

`quarry plan` builds traversal plans offline for five resources. Parameter
objects must contain the exact required keys; extra, missing or invalid fields
and empty seed sets are rejected.

| Resource (`traversal`) | Normalized `parameters` | Seed and expansion behavior |
| --- | --- | --- |
| `hek` (`hek-v1`) | `{"event_types": [str, ...], "windows": [[start_utc, end_utc], ...]}` | Unique sorted two-letter uppercase event types and unique sorted half-open UTC-offset windows normalized to `Z` (`start < end`). Seeds `pages/<event>/<start>_<end>/1.json` (colons replaced by `-`) and pages until `overmax` is `false` (rejects empty incomplete pages). |
| `donki` (`donki-v1`) | `{"catalogs": {<endpoint>: <catalog>, ...}, "windows": [[start_date, end_date], ...]}` | Maps DONKI endpoints (`FLR`, `CME`, `SEP`, `IPS`, `MPC`, `GST`, `RBE`, `HSS`) to `[A-Za-z0-9_-]+` catalog names across unique sorted inclusive ISO date windows (`end >= start`, at most 60 inclusive dates). Seeds `<endpoint>/<catalog>/<start>_<end>.json`; leaf responses must be JSON arrays. |
| `goes-xrs` (`goes-xrs-v1`) | `{"observatory": "GOES-<NN>", "product": str, "start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}` | One resolved GOES-R satellite (`GOES-16`..`GOES-19`), one resolved XRS L2 product, and inclusive ISO dates (`end >= start`). Seeds `listings/root.html`, walks matching year and month HTML directory listings, and yields daily granules `goes<NN>/l2/data/<product>/<YYYY>/<MM>/<filename>`. |
| `silso` (`silso-v1`) | `{"series": [str, ...], "formats": [str, ...]}` | Unique sorted known SILSO series and `txt`/`csv` formats. Seeds `manifest-paired.sha256` and emits one child per selected `<series>.<format>` carrying `"expected": "sha256:<hex>"`. |
| `biostudies` (`biostudies-v1`) | `{"facet.organism": "Homo sapiens", "pageSize": int}` | Exact `"Homo sapiens"` label and integer `pageSize` in `1..100` (booleans rejected). Seeds `counts/before.json` (`page=1&pageSize=1`), follows cursor pages `listings/page-<ordinal>.json`, emits one `studies/<accession>.json` per unique valid ArrayExpress accession, and on `nextCursor: null` emits `counts/after.json` with the same numbered query as `counts/before.json`. |

For `biostudies-v1`, `quarry` validates each held response (exact integer
`totalHits >= 0` with `isTotalHitsExact: true`, `page: 1`, `pageSize: 1` on
count files; matching `accno` and a `section` object on study files). `science`
replays the request graph, and its data projection checks the whole member set
and requires both exact counts to equal the number of distinct accessions. The
resulting evidence describes retrieval from the live index over the recorded
interval.

## Successor protocol (`quarry-successors-v1`)

**Participants.** The caller (`science acquire`) fetches HTTP(S) responses,
enforces retrieval bounds and politeness, and holds response files on local
disk. The worker (`quarry successors`) runs offline over stdin/stdout using
compact JSON Lines (one JSON object per line, flushed per reply), compiling and
executing only the hashed adapter source bytes read from disk.

**Ordered exchange.**

1. **Open.** Caller sends `{"plan": <traversal-plan>}`. Worker loads
   `Adapter(plan["resource"])`, confirms `plan["traversal"] == adapter.name`,
   compares `plan["traversal_identity"]` against `adapter.identity`, and
   reconstructs `adapter.plan(plan["parameters"])` to compare against `plan`.
   On match, worker replies `{"identity": "<adapter.identity>"}` and waits for
   frames. Mismatches end the exchange (see [Failures and drift](#failures-and-drift)).
2. **Expand batch.** Caller sends `{"items": [{"seq": <seq>, "request": <request>, "path": "<local-path>"}, ...]}`
   containing 1 to 128 ordered items (`request` uses `{url, member[, expected]}`).
   Worker recomputes `identity = adapter.current_identity()` and replies
   `{"identity": "<identity>", "count": <len(items)>}`. If `identity` changed,
   the worker ends the exchange immediately. Otherwise, for each item in order,
   the worker expands the held file at `path` and emits zero or more
   `{"seq": <seq>, "child": <request>}` frames followed by
   `{"seq": <seq>, "done": true}`, or `{"seq": <seq>, "error": "<detail>"}` on
   a per-item provider refusal.
3. **Sync barrier.** Before committing a recovery prefix, caller sends
   `{"sync": true}`. Worker recomputes `adapter.current_identity()` and replies
   `{"identity": "<current-identity>", "synced": true}` without closing. The
   caller requires the returned `identity` to equal the opened identity and
   `"synced": true`.
4. **Close.** Caller closes stdin (EOF); worker exits 0.

## Failures and drift

### Opening and mid-exchange drift

Drift replies are written to stdout as JSONL frames (no runtime error envelope
on stderr); opening and batch drift replies end the exchange with exit 0, while
`sync` replies leave the exchange open:

- **Opening `traversal_identity` mismatch:** when
  `plan["traversal_identity"] != adapter.identity`, the worker replies
  `{"identity": "<adapter.identity>"}` **without** a `drift` key and ends the
  exchange immediately.
- **Opening reconstructed plan mismatch:** when `traversal_identity` matches
  but `adapter.plan(plan["parameters"]) != plan` (for example, altered `seeds`,
  `native`, `locator`, `title` or `politeness`), the worker replies
  `{"identity": "<adapter.identity>", "drift": "plan seeds or metadata differ"}`
  and ends the exchange immediately.
- **Mid-exchange identity drift on an `items` frame:** when
  `adapter.current_identity() != adapter.identity`, the worker writes
  `{"identity": "<current-identity>", "count": <len(items)>}` and ends the
  exchange immediately without emitting `child`, `done` or `error` frames.
- **Identity drift on `sync`:** `{"sync": true}` always replies
  `{"identity": "<current-identity>", "synced": true}` and leaves the exchange
  open; the caller refuses a mismatched `identity`.

### Per-item refusals

When an adapter rejects a held response with `ValueError` or `UnicodeError`
(for example, invalid JSON or UTF-8, wrong envelope, empty incomplete HEK page,
repeated BioStudies cursor, invalid or duplicate accession, or malformed SILSO
manifest line), the worker emits `{"seq": <seq>, "error": "<detail>"}` with no
`done` frame for that `seq` and continues processing remaining items in the
batch.

### Runtime CLI errors

In JSON mode, runtime failures emit `{"error": {"kind": "...", "detail": "..."}}`
on stderr with exit 1 (see [Findings and errors](output.md#findings-and-errors));
in the default pretty mode, `quarry files --plan`, `quarry plan` and
`quarry successors` emit plain text `quarry: <detail>` on stderr with exit 1
even though their stdout output is JSON or JSONL. Because `quarry successors`
defines no subcommand `--json` option (`quarry successors --json` exits 2),
requesting JSON error envelopes from `successors` requires the root flag before
the subcommand (`quarry --json successors`) or `QUARRY_FORMAT=json`. Usage
errors emit text on stderr with exit 2.

| Error kind | Command | Cause |
| --- | --- | --- |
| `invalid_plan` | `quarry plan` | Unsupported resource, unreadable or invalid `--parameters` JSON, missing/extra/invalid parameters, or an empty seed list. |
| `invalid_traversal` | `quarry successors` | Malformed JSONL input, missing required plan or frame keys, unknown resource, mismatched `traversal` name, invalid `parameters` during opening reconstruction, `items` outside 1–128 elements, or unreadable held `path` (`OSError`). |

Static `quarry files --plan` uses the [acquisition request](output.md#acquisition-resource)
error kinds (`no_files`, `duplicate_file_name`, `unsupported_transport`,
`upstream_failed`) alongside standard record and identifier lookup failures.
Combining `--plan` with `--acquisition` or `--inventory` exits 2.

### Known gaps

- `quarry successors` accepts only traversal plans (`hek`, `donki`, `goes-xrs`,
  `silso`, `biostudies`); passing a static plan from `files --plan` fails with
  `invalid_traversal`.
- A missing or unreadable held `path` (`OSError`) aborts the worker with
  `invalid_traversal` on stderr rather than emitting a per-item
  `{"seq": <seq>, "error": ...}` frame.
- `quarry` performs no network I/O during `plan` or `successors` and enforces
  no retrieval bounds; bounds, retries, politeness enforcement and offline
  replay verification belong to `science`.
