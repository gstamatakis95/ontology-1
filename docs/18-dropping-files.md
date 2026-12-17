# Dropping files on the workbench

Built on 17 December 2026. A person drags files onto the workbench window and they become sources: read, stored, and extracted by both agents without anyone starting a run. PDF, Word, PowerPoint, Markdown, plain text, HTML, subtitle files and the JSON exports are read. The result is live as soon as it exists and carries the UNREVIEWED tag, so people correct it afterwards like everything else the agents write.

No model was called for this work. Everything below was run with the offline `heuristic` backend.

## Result

| Question | Answer | How it was checked |
| --- | --- | --- |
| Can files be dropped anywhere on the window? | Yes. The whole window is the target, on every screen. A button on the Sources page opens the file chooser for people who do not drag. Folders are walked to their files | `tests/ui/uploads.js` (31 checks, real Chromium) |
| Is progress shown? | Yes. A tray shows each file with the stage it is at: sending (with percent), reading, ontology, facts, and then what was found. It survives a page reload | same |
| Does a PDF keep its structure? | Headings (from type size), paragraphs (from the gaps between lines) and tables (from column positions) are rebuilt. Running heads and page numbers are dropped | `test_pdf_keeps_headings_paragraphs_and_tables`, `test_pdf_without_headings_is_cut_by_page_and_loses_running_heads` |
| Does it follow the rules of the store? | Yes. Every write goes through `Store.insert/update`, so the upload, the source and the facts are on both time axes under the name of the person who dropped the file. Removing the source cascades | `test_a_dropped_pdf_becomes_a_source_with_facts`, `test_removing_an_uploaded_source_takes_its_facts_with_it` |
| Does it reach Elasticsearch? | Yes, on Postgres 16, Debezium 3.7.1, Kafka 4.3.2 and Elasticsearch 9.5.8: the dropped PDF, its facts and the upload's own history arrive through the change stream, and the lists answer the same from both sides | `tests/test_cdc_e2e.py`, step 4e |
| How long does it take? | With the offline backend, three sample files (a PDF, a Word file and a call) are sources with 32 facts in about a second. With the Claude backend it takes as long as extraction takes, and costs what extraction costs | measured on the demo database |
| Did anything regress? | No. The full Python suite passes, and the existing workbench browser test passes | `pytest`, `node tests/ui/smoke.js` |

![Dragging files over the window](img/drop/01-drag-over.png)

Files dragged over any screen. The layer says what is read and how large a file may be.

![The tray while three files are being read](img/drop/02-progress.png)

Three files on their way. The tray (bottom right) follows this browser tab; the panel "Added by hand lately" shows what the whole team added.

![After the batch](img/drop/03-added.png)

Done. Each file links to its source, the Sources list has reloaded by itself, and the new facts are in every other screen.

## What happens to a file

```mermaid
sequenceDiagram
  actor P as Person
  participant UI as Workbench
  participant API as POST /ui/uploads
  participant W as Upload worker
  participant PG as Postgres
  participant ES as Elasticsearch
  P->>UI: drops files
  UI->>API: one request per file, the body is the file
  API->>PG: runs row, kind upload, status queued
  API-->>UI: 202 with the upload id
  Note over UI,API: the person is free again here
  W->>W: read the file into text and segments
  W->>PG: source revision, segments, chunks (text in blobs by sha-256)
  W->>PG: discovery run over the new sources
  W->>PG: population run: entities, facts, evidence
  PG-->>ES: change stream (Debezium), eventually
  loop every 0.7 s while something is in flight
    UI->>API: GET /ui/uploads?ids=
    API-->>UI: stage of each file
  end
  UI->>UI: reload every open list when a file is done
```

The request carries the raw bytes (no multipart form, so no extra dependency), the name in the query string, and the day the file was last changed. It is answered as soon as the bytes are on disk and a row exists. One worker thread does the rest.

### Stages

