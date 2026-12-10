# Authoritative results contract

Version `1.0`. The model is in `src/marketsrecon/results.py` and the schema is
in `src/marketsrecon/results_schema.json`.

This is the one official record of each final call. Source processing writes
structured inputs to `source_records.json`. Reconciliation consumes those
inputs, publishes `<batch>/reconciled/results.json` and projects final CSV/XLSX
files from it.


## 1. Rules

1. **Reconciliation owns final calls.** Exports and summaries read results. They never
   pick a winner, recompute a review flag or resolve a conflict.
2. **Every fact is recorded where it is decided.** Review status, evidence origin and
   pages are structured fields, never read back from wording.
3. **Display strings are for people.** A field marked `display` only reproduces today's
   cells. No logic may read it. A unit test checks that `results.py` never does.
4. **Absence is explicit.** Required fields use `null` for missing values. The
   optional validated-call policy marker and extraction layout can be omitted on historical records. Unknown
   fields are rejected.
5. **Failures stay visible.** Every candidate ends in a result or a failure row.
6. **Portable.** The file holds no machine paths. Hashes bind a cited page to its exact
   source version.
7. **No client text in errors.** Validation messages name fields and identifiers only.
8. **List order counts.** Projections must reproduce today's row order, so the order of
   each list is part of the contract (section 3).
9. **Full ids internally, labels for people.** Records and references store whole
   identifiers. People see readable labels, which are never stored or used as keys
   (section 9).

Progression: `candidate -> validated call -> authoritative result -> analyst-reviewed
result -> exported version`. The analyst step is a separate overlay that
preserves the machine result.

## 2. Reading the field tables

- **Stage**: the pipeline stage that produces the value.
- **Authority**: `auth` is authoritative and may drive logic. `display` is display-only.
  `run` is run-scoped: it says when or by what the record was made, and it is left out of
  every identifier, version and content hash.
- **Projects to**: today's column that the field fills. `-` means it is new.

## 3. Results file and batch

### `ResultsFile`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `schema_version` | `"1.0"` | writer | Constant for this contract version | auth | - |
| `id_scheme` | `"content-sha256-v1"` | writer | Names the identifier rules | auth | - |
| `content_sha256` | sha256 | writer | Hash of the machine content. Summaries record it as the results-file version. It leaves out `batch`, `processing`, every processing reference, attempt records and `decision_ref`, so a code commit or a new run label that changes no output does not mark a summary stale | auth | - |
| `batch` | `Batch` | batch start | Below | auth | - |
| `processing` | list of `ProcessingRef` | each stage | Below | auth | - |
| `documents` | list of `DocumentVersion` | ingestion | Below | auth | - |
| `candidates` | list of `Candidate` | extraction | Below | auth | - |
| `validated_calls` | list of `ValidatedCall` | validation | Below | auth | - |
| `passages` | list of `Passage` | validation, page check | Below | auth | - |
| `decisions` | list of `Decision` | assembly, reconciliation | Below | auth | - |
| `results` | list of `AuthoritativeResult` | reconciliation | Below | auth | `output.csv` rows |
| `failures` | list of `Failure` | the failing stage | Below | auth | Failure rows |

### `Batch`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `batch_id` | id `bat_` | batch start | Section 9 | auth | - |
| `label` | string | batch start | The run name | auth | - |
| `generated_at` | UTC time | writer | When the file was written | run | - |

List order: `results` by `output_ordinal`; `failures` hold source failures in today's file
order, then reconcile failures; `passages` hold page-checked passages in today's audit order
(source row, then passage), then the rest; `decisions` keep their stage's audit order, with
members in today's row order; `candidates` keep pipeline order.

### `ProcessingRef`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `processing_id` | id `prc_` | each stage | Hash of the fields below | run | - |
| `stage` | stage name | each stage | The stage it describes | run | - |
| `code_commit` | string | each stage | `provenance.collect`; may be `unknown` | run | Manifest |
| `working_tree_clean` | boolean or null | each stage | `provenance.collect`; null is unknown | run | Manifest |
| `implementation_sha256` | sha256 | each stage | `provenance.implementation_hash` | run | Manifest |
| `taxonomy_sha256` | sha256 | each stage | Hash of the locked taxonomy file | run | Manifest |
| `prompt_sha256` | map of name to sha256 | each stage | Hash of each prompt the stage used | run | Manifest |
| `model_settings` | list of `ModelSetting` | each stage | Below | run | Manifest |
| `text_layout` | text layout or omitted | extraction | Effective text layout; omitted on historical records and other stages | run | Manifest |

`ModelSetting`: `stage`, `engine`, `model` (or null), `effort` (or null). An omitted
provider setting is null, never guessed.

## 4. Document version

### `DocumentVersion`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `document_version_id` | id `doc_` | ingestion | Section 9 | auth | - |
| `source_id` | string | ingestion | `SourceRecord.source_id` | auth | `source_id` |
| `firm` | string | ingestion | Source list | auth | `Firm` |
| `firm_key` | string | ingestion | `normalize_firm(firm)` | auth | - |
| `title` | string | ingestion | Source list | auth | `Source` |
| `url` | string | ingestion | Source list | auth | `URL` |
| `source_type` | `md`, `txt`, `pdf`, `html` | ingestion | `SourceRecord.source_type` | auth | - |
| `date_text` | string | ingestion | The document date as shown | display | `Date` |
| `date_iso` | date or null | ingestion | Parsed once from the date as day, month, year. Null if that date does not exist. Recency reads this, not a cell | auth | - |
| `date_from` | `md_text`, `txt_text`, `pdf_text`, `html` or empty | ingestion | `date_provenance` | auth | - |
| `group_id` | string or null | batch start | Analyst source group, when one exists | auth | - |
| `source_sha256` | sha256 | ingestion | Hash of the submitted primary file | auth | - |
| `pdf_sha256` | sha256 or null | ingestion | Hash of the PDF. For PDF-only input it equals `source_sha256`; for HTML printed to PDF it hashes the printed file. Null means no PDF | auth | - |
| `pdf_page_count` | integer or null | ingestion | Physical pages in the PDF | auth | - |
| `flagged_pages` | list of pages | ingestion | Pages selected for a visual read | auth | - |
| `scrambled_pages` | list of pages | ingestion | PDF pages with interleaved columns | auth | - |
| `ocr_pages` | list of pages | ingestion | PDF pages read by OCR | auth | - |

## 5. Candidate and validated call

### `Candidate`

