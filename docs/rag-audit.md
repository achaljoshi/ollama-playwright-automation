# Knowledge-base retrieval (RAG) audit — Phase 1

Scope: the knowledge base the QA Agent Team reads from, used by the Test designer (design sources and,
with a cloud model, its own `kb_search` / `kb_fetch` tools), Ask the KB, the Story reviewer and the other
agents' `kb_snippets`. Nothing was changed for this audit.

## 1. Pipeline, end to end

| Stage | What happens | Where |
|---|---|---|
| Ingestion: Jira | One entry per ticket: key, summary, type, status, priority, components, labels, description **cut at 2,000 characters**, acceptance criteria. Comments are not read. Description is Atlassian Document Format flattened to plain text (tables and lists lose their structure). | `enterprise/jira_ingest.py`, `enterprise/atlassian_client.py` |
| Ingestion: Confluence | One entry per page: `# title` + body **cut at 4,000 characters**. Storage HTML is reduced to plain text with all whitespace collapsed (headings, tables, lists lost). | `enterprise/confluence_ingest.py`, `_html_to_text` |
| Ingestion: documents, SharePoint, web pages | Docling (PDF, Word, PowerPoint, HTML) to Markdown, then chunked by heading; pypdf/plain text otherwise. | `knowledge/documents.py` |
| Ingestion: code | tree-sitter parse per file: file summary, one chunk per class / function / component (qualified IDs), a "rules" chunk listing validation, errors and permission checks with line numbers; regex parser for other languages. | `enterprise/syntax.py`, `enterprise/code_parser.py`, `enterprise/code_ingest.py` |
| Chunking | Documents: 1,500 characters, 200 overlap (~13%), Markdown by heading with a `Section: A > B` prefix. Code: by symbol, no overlap, at most 40 parts a file, files over 300 KB / 3,000 lines skipped. Jira and Confluence: **not chunked** (whole entry, truncated). | as above |
| Contextual headers | Code: `# repo/path lines a–b`, language, container. Documents: section path. Jira: key, summary, type, status. Confluence: title only. | as above |
| Embedding | Voyage AI: `voyage-code-4` for code, `voyage-4-large` for everything else, 1,024 dimensions, `input_type` document / query, truncation on. | `knowledge/embeddings.py` |
| Storage | ChromaDB on this machine, two collections (`kb_code_voyage`, `kb_text_voyage`), cosine HNSW with Chroma's default index settings. Stored text capped at 8,000 characters. | `knowledge/vector_store.py` |
| Retrieval | Dense only. A source filter picks one collection; an open search queries both and merges by reciprocal-rank fusion (k = 60). Candidates = top-k × 3, then: drop score < min_score, drop retired / superseded entries, multiply by trust weight and staleness, sort, keep top-k. Exact lookups (no search) for ticket keys and file paths named in the story. | `knowledge/rag.py`, `team/design_sources.py` |
| Reranking | None. | — |
| Prompt assembly | Test designer: fixed set of targeted searches, caps per kind, character budget, weakest dropped first, each piece tagged (`JIRA-n`, `CODE-n` …). Other agents: `format_context`, 2,500 characters, trust-order note. Ask the KB: 6 snippets × 1,200 characters, numbered. All wrapped in `<data>` with an instruction not to follow text inside it. | `design_sources.py`, `rag.py`, `team/ask.py`, `team/llm.py` |
| Generation | Ollama today (Claude when a key is available). Structured output temperature 0.0, text 0.1. Ask the KB prompt: answer only from the numbered sources, cite `[n]`, say so when the sources do not answer. Designer: citations limited to the tags given; invented tags are removed. | `team/llm.py`, `team/ask.py`, `team/agents/test_designer.py` |
| Evaluation | **None for retrieval or answers.** (`tests/eval` covers the browser locator resolver only.) | — |
| Logging | Designer: sources and searches recorded in the run's evidence and report. Ask the KB: sources and scores returned to the page, not stored. | `team/report.py` |

## 2. Parameters, current values