```mermaid
stateDiagram-v2
  [*] --> queued: accepted (202)
  queued --> reading: worker picks it up
  reading --> failed: cannot be read (scan, password, damaged)
  reading --> done: same content already here (duplicate)
  reading --> schema: stored as a source revision
  schema --> facts: discovery finished
  schema --> done: no ontology yet (stored, waiting)
  facts --> done: facts and entities counted
  facts --> failed: extraction failed (the source is kept)
  done --> [*]
  failed --> [*]
```

The state of an upload is a row in the existing `runs` table (`kind = upload`). The stage is in `stats.stage`, the file's name, size, sha-256 and who dropped it are in `params`. No table was added. Because the row is written through the store it has a history on the transaction axis like any other row, and it flows to Elasticsearch with the rest.

### Batches

Files dropped together are read one by one and then extracted together: one discovery run and one population run for the batch, not one per file. Discovery sees more at once, and a model backend is called once per batch.

```mermaid
flowchart LR
  subgraph one["per file"]
    A["parse<br/>files.py"] --> B["redact PII"] --> C["store revision,<br/>segments, chunks"]
  end
  subgraph batch["once per batch"]
    D["discovery<br/>new classes and properties"] --> E["population<br/>entities, facts, evidence"] --> F["knowledge passes<br/>duplicates, contradictions, summaries"]
  end
  C --> D
  X["a file that cannot be read"] -.-> Y["failed, with the reason;<br/>the rest of the batch goes on"]
```

## Reading each kind of file

Every file becomes the same thing a connector produces: one canonical text body and segments with character offsets into it. From there nothing knows it was a file. Evidence cites offsets, so a fact from page 7 of a PDF opens at the words it came from.

```mermaid
flowchart TB
  PDF[".pdf"] --> P1["pypdf: lines with position and type size"]
  P1 --> P2["drop running heads and page numbers"]
  P2 --> P3["larger type becomes a heading,<br/>line gaps become paragraphs"]
  P1 --> P4["layout pass: aligned columns become tables"]
  P3 --> PAGE
  P4 --> PAGE
  DOCX[".docx"] --> D1["zip + XML: heading styles, lists, tables"] --> PAGE
  PPTX[".pptx"] --> S1["zip + XML: one section per slide"] --> PAGE
  MD[".md"] --> PAGE
  HTML[".html"] --> H1["structured reader,<br/>plain-text fallback"] --> PAGE
  TXT[".txt"] --> T1{"speaker lines?"}
  T1 -- "yes" --> CALL
  T1 -- "no" --> PAGE
  VTT[".vtt .srt"] --> CALL
  JSON[".json"] --> J1{"turns or storage?"}
  J1 -- "turns" --> CALL
  J1 -- "storage" --> PAGE
  PAGE["page: sections and tables"]
  CALL["transcript: speaker turns"]
```

| File | What is kept | Notes |
| --- | --- | --- |
| PDF | Headings, paragraphs, tables, page count, the date in the file | Needs selectable text. A scan is refused with that reason; there is no OCR. A password-protected file is refused. A PDF whose lines are speaker turns is read as a call |
| Word (.docx) | Heading styles, lists, tables, the modified date | Read with the standard library. Old `.doc` is refused with a hint to save as `.docx` or PDF |
| PowerPoint (.pptx) | One section per slide, titled by the slide title; tables | Speaker notes and pictures are not read |
| Markdown | Headings, lists, tables, fenced code left as it is | |
| Plain text | Paragraphs, or speaker turns | A file is a call when at least two people each speak more than once in `Name: words` lines. A leading time stamp is kept as the time of the turn |
| HTML | Headings, paragraphs, lists, tables | Scripts, styles and navigation are dropped. Markup the structured reader does not walk falls back to plain text so no words are lost |
| .vtt, .srt, .json | As before | The same parsers the command line always used |

### Why PDFs get three passes