One model-proposed call before validation.

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `candidate_id` | id `can_` | extraction | Section 9 | auth | - |
| `document_version_id` | id `doc_` | extraction | The document actually read, never the id the model echoed | auth | - |
| `chunk` | `ChunkRef` | ingestion | Below | auth | - |
| `occurrence` | integer | extraction | Position among identical calls in one chunk | auth | - |
| `sub_asset_raw` | string | extraction | The source's own wording | auth | `sub_asset_raw` |
| `sub_asset_class` | string | extraction | Model's leaf. A failed candidate may hold an invalid label | auth | `sub_asset_class` |
| `taxonomy_match` | `exact`, `semantic`, `none` | extraction | Model | auth | `taxonomy_match` |
| `view` | `O`, `N`, `U`, `UNCERTAIN` | extraction | Model | auth | `view` |
| `call_language` | enumeration | extraction | Model, before any downgrade | auth | - |
| `evidence_kind` | `prose`, `table`, `visual` | extraction | Model | auth | `evidence_kind` |
| `evidence_spans` | list of strings | extraction | Model's verbatim spans | auth | `evidence_quote`, joined with ` ... ` |
| `locator_text` | string | extraction | The model's locator, verbatim | display | `locator` |
| `cited_pages` | list of pages | candidate intake | Section 6 | auth | - |
| `region_label` | string | candidate intake | Section 6 | auth | - |
| `region_specific` | boolean | candidate intake | Whether the locator names a page or character range and a specific region. Section 6 | auth | - |
| `reasoning` | string | extraction | Model | display | `reasoning` |
| `conflict` | boolean | extraction | Model | auth | - |
| `basis` | `stated`, `forecast_delta`, `inferred` | extraction | Model | auth | `basis` |
| `delta_value` | number or null | extraction | Model; forecast delta only | auth | - |
| `delta_unit` | `bp`, `pct` or null | extraction | Model; forecast delta only | auth | - |
| `processing_id` | id `prc_` | extraction | Stage reference | auth | - |
| `model_record` | `ModelRecordRef` or null | extraction | The recorded attempt | run | - |
| `visual_verifier_record` | `ModelRecordRef` or null | validation | The visual verifier's recorded attempt, whether it passed or failed the quote | run | - |

`ChunkRef` records what `chunk_id` encodes, so no one parses it: `chunk_id` (opaque; it
projects to the `chunk_id` column), `kind` (`text_chars`, `native_pdf_pages`,
`paired_pdf_pages`), `pages`, `char_start`, `char_end`.

`ModelRecordRef`: `call_id`, `attempt`. A pointer into `model-records`.

### `ValidatedCall`

A candidate that passed deterministic validation. A hard validation failure has none.

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `call_id` | id `cal_` | validation | Section 9 | auth | - |
| `candidate_id` | id `can_` | validation | Its candidate | auth | - |
| `passage_id` | id `pas_` | validation | Its passage | auth | - |
| `confidence` | 0 to 100 | validation | `confidence.score_candidate`, never a model score | auth | - |
| `band` | `High`, `Medium`, `Low` | validation | `score_band(confidence)` | auth | - |
| `review_status` | `none`, `review`, `strong_review` | validation | `derive_call_review_status` | auth | - |
| `review_policy` | optional `checker_doubt` | validation | New `UNCERTAIN` calls use this policy. Older calls omit it and retain their recorded rule. | auth | - |
| `effective_call_language` | enumeration | validation | After the prose downgrade | auth | `call_language` |
| `read_quality_ok` | boolean | validation | `snapshot_read_quality` | auth | - |
| `evidence_degraded` | boolean | validation | `EvidenceCheck.degraded` | auth | - |
| `visual_unverified_by_text` | boolean | validation | `EvidenceCheck` | auth | - |
| `score_caps` | list of `degraded_evidence`, `visual_unconfirmed`, `forecast_delta`, `inferred`, `checker_unconfirmed`, `checker_thin` | validation | Each rule that held the score below High | auth | - |
| `processing_id` | id `prc_` | validation | Stage reference | auth | - |

## 6. Supporting passages and locators

A passage belongs to one validated call. Two calls citing one text have two passages
that share an `evidence_key`, because the checker's answers belong to each call.

### `Passage`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `passage_id` | id `pas_` | validation | Section 9 | auth | - |
| `call_id` | id `cal_` | validation | Its call | auth | - |
| `document_version_id` | id `doc_` | validation | The source reference | auth | - |
| `source_title` | string | validation | The document's title | auth | `Source` (page audit) |
| `evidence_key` | id `evk_` | validation | Same files, same normalized text, whichever call cites it | auth | - |
| `evidence_kind` | enumeration | extraction | From the candidate | auth | - |
| `spans` | list of strings | extraction | From the candidate | auth | `Verbatim Evidence`, `evidence` |
| `reasoning` | string | extraction | From the candidate | display | `Reasoning` |
| `locator` | `Locator` | candidate intake, page check | Below | auth | - |
| `match_basis` | `whole_page`, `columns`, `pdf_read`, `unverified`, `ambiguous`, `not_found` | page check | Below | auth | - |
| `page_outcome` | `confirmed`, `corrected`, `added`, `ambiguous`, `not_found`, `pdf_read`, `no_pdf`, `not_checked` | page check | `pagecheck.SegmentCheck.outcome` | auth | `outcome` |
| `evidence_origin` | `markdown`, `pdf` | validation | `pdf` when the chunk kind is `paired_pdf_pages`, never from locator wording | auth | - |
| `quote_match` | `exact`, `normalized`, `subsequence`, `key_tokens`, `visual`, `none` | validation | `EvidenceCheck.quote_match`; `none` is today's empty cell | auth | - |
| `checker` | `CheckerFields` | checker | Below | auth | - |

### `Locator`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `cited_pages` | list of pages | candidate intake | The model's claim, parsed once. Printed or physical is unknown | auth | `cited_pages` |
| `pages` | list of pages | page check | Verified pages or retained citations, as specified below | auth | - |
| `found_pages` | list of pages | page check | 1-indexed physical PDF pages holding the quote | auth | `found_pages` |
| `region_label` | string | candidate intake | Table, figure or heading name, with page tokens removed | auth | - |
| `char_span` | `CharSpan` or null | validation | `start` and `end` in the raw snapshot of the passage's origin. Null unless exact offsets exist: a normalized match has offsets only in normalized text | auth | - |
| `display_before_check` | string | page check | Reader-facing locator before the check | display | `locator_before` |
| `display` | string | page check | Reader-facing locator after the check | display | `Locator`, `locator_after` |

### Match basis

| `match_basis` | `page_outcome` | `pages` | `found_pages` | Page verified? |
| --- | --- | --- | --- | --- |
| `whole_page` | `confirmed`, `corrected`, `added` | The one found page | That page | Yes |
| `columns` | `confirmed`, `corrected`, `added` | The one found page, found only by reading columns in order | That page | Yes |
| `pdf_read` | `pdf_read` | The cited pages, inside its chunk and the flagged pages | Empty | Yes |
| `unverified` | `no_pdf`, `not_checked` | The cited pages, an unchecked claim | Empty | No |
| `unverified` | `not_found` | The cited pages, retained after no PDF text match | Empty | No |
| `ambiguous` | `ambiguous` | Empty | Two or more | No |
| `not_found` | `not_found` | Empty, with no page cited or a citation removed by an older writer | Empty | No |

`not_checked` covers a validated call that lost before page check, such as an
arbitrated-out call. It has no page-audit row. A `pdf_read` passage is always `pdf` origin.
A `pdf` origin passage is `pdf_read`, or `not_checked` if it lost before the check.
Its pages stay inside its chunk and the flagged pages.

A `not_found` outcome requires a PDF. When the check finds no text match and the model
cited a page, the original display locator stays and the Reviewer Notes mark the page
as not text-verified. Uncited passages with this outcome have no page-check note.
Previously written results with a removed citation and the `page_removed_not_found`
reason remain readable.