| Parameter | Value |
|---|---|
| Chunk size / overlap | Documents 1,500 / 200 characters; code by symbol; Jira, Confluence whole entry |
| Truncation | Jira description 2,000; Confluence body 4,000; stored text 8,000 |
| Embedding models | `voyage-code-4` (code), `voyage-4-large` (text); 1,024 dimensions |
| Similarity metric | cosine; score = 1 − distance |
| Code score scale | × 2.0 (added after this audit's measurements; not live until the app restarts) |
| Top-k | Agents 4 (Test designer 6); designer searches 2–4 each, × 3 with a cloud model; Ask the KB 6; candidates × 3 |
| Similarity threshold | 0.3 (agents and designer), 0.2 (Ask the KB), 0.0 (Knowledge page search) |
| Trust weights | Jira 1.0, code 1.0, document 0.9, Confluence / SharePoint / web page 0.85, learned 1.1; staleness 0.9 after a year, 0.8 after two |
| MMR / diversity | none (only exact-duplicate IDs removed) |
| Hybrid / BM25 | none |
| Reranker / top-n | none |
| Fusion | reciprocal rank, k = 60 (open searches only) |
| Designer caps (local / cloud) | Jira 5 / 15, code 8 / 30, Confluence 3 / 8, learned 2 / 5, documents 2 / 6 |
| Context budget (local / cloud) | 10,000 / ~150,000 characters; per source 1,100 / 3,000 |
| Ollama context window | 8,192 tokens (design, review, answer), 6,144 (evaluate), 4,096 (act, draft) |
| Temperature | 0.0 structured, 0.1 text |
| Max tokens (cloud) | design 64,000; review 32,000; act and draft 8,000 |

## 3. Measured on the current knowledge base

* Confluence: **~24% of pages (about 490 of 2,090) are cut at 4,000 characters**; everything after the cut is
  not searchable and never reaches a model.
* Jira: **~16% of tickets (about 1,940 of 11,800) have the description cut at 2,000 characters.**
* Similarity ranges (10 test questions): code 0.15–0.33 for relevant questions, ~0.01 for unrelated ones;
  Jira and Confluence 0.37–0.66 relevant, 0.14–0.26 unrelated. With the 0.3 threshold, code search returned
  almost nothing until the × 2.0 scale was added.

## 4. Gaps, ranked by expected accuracy impact and effort

| # | Gap | Impact | Effort | Notes |
|---|---|---|---|---|
| 1 | No evaluation set or metrics: no change can be measured | High | Medium | Phase 2. Needs owner review of the questions. |
| 2 | Long Confluence pages and Jira descriptions truncated; neither is chunked | High | Low–medium | Chunk by section with a title / section header. Needs a re-fetch from Jira and Confluence (the cut text was never stored) and re-embedding (~4M tokens, minutes, within Voyage's free tokens). |
| 3 | Confluence and Jira structure flattened (headings, tables, lists) | Medium–high | Low | Convert storage HTML / ADF to Markdown, then reuse `chunk_markdown`. Same re-fetch as #2. |
| 4 | No reranking: candidates ranked by one vector distance | High | Low–medium | Retrieve 20–30, rerank to 5–8. Voyage rerankers (cloud, needs approval) or a local cross-encoder (download, slow on 8 GB). Also replaces the hand-set code score scale. |
| 5 | Dense only: exact terms (ticket keys inside text, error codes, field and enum names) can be missed | Medium–high | Medium | Add keyword search (SQLite FTS5, built into Python, local) and fuse with RRF. |
| 6 | Thresholds set by hand per model | Medium | Low | Calibrate from the evaluation set once #1 exists. |
| 7 | Open searches (Ask the KB, "all sources") rank all text above code | Medium | Low | Rank the merged list by fusion score, not raw score. |
| 8 | No diversity: clones, sub-tasks and near-duplicate pages can fill a kind's cap | Medium | Low | MMR or near-duplicate removal before the caps. |
| 9 | Jira comments not ingested (clarifications and decisions often live there) | Medium | Medium | More API calls per sync; a config flag. |
| 10 | No query transformation: designer uses fixed templates, Ask the KB the raw question | Low–medium | Low | Multi-query behind a flag; costs extra model calls. |
| 11 | Answers not checked against sources (Ask the KB citations; designer claims) | Medium | Medium | Optional verification pass, cloud model recommended. |
| 12 | No persistent retrieval log for Ask the KB | Low (debugging) | Low | Log query, IDs, scores, answer. |
| 13 | RAG parameters spread over several modules | Low (maintenance) | Low | One config section with documented defaults (Phase 4). |

Already in place (keep): code chunking by syntax tree with rules chunks; Markdown chunking with section
headers for documents; separate code and text models; exact lookup of what a story names; trust weights
and staleness; retired / superseded filtering; tagged citations with invented tags removed; `<data>`
wrapping against prompt injection; low temperature.

---

# Phases 2–4: evaluation, improvements, hardening

## Evaluation harness (Phase 2)

* Question file: one JSON object a line in the project folder, outside the repository
  (`~/.oapw/projects/<slug>/eval/questions.jsonl`): `id`, `question`, `category` (factual, multi-hop,
  exact-term, out-of-scope), `expected_answer`, `expected_sources`, optional `source`, `notes`. An expected
  source matches an entry when the entry's ID equals it or continues it after `#`, `:` or `/` (a ticket
  and its chunks, a file and its symbols, a folder and its files).
* `qa-team kb eval [--label L] [--k 5] [--mode agents|ask] [--set name=value …] [--min metric=value …]`
  measures hit rate, precision@k, recall@k, MRR, nDCG@k and, for out-of-scope questions, the refusal rate
  (nothing above the threshold). `--mode ask` uses Ask the KB's threshold. Results are saved under
  `eval/results/`; `qa-team kb eval-compare A.json B.json` prints the change per metric. `--min` exits
  with code 2 when a metric is below its minimum.
* Answer metrics (faithfulness, correctness, refusals in the answer text) need a capable judge model and
  are not measured yet.

## Results (k = 5; main set 24 answerable + 6 out-of-scope; supplementary set 8 answerable)

The supplementary set was added after the first chunking results, to cover a blind spot of the main set:
every answer in it sits past the old cut-off (2,000 characters of a ticket description, 4,000 of a page).
It is reported separately and was not used to choose any threshold.

| Configuration | Recall | MRR | nDCG | Exact-term recall | Past cut-off recall | Ask refusal | Decision |
|---|---|---|---|---|---|---|---|
| Baseline (whole entries, dense only, code scale 2.0) | 0.79 | 0.70 | 0.69 | 0.75 | 0.50 | 0.00 | — |
| Code scale 1.0 (before the fix) | 0.77 | 0.67 | 0.65 | 0.62 | — | — | Keep 2.0 |
| + keyword search (hybrid) | 0.88 | 0.75 | 0.75 | 1.00 | — | — | Keep |
| + Voyage rerank (`rerank-2.5`) | 0.96 | 0.94 | 0.92 | 1.00 | 0.50 | 0.83 | Keep |
| + multi-query (3 rewrites, local fast model) | 0.96 | 0.93 | 0.91 | 1.00 | — | — | Revert (no gain, 6× slower) |
| Chunks 500 tokens (+ hybrid, rerank) | 0.85 | 0.85 | 0.82 | 0.88 | 1.00 | 0.83 | — |
| Chunks 800 tokens | 0.90 | 0.90 | 0.87 | 0.88 | 0.88 | 0.83 | — |
| **Chunks 300 tokens + one per parent (final)** | **0.90** | **0.90** | **0.87** | **0.88** | **1.00** | **1.00** | **Keep** |

Across all 32 answerable questions: baseline recall 0.72 / MRR 0.61; final recall 0.93 / MRR 0.86.

Chunking costs the main set 0.06 recall against whole entries with reranking. The losses are mostly
answers the main set does not list (chunking surfaces full wiki pages and the code behind a ticket that
were cut off before); the supplementary set shows what whole, truncated entries cannot find at all.

Not measurable without answer metrics, switched on as low-risk: neighbouring chunks in the context
(`expand_parent`), strongest sources first and last (`edge_order`). Switched on by the owner's choice:
`strict_grounding` (Ask the KB cites a source after every sentence and answers "I don't know based on the
available documents." when nothing supports an answer).

## Fixes found while measuring

* Code similarity runs lower with `voyage-code-4`; without the code scale, the 0.3 threshold dropped
  almost all code.
* Chroma's default search breadth (`search_ef` 10) missed a quarter of the true top 30 on 36,000 entries,
  including the true first result. Collections now use `construction_ef` and `search_ef` 200
  (`qa-team kb refresh-index` rebuilds an index from the stored vectors, no tokens).
* Deleting many entries and adding the same IDs back left an index unable to return some entries; a
  fresh collection fixed it. `refresh-index` is the remedy if it happens again.
* 16% of wiki pages were empty folder pages, indexed as a bare title; unrelated questions matched them.
  Empty pages are no longer indexed.
* Secrets (test-account passwords, tokens) were in about 4% of tickets and pages; they are now removed
  before anything is stored or sent to a model.
* HTML entities were left in wiki text and titles; pages are converted to Markdown with entities decoded.
* Markdown chunking nested sibling headings (`## A` then `## B` became `A > B`); fixed.

## Configuration (Phase 4)

All settings are in `src/oapw/knowledge/rag_config.py` with their defaults and meaning; the `"rag"` section
of `~/.oapw/settings.json` and `OAPW_RAG_<NAME>` environment variables override them. Every improvement can
be switched off on its own.

CI runs `tests/unit/test_rag_quality_gate.py`: retrieval on a fixed made-up corpus with a deterministic
local embedder must reach recall 0.8, MRR 0.7, hit rate 0.9 and refusal 0.8. It guards the retrieval
logic; the real-data gate runs on the owner's machine:
`qa-team kb eval --mode ask --min recall=0.8 --min refusal=0.8`.

Ask the KB logs each question, the retrieved IDs and scores, and the answer to
`<data folder>/logs/ask_kb.jsonl` (`log_queries`).

## Remaining risks

* 30 + 8 questions, drafted by the engineer, not yet reviewed by the owner. Thresholds chosen on them
  (Ask the KB 0.5) may not hold for other questions.
* Multi-hop recall is 0.70: one of two sources is often missing in the top 5 (usually the code half).
* Rerank adds a Voyage call per search (about 30 candidates); it falls back to search order if Voyage
  cannot be reached.