A PDF stores positioned glyphs, not paragraphs. Read naively, a sentence is cut wherever the page wrapped it, and a table becomes a run of loose words. Both hurt extraction: the offline backend reads sentence by sentence and only understands real tables, and a model backend does better with intact sentences too.

```mermaid
flowchart LR
  R["raw lines<br/>y position, type size"] --> H{"type larger<br/>than body?"}
  H -- yes --> HD["heading<br/>largest size = level 1"]
  H -- no --> G{"gap to previous line<br/>> 1.35 x usual?"}
  G -- yes --> NP["new paragraph"]
  G -- no --> J["join to previous line<br/>re-join hyphenated words"]
  L["layout text<br/>(columns kept as spaces)"] --> T{"3+ columns aligned<br/>over 2+ rows?"}
  T -- yes --> MT["Markdown table,<br/>placed where its words sit"]
```

The plain pass keeps the reading order of multi-column pages. The layout pass keeps the columns of a table. A table found by the layout pass replaces the matching words of the plain pass only when they match word for word; otherwise the text is left as it was. A PDF with no headings is cut into one section per page, named "Page n".

![The source page of a dropped PDF](img/drop/04-pdf-source.png)

The sample PDF as a source. Headings, paragraphs and the table are back, evidence is marked in place, and the line under the title says who added the file and how it was dated.

## Dates, duplicates, revisions

Valid time needs a date for the source. It is taken, in this order, from the file itself (PDF and Office metadata, or the `date` of a JSON export), from the day the file was last changed on the person's disk, or from the day it was dropped. Which one was used is stored as `meta.date_source` and shown on the source page.

```mermaid
flowchart TB
  D["file dropped"] --> S{"same name<br/>seen before?"}
  S -- no --> N["new source, revision 1"]
  S -- yes --> C{"same text?"}
  C -- yes --> U["nothing to do:<br/>'Already here', no run"]
  C -- no --> R["revision n+1<br/>old revision superseded,<br/>its evidence re-pointed or sent to review"]
```

The source's stable id is `upload:<file name>`, so dropping a changed file with the same name makes a new revision, with the existing revalidation of evidence. Dropping the same file again is recognised after parsing (same text) and nothing is extracted twice.

![A scan, a picture, a duplicate and a deck](img/drop/05-refused-and-duplicate.png)

Four files at once: the scan is refused with the reason, the picture never leaves the browser, the PDF from before is recognised, the slides are read.

## When there is no ontology yet

Population needs classes to extract against. On an empty database, discovery runs over every source that has not been read yet, not just the new batch. With the offline backend a single small file rarely repeats itself enough to propose a class, so the file is stored and marked "waiting for an ontology". When later files arrive and classes appear, every waiting source is read in that same batch, and the earlier uploads show their counts.

```mermaid
flowchart LR
  A["first file,<br/>empty ontology"] --> B["discovery over<br/>all unread sources"]
  B --> C{"any classes?"}
  C -- no --> W["stored, waiting<br/>(nothing failed)"]
  C -- yes --> P["population over the batch<br/>and everything waiting"]
  W -. "next drop" .-> B
```

## Where the data lives

```mermaid
flowchart LR
  subgraph disk["API host"]
    SP["spool: the file's bytes,<br/>only until it is read"]
  end
  subgraph pg["Postgres (write side)"]
    RU["runs: the upload and its stage"]
    DO["documents, segments, chunks"]
    BL["blobs: text by sha-256"]
    VE["versions: both time axes"]
  end
  subgraph es["Elasticsearch (read side)"]
    RM["read models: sources, facts, entities"]
    VI["versions index"]
  end
  SP --> DO
  RU --> VE
  DO --> BL
  DO --> VE
  VE -- "Debezium" --> RM
  VE -- "Debezium" --> VI
```

The original file is not kept. Its bytes wait in a spool directory (`ONTOSVC_UPLOAD_DIR`, default `.ontosvc/uploads`) until the worker has read them, then they are deleted; what stays is the text, in `blobs`, and the file's sha-256, name and size in the source's `meta.upload`. The progress endpoint reads Postgres directly, so the tray is never behind. The lists come from Elasticsearch when it is configured and are eventually consistent; the page reloads them once when a file finishes and once more 1.5 seconds later.