`pages` are physical PDF pages when the page is verified. `cited_pages` keep the
model's claim, so the physical and printed distinction survives. A printed page label
is not recorded today.

### Pages come from fields, not wording

The model returns one `locator` string. The engine reads it at candidate intake
and stores the structured fields.

- `cited_pages` comes from the quote-aware `pagecheck.cited_pages`. A page below 1 is dropped.
- `region_label` is `pagecheck.strip_page(commentary.display_locator(locator))`.
- `region_specific` requires a cited page or character range plus a visual
  region keyword as a whole term or a region separator (` - `, en dash, or
  em dash). For example, `p.5 Table` qualifies and `p.5 Stable` fails.

Nothing downstream reads `locator_text` or any display string again. Every later page comes
from the fields, or from the PDF itself in `found_pages`.

`S&P 500 table` shows why this matters. `confidence._cited_page` reads it as page 500.
`pagecheck.cited_pages` reads no page and `strip_page` keeps the whole string as the region
label. In the contract that candidate has `cited_pages` empty, `region_label` of
`S&P 500 table` and `region_specific` false.

The structured producers and consumers use the fields below. Saved-CSV
adapters retain wording parsing for the documented compatibility boundary.

| Today's read | Replacement |
| --- | --- |
| `confidence.evidence_passes`: `_cited_page(locator)` for scrambled and OCR routing | First of `cited_pages` |
| `confidence.evidence_context`: `_cited_page(locator)` | First of `cited_pages` |
| `confidence._table_or_visual_evidence_passes`: `_cited_page(locator)` | First of `cited_pages` |
| `confidence._has_specific_visual_locator`: page and keyword wording | `region_specific` |
| `assemble._sibling_conflict_notes`: its own `_cited_page` copy | First of `cited_pages` |
| `assemble.assemble_candidates`: `cited_pages(locator)` chunk guard | `cited_pages` and `chunk.pages` |
| `assemble.pdf_chunk_pages`, `chunk_id.startswith("pdf:")` | `chunk.kind` and `chunk.pages` |
| `pagecheck.check_segment`: `PDF_READ_MARKER in locator`, `cited_pages(locator)` | `evidence_origin`, `cited_pages` |
| `pagecheck.verified_page_count`: `cited_pages(locator_after)` | `pages` and `match_basis` |
| `commentary.evidence_origin`: `PDF_READ_MARKER` | `derive_row_origin` over passages |
| Dates in a joined cell | `date_iso` |
| Note markers for near-leaf annotation and review | Recorded `review_reasons`, `review_status` and display notes |
| `pagecheck.check_row`, `rows_with_pdf`, `pdf_map_from_infos`: source title to PDF | `document_version_id` |
| `reconcile.generate_candidates`, `sharedevidence.entries_from_rows`: splitting joined `Source` and `URL` cells | `document_version_id` |
| `commentary._take_label`, `_split_notes`, `parse_full_commentary`, `_align_locators_by_title`: reading cells back into passages | `Passage` fields |

Table or visual evidence requires a specific region, or validation reports
`visual_locator_missing`. The page-audit row uses the firm from its cited
`DocumentVersion` when companion documents use different firm spellings.

### `CheckerFields`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `status` | `off`, `confirmed`, `unclear`, `missing` | validation | `ConfidenceResult.checker_status` | auth | - |
| `supports_view` | `pass`, `unclear` or null | checker | Verdict. `fail` cannot appear: it is a hard failure | auth | - |
| `forward_looking` | `pass`, `unclear` or null | checker | Verdict | auth | - |
| `asset_match` | `pass`, `unclear` or null | checker | Verdict | auth | - |
| `evidence_strength` | `decisive`, `adequate`, `thin` or null | checker | Effective strength, as `ConfidenceResult.checker_strength` | auth | `checker_strength` |
| `note` | string | checker | Verdict note | display | - |
| `model_record` | `ModelRecordRef` or null | checker | The recorded attempt | run | - |

## 7. Authoritative result

Each result is one output row and carries one view. Authoritative validation
and client export require one row per normalized `firm` and `sub_asset_class`.

### `AuthoritativeResult`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `result_id` | id `res_` | reconciliation | Section 9 | auth | - |
| `result_version` | id `ver_` | reconciliation | Section 9 | auth | - |
| `output_ordinal` | integer | reconciliation | Row position, so projections keep today's order | auth | Row order |
| `firm` | string | reconciliation | The kept row's firm | auth | `Firm` |
| `firm_key` | string | reconciliation | `normalize_firm(firm)` | auth | - |
| `sub_asset_class` | locked leaf | reconciliation | The primary call's leaf, or the near-leaf canonical leaf | auth | `Sub-Asset Class` |
| `asset_class_category` | string | reconciliation | Locked taxonomy | auth | `Asset Class Category` |
| `canva_groupings` | string | reconciliation | Locked taxonomy | auth | `Canva Groupings` |
| `asset_class` | string | reconciliation | Locked taxonomy | auth | `Asset Class` |
| `view` | view | reconciliation | The primary call's view | auth | `View` |
| `confidence` | 0 to 100 | reconciliation | The primary call's score | auth | `confidence` |
| `band` | band | reconciliation | `score_band(confidence)` | auth | `band` |
| `basis` | basis | reconciliation | The primary call's | auth | `basis` |
| `checker_strength` | strength or null | reconciliation | The primary passage's | auth | `checker_strength` |
| `call_language` | enumeration | reconciliation | The primary call's effective language | auth | `call_language` |
| `quote_match` | tier | reconciliation | The primary passage's | auth | `quote_match` (`none` is empty) |
| `review_status` | `none`, `review`, `strong_review` | reconciliation | `derive_review_status`: strongest reason severity | auth | `review_flag` |
| `review_reasons` | list of `ReviewReason` | each deciding stage | Section 8. Merges carry forward what the kept rows hold, and a merged row's call reasons move to scope `passage`, bound to that call's passage. Each contributing call's facts and each decision in the lineage must leave their reason, so dropping one cannot unflag a row | auth | - |
| `resolution` | `Resolution` | reconciliation | Below | auth | - |
| `passage_ids` | list of ids | reconciliation | Primary first, then retained passages in row order | auth | - |
| `evidence_origin` | `markdown`, `pdf`, `both` | reconciliation | `derive_row_origin` over passages | auth | `evidence_origin` |
| `lineage` | `Lineage` | reconciliation | Below | auth | - |
| `decision_ref` | `DecisionRef` or null | analyst overlay | Reserved; null when the machine writes the file | run | - |
| `display` | `ResultDisplay` | projection | Below | display | Below |

### `ResultDisplay`

Reproduces today's cells. Display-only. `date` projects to `Date`, `source` to `Source`,
`url` to `URL`, `reasoning` to `Reasoning`, `verbatim_evidence` to `Verbatim Evidence`,
`locator` to `Locator`, `reviewer_notes` to `Reviewer Notes`, `full_commentary` to
`Full Commentary`.

### `ReviewReason`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `code` | registered code | deciding stage | Section 8 | auth | - |
| `severity` | `info`, `review`, `strong_review` | deciding stage | From the registry | auth | - |
| `stage` | stage name | deciding stage | From the registry | auth | - |
| `scope` | `result`, `passage` | deciding stage | `passage` when it qualifies one retained passage | auth | - |
| `passage_id` | id or null | deciding stage | Set when scope is `passage` | auth | - |
| `decision_id` | id or null | deciding stage | The decision behind a judgment reason | auth | - |
| `display_text` | string | deciding stage | The note fragment. May be empty | display | `Reviewer Notes` |

### Resolution and conflicting views

`Resolution`: `status` (`resolved`, `unresolved`) and `unresolved_decision_ids`.

Reconciliation publishes one result per normalized firm and taxonomy leaf.
The exact-leaf pass merges rows that agree. For different views, if every row
has a date and one document is strictly newest, the pass retains only that
document's rows and records the displaced rows in lineage and failure output.
The retained rows merge when they agree. Two conflicting rows give
`UNCERTAIN`. With three or more conflicting rows, the most frequent view wins,
counting `UNCERTAIN` as a vote. A tie gives `UNCERTAIN`.

Each conflict produces one flagged result with all retained passages. The
decision members keep the original views. Two-row conflicts and ties remain
open for review. The exact-leaf rule runs without a model.

The open decision kinds are `reconcile_exact_rule_uncertain`,
`reconcile_near_leaf_needs_human`, `assembly_shared_evidence_failed` and the
historical `reconcile_exact_unresolved` and `reconcile_exact_text_unresolved`.

`assembly_unresolved` is different. Today's arbiter failure keeps neither call: both
become `unresolved_conflict` failure rows and no result exists. The contract records that
decision and links the failure rows, and does not change the policy.

### Lineage and decisions

`Lineage`:

| Field | Meaning |
| --- | --- |
| `primary_call_id` | The call that supplies the view, score and basis |
| `contributing_call_ids` | Every call whose passage the result keeps |
| `displaced_call_ids` | Calls that lost to it and left no passage, such as an exact-pass supersede or an arbitrated-out call |
| `decision_ids` | Decisions on the calls it keeps, plus any decision that displaced a row. A displaced row's own earlier decisions stay out: they describe evidence this result does not hold |
| `processing_ids` | The stages that produced it |

`DecisionMember` is one input row to a decision: `role`, `primary_call_id`, `call_ids`,
`sub_asset_class`, `view`, `confidence`, `band`, `basis`, plus display-only `firm_display`,
`source_display` and `date_display`. A member's leaf, view, basis and score must be its
primary call's. A firm's spelling in an audit can differ from its document's.

`Decision`:

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `decision_id` | id `dec_` | deciding stage | Section 9 | auth | - |
| `stage` | stage name | deciding stage | Must fit the kind | auth | - |
| `kind` | decision kind | deciding stage | Below | auth | - |
| `members` | list of `DecisionMember` | deciding stage | Input rows and their roles. These replace `id(row)` and `id(entry)` | auth | Audit rows; `role` projects to `action` and `mapping_action` |
| `verdict` | `same_claim`, `distinct_claims`, `distinct`, `needs_human` or empty; historical text judgments also `O`, `N`, `U`, `cannot_tell` | exact scope, near-leaf | The categorical verdict. Empty for the conflict rule | auth | `scope_verdict`, `relationship_verdict` |
| `rule` | `same_view_merge`; the conflict rule's `recency`, `majority_view`, `two_row_conflict`, `majority_tie` or `recency_` followed by one of the last three; historical `basis`, `confidence`, `needs_human`, `verbatim_evidence`; or empty | exact scope | `conflict_rule`; historical `resolve_conflict` | auth | `precedence_rule` |
| `rule_detail` | string | exact scope | The rule's detail text, naming the newest document after recency | display | Note text |
| `reason` | string | deciding stage | The model's sentence, or the conflict rule's vote count | display | `scope_reason`, `mapping_reason` |
| `canonical_leaf` | locked leaf or null | near-leaf | The validated canonical leaf. It may be a third leaf of the cluster, not one of the merged rows' | auth | `canonical_leaf` |
| `lanes` | list of strings | near-leaf | Candidate lanes | auth | `candidate_generation_rule` |
| `token_overlap` | string | near-leaf | Maximum overlap, as written today | display | `token_overlap` |
| `processing_id` | id `prc_` | deciding stage | Stage reference | auth | - |
| `model_record` | `ModelRecordRef` or null | deciding stage | The recorded attempt | run | - |

| `kind` | Roles | Effect |
| --- | --- | --- |
| `assembly_same_view` | `winner`, `merged` | Same view in one source or group; passages retained |
| `assembly_stated_over_implied` | `winner`, `merged`, `challenger` | Stated beats inferred; a challenge is recorded |
| `assembly_arbiter` | `winner`, `arbitrated_out` | The arbiter named a winner; losers displaced |
| `assembly_unresolved` | `dropped_unresolved` | The arbiter named no winner; all failure rows |
| `assembly_cross_leaf` | `kept`, `dropped` | One call fanned out across leaves on identical evidence |
| `assembly_shared_evidence` | `kept`, `dropped` | The gate ranked one passage's calls |
| `assembly_shared_evidence_failed` | `kept_unresolved` | The gate failed closed; every call kept, open |
| `assembly_sibling_tripwire` | `kept` | Opposite views on identical evidence; both flagged |
| `reconcile_exact_merge` | `winner`, `merged` | Same view on one firm and leaf; passages retained |
| `reconcile_exact_distinct` | `kept` | Same view on distinct claims identified by the experimental scope or horizon fields; rows stay separate |
| `reconcile_exact_precedence` | `winner`, `superseded` | The ladder picked a view; the loser's passage leaves the row |
| `reconcile_exact_unresolved` | `kept_unresolved` | Scope gate failed, or no unique winner; all stand, open |
| `reconcile_exact_rule_resolved` | `winner`, `merged`, `superseded` | The conflict rule selected the most common view, or the newest document's single view; retained passages stay in that result and superseded rows leave it |
| `reconcile_exact_rule_uncertain` | `winner`, `merged`, `superseded` | Two conflicting rows, or a tie for most common view; retained passages stay in one flagged, open UNCERTAIN result |
| `reconcile_exact_text_resolved` | `winner`, `merged` | Historical: the verbatim evidence supported a definite view; all passages stayed in that result |
| `reconcile_exact_text_unresolved` | `winner`, `merged` | Historical: the text judgment was undecided, failed or skipped; all passages stayed in one flagged UNCERTAIN result |
| `reconcile_near_leaf_merge` | `winner`, `merged` | Same view on related leaves; canonical leaf named |
| `reconcile_near_leaf_supersede` | `winner`, `superseded` | Conflicting views on related leaves. The other view's passage stays in the row |
| `reconcile_near_leaf_distinct` | `kept` | The judge kept a row separate |
| `reconcile_near_leaf_needs_human` | `kept_unresolved` | The judge failed; all stand, open, with no note |

### `DecisionRef`

This optional reference contains `decisions_file` and the full `dec_`
`decision_id`. The machine writer leaves it null. Identifiers, versions and the
content hash exclude it, which preserves machine identity during review.

### `DecisionTarget`

The separate analyst decisions file points to a result with all three full identifiers.

| Field | Type | Why it is required |
| --- | --- | --- |
| `batch_id` | id `bat_` | A content-derived result id can recur in another batch, so this says which run was reviewed |
| `result_id` | id `res_` | The call. It changes when the view, leaf or contributing calls change |
| `result_version` | id `ver_` | The exact content the analyst saw. It moves on a changed page, score or checker answer, and not on a code commit that changes no output |