After a restart, uploads that were accepted but not finished are picked up again if their bytes are still in the spool, and marked failed with "drop it again" if not.

## Removing a source

A file dropped by mistake can be removed from its source page. This calls the existing `DELETE /documents/{id}` and its cascade: facts that rest only on that source are retracted, facts other sources support stay, and the history keeps what was known before.

![Removing a source](img/drop/06-remove.png)

## Who may do what

| Action | Least role (when the team has members) |
| --- | --- |
| Drop files | curator |
| Remove a source | steward |
| See uploads and their progress | viewer |

While looking at another point in time (the clock in the top bar) files cannot be added; the workbench says so.

## API

| Route | What it does |
| --- | --- |
| `POST /ui/uploads?name=<file name>&modified=<YYYY-MM-DD>` | The body is the file. Answers 202 with the upload. 415 for a kind of file that is not read, 413 over the size limit, 400 for an empty file |
| `GET /ui/uploads?ids=a,b&limit=30` | Uploads, newest first, each with `status` (`queued`, `running`, `done`, `failed`), `stage`, `doc_id`, `facts`, `entities`, `duplicate`, `pending`, `error`; also the accepted extensions and the size limit |
| `GET /ui/uploads/{id}` | One upload |

```bash
curl -X POST --data-binary @review.pdf "http://localhost:8000/ui/uploads?name=review.pdf"
```

The command line reads the same formats: `ontosvc ingest path/to/folder` now takes PDF, Word, PowerPoint and Markdown too.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `ONTOSVC_UPLOAD_MAX_MB` | 50 | Largest file accepted |
| `ONTOSVC_UPLOAD_DIR` | `<ONTOSVC_STATE_DIR>/uploads` | Where bytes wait until they are read |
| `ONTOSVC_UPLOAD_DISCOVERY` | on | Look for new classes and properties in dropped files before extracting. Off: extract against the ontology as it is |

With `ONTOSVC_BACKEND=claude` every drop calls the model for discovery and extraction. The existing budget cap (`ONTOSVC_BUDGET_USD`) applies.

## Try it

```bash
pip install -e ".[dev]"
ontosvc demo                      # http://127.0.0.1:8000
# drag the files in data/samples/drop onto the window
```

`data/samples/drop` holds a PDF, a Word file, slides, a Markdown page, a call transcript, and a scanned PDF that is refused.

## What is not built

- OCR. A scanned PDF is refused with the reason.
- Keeping the original file for download. Only its text and its sha-256 are kept.
- Old binary Office formats (`.doc`, `.ppt`), spreadsheets, email files, images, audio.
- Tables in PDFs with fewer than three columns, tables that run across pages as one table, and merged cells. They stay as plain lines.
- More than one worker. Uploads are processed by one thread in the API process that accepted them; with several API processes each handles its own. The spool directory must be on that process's disk.
- A choice in the UI of how a file is read (for example forcing "this is a call"). Detection is automatic.
- Accuracy on real documents is not measured. The offline backend reads the phrasings of the synthetic corpus; prose it does not know yields few facts until the Claude backend is used.

## Files

| Path | What |
| --- | --- |
| `src/ontosvc/files.py` | Readers for every format |
| `src/ontosvc/uploads.py` | Accepting, the worker, progress, the `/ui/uploads` routes |
| `src/ontosvc/static/app/js/uploads.js` | Drop layer, tray, file button, "Added by hand lately" |
| `tests/test_uploads.py` | 13 tests, in the pytest run |
| `tests/ui/uploads.js` | 31 browser checks, not in CI; second argument is a screenshot directory |
| `tests/test_cdc_e2e.py` step 4e | The dropped file through the real change stream |
| `data/samples/drop/` | Sample files |