`decision_target(results, result)` builds the reference. A changed id or version
requires review before carrying forward an earlier decision.

### `Failure`

| Field | Type | Stage | Derivation | Authority | Projects to |
| --- | --- | --- | --- | --- | --- |
| `failure_id` | id `fai_` | failing stage | Section 9 | auth | - |
| `reason_code` | registered code | failing stage | Below | auth | `reason_code`, `What happened`, `Explanation` |
| `stage` | stage name | failing stage | The failing stage | auth | - |
| `scope` | `candidate`, `chunk`, `document` | failing stage | Follows the code | auth | - |
| `occurrence` | integer | failing stage | Position among identical rows | auth | - |
| `source_ref` | string | failing stage | The source id. It identifies a failure that has no candidate, such as a failed ingest | auth | `source_id` |
| `firm` | string | failing stage | Firm of the source or row | display | `Firm` |
| `source_display` | string | failing stage | Source title or joined row source | display | `Source` |
| `sub_asset_class` | string | failing stage | The proposed leaf, or empty | display | `Sub-Asset Class`, `sub_asset_class` |
| `view` | view or null | failing stage | The proposed view | display | `View (proposed)`, `view` |
| `document_version_id` | id or null | failing stage | Null only for a failed ingest | auth | - |
| `chunk_id` | string | failing stage | The chunk, `ingest`, `checker` or empty | auth | `chunk_id` |
| `candidate_id` | id or null | failing stage | Candidate scope only | auth | - |
| `call_id` | id or null | failing stage | Set unless validation hard-failed | auth | - |
| `related_result_id` | id or null | failing stage | The result that kept its evidence or beat it | auth | - |
| `evidence_retained` | boolean | failing stage | True exactly when its call contributes to a result | auth | - |
| `decision_id` | id or null | failing stage | The decision behind it. Required for reconcile failures | auth | - |
| `message` | string | failing stage | Today's message | display | `message`, `Evidence / notes` |
| `checker_strength` | strength or null | failing stage | Today's cell: only some paths set it | display | `checker_strength` |

Failure reason codes equal `assemble.ALL_REASON_CODES`.

| Code | Scope | Stage | Validated call? | Evidence kept in a result? |
| --- | --- | --- | --- | --- |
| `ingest_error` | document | ingest | - | No |
| `engine_error` | chunk | extraction | - | No |
| `json_parse_error` | chunk | extraction | - | No |
| `checker_asset_mismatch` | candidate | validation | No | No |
| `checker_error` | document | validation | - | No |
| `checker_not_forward_looking` | candidate | validation | No | No |
| `checker_sign_mismatch` | candidate | validation | No | No |
| `delta_below_materiality` | candidate | validation | No | No |
| `evidence_check_failed` | candidate | validation | No | No |
| `quote_not_found` | candidate | validation | No | No |
| `quote_not_found_visual` | candidate | validation | No | No |
| `qualifier_quote_not_found` | chunk | validation | - | No |
| `taxonomy_no_match` | candidate | validation | No | No |
| `visual_locator_missing` | candidate | validation | No | No |
| `arbitrated_out` | candidate | assembly | Yes | No |
| `duplicate_cross_leaf` | candidate | assembly | Yes | No |
| `duplicate_same_view` | candidate | assembly | Yes | While its kept row survives |
| `implied_challenges_stated` | candidate | assembly | Yes | No |
| `source_metadata_missing` | candidate | assembly | Yes | No |
| `unresolved_conflict` | candidate | assembly | Yes | No |
| `qualifier_unattached` | chunk | assembly | - | No |
| `shared_evidence_weaker_fit` | candidate | shared_evidence | Yes | No |
| `merged_by_reconcile` | candidate | exact_scope | Yes | Yes |
| `superseded_by_reconcile` | candidate | exact_scope | Yes | No |
| `conflicting_views_consolidated` | candidate | exact_scope | Yes | Yes |
| `near_leaf_merged` | candidate | near_leaf | Yes | Yes |
| `near_leaf_superseded` | candidate | near_leaf | Yes | Yes |

### Experimental qualifier fields

Candidates can carry `scope`, `horizon` and `qualifiers`. Each qualifier
proposal contains `kind` and the verbatim `quote` proposed by the extractor.
The authoritative row carries its primary scope and horizon and the qualifier
records retained across contributing calls. Each qualifier has its own quote,
`document_version_id`, `chunk`, `evidence_origin`, proposed `sub_asset_class` and
`view`. Direct qualifier proposals name their `target_candidate_id`.
Qualifier-only proposals leave `target_candidate_id` unset.

`verification_status` records `text_verified`, `visual_verified`, `not_verified`
(the visual check did not confirm the wording), or `not_independently_checked`
(no usable visual judgment was available). Verified quotes have a
`physical_page` for PDF evidence or an exact `char_span` for Markdown. Unverified
PDF quotes retain their source chunk and may carry the direct candidate's
ordered in-chunk `candidate_cited_pages` as locator hints. `attachment_status`
records `not_independently_checked` when the attachment to the stance has no
independent judgment. Historical qualifiers omit these fields and retain their
verified locator.

The source and results files carry a `validated_qualifiers` ledger. A source row,
final row or failure records the relevant entries in `qualifiers`. Each entry
must appear on a final row or a failure. A rejected quote is
recorded as `rejected_qualifier` on a `qualifier_quote_not_found` chunk failure.
These fields are omitted when absent or empty.

## 8. Review reason registry

For new results, a review flag means the checker or a gate doubts the result.
Gates can require review for low confidence or a reconciliation judgment.
The `UNCERTAIN` view alone is informational. When the checker passes
`supports_view` and `asset_match` on an `UNCERTAIN` result, an unclear
`forward_looking` answer is expected and adds no review flag. An unclear
answer on either direction or scope raises a flag. For `O`, `N` and `U`,
any unclear checker answer still raises a flag.

The strongest severity among a result's reasons determines `review_status`. `info`
never raises it. A reason on a retained passage uses the same code at scope `passage`.
Page-check reasons stay information-only, as now. A confidence cap is not a review reason:
the band carries it.

Fact reasons state something about one call: `required_call_reasons` lists them. Each is present
exactly when the fact holds for a contributing call, whatever its severity, and never otherwise.
So a reason cannot contradict the facts, and dropping one cannot unflag a row. A decision in the
lineage must likewise leave its reason. `checker_strength_missing` has no stored fact, because the
effective strength is stored, so it is not bound this way.

Traced from every place that sets `review` or `strong_review` or appends a note:
`confidence.review_flag_for` and the checker rule in `score_candidate`;
`assemble._output_row` and `_retained_review_note`; `sharedevidence.apply_verdict`;
`reconcile._decide_key`, `_nearleaf_merge`, `apply_cluster` and `_keep_cluster`;
`pagecheck.segment_note`.

| Code | Severity | Stage | Trigger | Display text today | Decision |
| --- | --- | --- | --- | --- | --- |
| `low_confidence` | strong_review | validation | confidence below 50 | No note on a primary passage; retained: `Low confidence (<n>); review required.` | - |
| `within_source_conflict` | review | validation | the candidate's `conflict` is true | No note on a primary passage; retained: `Within-source conflict; review required.` | - |
| `uncertain_view` | info | validation | the view is UNCERTAIN | No note on a primary passage. Retained: `Uncertain view.` | - |
| `checker_unclear` | review | validation | direction or asset scope is unclear on UNCERTAIN. Any unclear answer flags other views. | `Checker: unconfirmed (<note>).`. Retained evidence also names the unclear fields. | - |
| `checker_missing` | review | validation | checker enabled but no verdict for this candidate, including a failed checker call | `Checker: not run.` | - |
| `checker_thin` | info | validation | all checker answers pass, evidence strength thin | `Checker: checker evidence_strength is thin; confidence capped below High.` and `Checker: evidence_strength thin - ...` | - |
| `checker_strength_missing` | info | validation | all checker answers pass, no evidence strength returned | `Checker: checker verdict missing evidence_strength; legacy all-pass treated as decisive.` | - |
| `basis_inferred` | info | validation | basis is inferred; score capped at 74 | `Basis: inferred - single-step analyst inference ...` | - |
| `basis_forecast_delta` | info | validation | basis is forecast_delta; score capped at 74 | `Basis: forecast_delta - a house forecast endpoint ...` | - |
| `evidence_degraded` | info | validation | the evidence check relaxed its verbatim guarantee (scrambled or OCR page, subsequence or visual tier) | `Evidence check: <message>.` | - |
| `visual_unverified_by_text` | info | validation | table or visual tokens absent from the snapshot on an eligible page | `Evidence check: snapshot text did not contain the table/visual tokens; checker verified the cited page image instead.` | - |
| `call_language_downgraded` | info | validation | explicit_dial on prose evidence scored as explicit_stance | `Call language: explicit_dial is accepted only for table/visual evidence; ...` | - |
| `arbiter_resolved` | review | assembly | the arbiter named a winner among conflicting views | `Arbiter: <reasoning>` | `assembly_arbiter` |
| `implied_challenge` | review | assembly | an inferred call disagrees with the kept stated call | `Implied-call challenge (recommendation only; stated call kept): ... Review recommended.` | `assembly_stated_over_implied` |
| `sibling_opposite_views` | review | assembly | same source, page and evidence gave O and U on leaves of one asset class | `Sibling consistency: same source/page/evidence produced opposite O/U views ...; review required.` | `assembly_sibling_tripwire` |
| `qualifier_attachment_ambiguous` | review | assembly | a qualifier-only proposal matched more than one stance in its source | `Qualifier attachment: more than one stance matches this qualifier; review required.` | - |
| `shared_evidence_unranked` | review | shared_evidence | the shared-evidence verdict failed or was invalid, so every call was kept | `Shared evidence: this passage also supports ...; the calls could not be ranked (...); all kept for review.` | `assembly_shared_evidence_failed` |
| `shared_evidence_kept_separate` | info | shared_evidence | a valid verdict kept this call and another on one passage | `Shared evidence: this passage equally supports ... (kept as separate calls).` | `assembly_shared_evidence` |
| `shared_evidence_most_compelling` | info | shared_evidence | a valid verdict kept this call and dropped another on the same passage | `Shared evidence: the same passage was also read as ...; this call was judged the most compelling fit (...).` | `assembly_shared_evidence` |
| `scope_needs_human` | review | exact_scope | the scope gate failed or returned no verdict, so every row was kept | `Also held by this firm: ... on the same asset; could not be reconciled automatically; a human should decide.` | `reconcile_exact_unresolved` |
| `conflict_unresolved` | review | exact_scope | same claim, conflicting views, and the precedence ladder found no unique winner | `Also held by this firm: ... on the same asset; could not be reconciled automatically; a human should decide.` | `reconcile_exact_unresolved` |
| `distinct_unresolved` | review | exact_scope | distinct claims, conflicting views, and the precedence ladder found no unique winner | `Also held by this firm: ... on the same asset; read as distinct claims (...) and no rule picks one; a human should decide.` | `reconcile_exact_unresolved` |
| `precedence_resolved` | review | exact_scope | conflicting views resolved by recency, basis or confidence | `Also held by this firm: ... on the same asset...; this row kept by <rule> (<detail>), the other view is listed in the failures file.` | `reconcile_exact_precedence` |
| `distinct_same_view_merged` | info | exact_scope | distinct claims with one view, merged to keep one row per firm and asset | `Also held by this firm: the same view in ... (read as distinct claims: ...); merged to keep one row per asset.` | `reconcile_exact_merge` |
| `conflict_rule_resolved` | review | exact_scope | conflicting views settled by the newest document or the most common view | `Conflicting views (<counts>). Kept the most common view, <view>, with every row's evidence. Review recommended.`; after recency the note first names the newest document and the older rows | `reconcile_exact_rule_resolved` |
| `conflict_rule_uncertain` | review | exact_scope | two conflicting rows, or a tie for the most common view, gave UNCERTAIN | `Two rows hold conflicting views (<counts>). Marked UNCERTAIN with both rows' evidence. Review required.` or `Conflicting views tie for most common (<counts>). Marked UNCERTAIN ...` | `reconcile_exact_rule_uncertain` |
| `text_conflict_resolved` | review | exact_scope | verbatim evidence settled the conflicting views on one leaf | Historical. `Conflicting views resolved to <view> using the verbatim evidence. Review recommended.` | `reconcile_exact_text_resolved` |
| `text_conflict_unresolved` | review | exact_scope | the text judgment did not establish one definite view | Historical. `The verbatim evidence did not settle the conflicting views. Review required.` | `reconcile_exact_text_unresolved` |
| `near_leaf_merged` | review | near_leaf | same-view rows on related leaves read as one call | `Merged from related assets: ... (read as one call on '<leaf>'; review recommended).` | `reconcile_near_leaf_merge` |
| `near_leaf_superseded` | review | near_leaf | conflicting-view rows on related leaves read as one call | `Merged from related assets: ... (read as one call on '<leaf>'; review recommended).` | `reconcile_near_leaf_supersede` |
| `near_leaf_needs_human` | review | near_leaf | the near-leaf judge failed or its verdict was invalid, so every row was kept | No note: only the review flag is set. | `reconcile_near_leaf_needs_human` |
| `page_corrected` | info | page_check | the quote is on one PDF page other than the cited one | `Page check: p.<cited> corrected to p.<found> (quote found on that page of the PDF...).` | - |
| `page_added` | info | page_check | the quote is on one PDF page and none was cited | `Page check: p.<found> added (quote found on that page of the PDF...).` | - |
| `page_removed_ambiguous` | info | page_check | a cited quote is on several PDF pages | `Page check: page removed: the quote appears on <pages> of the PDF.` | - |
| `page_not_verified` | info | page_check | a cited quote did not match the PDF text and its page was kept | `Page check: p.<cited> not text-verified (quote not found word for word in the PDF text).` | - |
| `page_removed_not_found` | info | page_check | a cited quote was on no PDF page and its page was removed (legacy) | `Page check: page removed: the quote was not found word for word in the PDF text ...` | - |

Interpretation of review reasons

- `near_leaf_needs_human` flags a row with no note. The exported review flag
  comes directly from the stored status.
- `within_source_conflict`, `low_confidence` and `uncertain_view` write no note on a primary
  passage.
- `visual_unverified_by_text` says the checker verified the page even when the checker was
  unclear or missing. It stays as wording; `checker.status` holds the fact.
- A retained passage's caps and degraded match write no note today. The contract still carries
  them at scope `passage`, with empty `display_text`.
- Comments in `confidence.py` and `assemble.py` that say a cap forces review are stale, as is
  the one saying several calls kept on a passage is a review item. The code does not flag
  those, and the registry follows the code.
- One notes cell can hold several reasons. `display_text` may therefore be empty on a reason
  whose words sit in another's text.

## 9. Identifiers

Published identifiers are strings in a fixed format. Process-local identifiers
used by model requests are resolved to stable records before publication.

### Stored ids and display labels

Records and references store the whole identifier: its prefix and all 32 hex characters. It is
never shortened for storage or used in shortened form as a key.

People see labels instead. A label is built when it is shown, is not stored in the file, and is
never compared or used as a key, because it can change between runs:

- A result reads `Firm / Leaf / View`, with the view as a word, from `result_labels`. Rows that
  would read alike, such as open rows sharing one view, are numbered in row order: `(1 of 2)`.
- A document reads `Firm / Title`, from `document_label`.
- A batch reads its `label`.

Other records are shown through their result or document.

### Content-derived hashes

Each identifier is a prefix plus the first 32 hex characters of a SHA-256 over canonical JSON.

| Identifier | Hash input | Left out on purpose |
| --- | --- | --- |
| `document_version_id` | `source_id`, source hash, PDF hash | Title wording beyond the source id |
| `candidate_id` | Document, chunk, leaf, view, normalized spans, occurrence | Reasoning, locator wording, basis |
| `call_id`, `passage_id` | Candidate id | Checker answers, score, pages |
| `evidence_key` | Source hash, PDF hash, normalized spans | Which call cites it; the document id |
| `decision_id` | Stage, kind, members and roles, verdict, rule, canonical leaf | The model's reason, member order |
| `result_id` | Firm key, leaf, view, contributing calls | Score, pages, checker answers, display |
| `result_version` | All authoritative fields of the result, its passages and its contributing calls | Display strings, model wording, ordinal, `decision_ref`, processing references |
| `failure_id` | Code, stage, source, chunk, candidate, decision, occurrence | Message |
| `batch_id` | Run label, document versions | Time |

`result_id` changes when the view, leaf or contributing calls change.
`result_version` also changes when the raw passage text, page, score or
checker answer changes.

Identity normalization folds spacing and typography and keeps every word and number. It is
deliberately not the quote matcher's normalization, which drops hyphens inside words and would
make `3-5%` and `35%` one identity.

## 10. Results file name and location

Reconciliation writes one `<batch>/reconciled/results.json` per batch, beside
the final `output.csv` and audit projections. The version lives in
`schema_version`. The writer validates the file and publishes it atomically
before writing the projections. Readers apply the same validation.

The source stage writes `source_records.json` beside each source-stage
`output.csv`. These records preserve candidates, calls and passages for
reconciliation. The reconciled file owns the final result.

## 11. Validation

`parse_results` decodes with no coercion and rejects unknown or missing fields, wrong types,
values outside an enumeration, malformed identifiers, duplicate JSON keys and non-finite numbers.

`validate_results` then reports every broken rule across records:

- **Identity:** each id matches its content; ids are unique; references resolve; `content_sha256` and
  `result_version` match.
- **Taxonomy:** result, canonical and validated-call labels are exact locked leaves, checked against
  the locked taxonomy by default; a result carries its leaf's locked fields; a validated call has a
  taxonomy match.
- **Scores:** band follows confidence; a capped score stays below High; `score_caps` equal the causes
  (`derive_score_caps`); a relaxed quote tier is marked degraded; the effective call language follows
  the candidate; table and visual evidence has `region_specific`.
- **Review:** status follows reasons; reasons match the registry; judgment reasons name their decision;
  each contributing call's facts leave their reasons and no others; each lineage decision leaves its
  reason.
- **Passages:** pages, match basis and outcome agree; PDF-read pages are inside the chunk and the
  flagged pages; origin matches the chunk; spans, kind and cited pages match the candidate.
- **Decisions:** roles, rule and verdict fit the kind; a merge has a winner and another member; a
  member's leaf, view, basis and score are its primary call's; a member that lost contributes to no
  result; canonical leaves are locked; a same-view winner has the highest score; a supersede has
  conflicting views; stated-over-implied has a stated winner and an inferred challenge.
- **Results:** the first passage is the primary's; view, confidence, basis and language come from the
  primary; the primary is the final merge's winner; row origin follows the passages; a passage comes
  from the same firm's document, or from an analyst group holding that firm; `decision_ref` is null.
- **Lineage:** contributing calls are exactly the passages' calls; merges have a decision; a relabelled
  leaf is the canonical leaf; another view needs a near-leaf supersede; a call contributes to one result.
- **Resolution:** unresolved status, its decisions and its reason agree; an open call keeps a result
  open; every open view stays represented, and only a shared-evidence row can be displaced afterwards.
- **Failures:** scope and stage fit the code; a hard failure has no call and its candidate has none;
  `evidence_retained` is true exactly when the call contributes; reconcile failures name their decision
  and result.
- **Accounting:** every candidate is in a result or a failure row; a candidate without a validated call
  has a hard failure; a candidate has at most one source-stage failure.

`region_specific`, the review rules and `score_caps` read stored facts. None reads wording.

`results_by_firm`, `results_by_document` and `results_by_call` group and order the same records.
Review by firm is provisional until the client confirms it; the contract does not depend on the
answer.

## 12. Projection of current columns

The engine builds these files from the stored fields. The field tables above
also identify their projected columns.

### `output.csv` and `output-client.csv`

`output-client.csv` is the same record with the structured columns and no internal diagnostics.

| Column | Contract field | Client file |
| --- | --- | --- |
| `Firm` | `AuthoritativeResult.firm` | Yes |
| `Date` | `display.date`, from `date_text` joined across members | Yes |
| `Source` | `display.source`, from `title` joined across members | Yes |
| `URL` | `display.url`, from `url` joined across members | Yes |
| `Sub-Asset Class` | `sub_asset_class` | Yes |
| `Asset Class Category` | `asset_class_category` | Yes |
| `Canva Groupings` | `canva_groupings` | Yes |
| `Asset Class` | `asset_class` | Yes |
| `View` | `view` | Yes |
| `Full Commentary` | Rendered from passages and `display.reviewer_notes`, by `commentary.row_columns` | No |
| `Reasoning` | Rendered from `Passage.reasoning` | Yes |
| `Verbatim Evidence` | Rendered from `Passage.spans` | Yes |
| `Locator` | Rendered from `Locator.display`; a passage with no locator contributes nothing | Yes |
| `Reviewer Notes` | `display.reviewer_notes` | Yes |
| `confidence` | `confidence` | Yes |
| `band` | `band` | Yes |
| `review_flag` | `review_status` | Yes |
| `Basis` | `basis`, displayed as Stated, Inferred or Forecast | Yes, authoritative export |
| `Checker doubt` | Unclear answers from `Passage.checker` across supporting passages, shown once each in the order Direction, Stance and Asset scope. Omit Stance when the result view is `UNCERTAIN`. Otherwise Not checked if any checker status is `missing`, or blank | Yes, authoritative export |
| `basis` | `basis` | No |
| `checker_strength` | `checker_strength`; null is empty | No |
| `call_language` | `call_language` | No |
| `quote_match` | `quote_match`; `none` is empty | No |
| `evidence_origin` | `evidence_origin` | No |

### `failures.csv`

One row per source-stage failure. Reconcile failures are not in this file today.

| Column | Contract field |
| --- | --- |
| `reason_code` | `Failure.reason_code` |
| `message` | `Failure.message` |
| `source_id` | `Failure.source_ref` |
| `chunk_id` | `Failure.chunk_id` |
| `sub_asset_raw` | `Candidate.sub_asset_raw` |
| `sub_asset_class` | `Candidate.sub_asset_class` |
| `view` | `Candidate.view` |
| `taxonomy_match` | `Candidate.taxonomy_match` |
| `evidence_kind` | `Candidate.evidence_kind` |
| `evidence_quote` | `Candidate.evidence_spans`, joined with ` ... ` |
| `locator` | `Candidate.locator_text` |
| `reasoning` | `Candidate.reasoning` |
| `basis` | `Candidate.basis` |
| `checker_strength` | `Failure.checker_strength` |
| `call_language` | `ValidatedCall.effective_call_language`, or the same rule over the candidate on a hard failure |

### `failures-client.csv`

Source and reconcile failures together, sorted by importance. `duplicate_same_view` is left out,
and exact repeats are listed once, so several failure records can make one client row. That
direction is many to one: a client row does not identify a single record.

| Column | Contract field |
| --- | --- |
| `Firm` | `Failure.firm` |
| `Source` | `Failure.source_display` |
| `Sub-Asset Class` | `Failure.sub_asset_class` |
| `View (proposed)` | `Failure.view` |
| `What happened` | `CLIENT_FAILURE_LABELS` for `reason_code` |
| `Explanation` | `CLIENT_FAILURE_LABELS` for `reason_code` |
| `Evidence / notes` | `message`, or else the candidate's reasoning, or else its quote |

`reconcile-failures-client.csv` holds the same columns for the reconcile failures alone, in list
order. `all-failures.csv` is the same rows as `failures-client.csv`.

### `pagecheck-audit.csv`

One row per page-checked passage, in list order. `not_checked` passages have none.

| Column | Contract field |
| --- | --- |
| `Firm` | `DocumentVersion.firm` |
| `Source` | `Passage.source_title` |
| `Sub-Asset Class` | `Candidate.sub_asset_class` |
| `View` | `Candidate.view` |
| `outcome` | `Passage.page_outcome` |
| `cited_pages` | `Locator.cited_pages`, written `p.3, p.4` |
| `found_pages` | `Locator.found_pages`, written `p.3, p.4` |
| `locator_before` | `Locator.display_before_check` |
| `locator_after` | `Locator.display` |
| `evidence` | `Passage.spans`, joined |

### `reconcile-audit.csv`

One row per member of a `reconcile_exact_*` decision, in firm key then leaf order.

| Column | Contract field |
| --- | --- |
| `Firm` | `DecisionMember.firm_display` |
| `Sub-Asset Class` | `DecisionMember.sub_asset_class` |
| `action` | `DecisionMember.role`: `kept_unresolved` is `kept_distinct` when the verdict is `distinct_claims`, otherwise `needs_human` |
| `scope_verdict` | `Decision.verdict` |
| `scope_reason` | `Decision.reason` |
| `precedence_rule` | `Decision.rule` |
| `row_view` | `DecisionMember.view` |
| `row_source` | `DecisionMember.source_display` |
| `row_date` | `DecisionMember.date_display` |
| `row_confidence` | `DecisionMember.confidence` |
| `row_band` | `DecisionMember.band` |
| `row_basis` | `DecisionMember.basis` |
| `surviving_row` | Joined sources of the retained members for a merge, conflict-rule or historical text decision, the winner's source for historical precedence, or `(all rows kept)` for a historical open decision |

### `reconcile-nearleaf-audit.csv`

One row per member of a `reconcile_near_leaf_*` decision.

| Column | Contract field |
| --- | --- |
| `Firm` | `DecisionMember.firm_display`, the cluster's first spelling |
| `original_leaf` | `DecisionMember.sub_asset_class` |
| `canonical_leaf` | `Decision.canonical_leaf` |
| `row_view` | `DecisionMember.view` |
| `row_source` | `DecisionMember.source_display` |
| `row_date` | `DecisionMember.date_display` |
| `join_type` | The constant `near_leaf` |
| `candidate_generation_rule` | `Decision.lanes`, joined with ` + ` |
| `token_overlap` | `Decision.token_overlap` |
| `relationship_verdict` | `Decision.verdict` |
| `mapping_action` | `DecisionMember.role`; `kept_unresolved` is `needs_human` |
| `review_required` | `true` for every role except `kept` |
| `mapping_reason` | `Decision.reason` |

### `taxonomy-coverage-review.csv`

An advisory, not a decision. `reconcile.coverage_advisory` recomputes it from the rows before the
near-leaf pass, which results and near-leaf decisions rebuild. Volume never decides a mapping.

| Column | Source |
| --- | --- |
| `broad_leaf` | Leaf pairs in the locked taxonomy, among those rows |
| `specific_leaf` | Leaf pairs in the locked taxonomy, among those rows |
| `asset_class` | Locked taxonomy |
| `broad_firm_count` | Count over those rows |
| `specific_firm_count` | Count over those rows |
| `broad_row_count` | Count over those rows |
| `specific_row_count` | Count over those rows |
| `firms_with_both` | Count over those rows |
| `near_leaf_action` | Whether a near-leaf merge decision holds both leaves |
| `human_review_advisory` | Fixed text from `firms_with_both` |

### `shared-evidence-audit.csv`

Written only by the standalone gate over an existing `output.csv`. The in-run gate writes no audit
today; `assembly_shared_evidence` decisions now hold that record.

| Column | Contract field |
| --- | --- |
| `group_id` | `Decision.decision_id` |
| `Firm` | `DecisionMember.firm_display` |
| `Source` | `DecisionMember.source_display` |
| `Sub-Asset Class` | `DecisionMember.sub_asset_class` |
| `View` | `DecisionMember.view` |
| `action` | `DecisionMember.role`; `kept_unresolved` is `kept_needs_human` |
| `reason` | `Decision.reason` |
| `evidence` | The passage text, from `Passage.spans` |

## 13. Known limits

- `evidence_origin` is `pdf` for paired-PDF passages. For PDF-only and HTML
  inputs, `source_type` supplies the true format.
- `cited_pages` records the model's claim. A verified physical page must be
  within the PDF. Page ranges and separate citations such as `p.4; p.7` are
  supported. A citation like `pp. 3, 4` only captures page 3.
- Cross-leaf deduplication and the shared-evidence gate can drop a result
  after an earlier merge. `evidence_retained` records whether its passage
  survives into the final result.
- An assembly-level unresolved conflict can become failure rows without a
  final result. An unresolved exact-leaf conflict after reconciliation is a
  flagged result.
