# Content routing: read each page with the cheapest reader that can read it

Before this change, every PDF page went to Claude vision. Claude is the best reader for
scans, charts and diagrams, and the most expensive one. For born-digital text and
tables the PDF already holds the exact characters and where each one sits, so the
model is not needed.

Content routing looks at what each page is made of before anything is sent. It then
sends each part to the reader that fits it:

| What the part holds | Reader | Cost |
| --- | --- | --- |
| Born-digital text | the PDF's own text layer | free |
| Born-digital tables and text in columns | rebuilt from the positions of the words and the lines drawn on the page | free |
| Text plus photos or other pictures | text layer, plus each figure cropped and sent to Claude | one small image per figure |
| Scans (tables included), charts, diagrams, layouts the code cannot split reliably | Claude vision, the whole page | one page |
| Blank page | skipped | free |
| Workbook cells (already a table), charts and shapes | the workbook's own XML | free |
| Workbook pictures | Claude vision | one image |

**Charts and diagrams always go to Claude vision.** Their meaning is in the
relationships between blocks: which box points to which, which bar belongs to which
label. A plain OCR engine (Textract or a cheaper OCR model) returns the words and loses
those relationships, so routing never picks one for charts or diagrams. The one
exception is a chart or diagram that exists as native objects in an `.xlsx`. The
workbook stores its exact data and connections, so they are read from the XML. That
is not OCR: it is exact, with nothing to infer.

The rest of this file covers:

- the pipeline
- how a page is classified
- how Microsoft's document services solve the same problem, and what we take from them
- an example
- configuration and limits

How to measure whether routing and the OCR output are right is covered in
[evaluation/README.md](evaluation/README.md).

## Pipeline

```mermaid
flowchart TD
    A["File or batch of files"] --> B["Detect file type<br>(magic bytes)"]
    B -->|pdf| C["Profile every page<br>(PDF objects, no rendering, no model)"]
    B -->|xlsx| X["Read cells, chart XML,<br>drawing XML, SmartArt"]
    B -->|image| V
    B -->|csv| L
    C --> D{"Classify page<br>(domain/routing.py)"}
    D -->|blank| S["Skip"]
    D -->|text| L["Local reader<br>(text layer / cells)"]
    D -->|"born-digital table,<br>text in columns"| T["Table and column reader<br>(word positions, drawn lines)"]
    D -->|text + pictures| F["Text layer locally,<br>each figure cropped"]
    D -->|"scan, chart, diagram,<br>layout the code cannot split"| V["Claude vision<br>(consecutive pages together)"]
    T --> M
    F -->|figures| V
    F -->|text| L
    X -->|"cells, charts, shapes"| L
    X -->|pictures| V
    L --> M["Compose Markdown<br>in document order"]
    V --> M
```

Files are independent, so a batch runs in parallel: one Lambda invocation per file,
as today. Within a file, the Claude calls run in parallel up to `MAX_CONCURRENCY`.

### How a PDF page is classified

`infrastructure/loaders/pdf_profiler.py` reads each page's objects with PDFium
(pypdfium2):

- text characters
- characters drawn invisibly (a scanner's OCR layer)
- placed pictures and their positions
- drawn paths and shapes
- rotation
- on a page that may hold a table or columns: each word and where it sits, and the
  straight lines drawn on the page

Nothing is rendered and no model is called. Profiling a page takes milliseconds.

`domain/routing.py` turns that profile into a decision. The rules run in order and the
first match wins:

| # | Rule (starting thresholds, in `RoutingThresholds`) | Kind | Route |
| --- | --- | --- | --- |
| 1 | no text, no picture of at least 2% of the page, no drawing that matches rule 5 or 6 | `blank` | skip |
| 2 | more than 10% of the text layer does not decode (`�`, private-use characters, control characters) | `unreadable_text` | vision |
| 3 | pictures cover at least 60% of the page and fewer than 20 visible characters | `scanned` | vision |
| 4 | pictures cover at least 60% of the page, with real text | `image_layout` | vision |
| 5 | at least 25 drawn paths outside tables | `graphics` (chart, diagram, text drawn as outlines) | vision |
| 6 | at least 3 drawn shapes with an area outside tables, together covering at least 2% of the page | `graphics` (a small chart drawn with few paths) | vision |
| 7 | a table or text in columns that the code cannot split into reliable cells (see below) | `table_layout` | vision |
| 8 | at least 3 text lines split into columns outside any table | `table_layout` | vision |
| 9 | pictures of at least 2% of the page, on a rotated page | `text_with_images` | vision |
| 10 | pictures of at least 2% of the page | `text_with_images` (or `table`, `columns`) | local + figures |
| 11 | a table found | `table` | local |
| 12 | text in columns found | `columns` | local |
| 13 | otherwise | `text` | local |

The two possible mistakes do not cost the same:

- A scanned page sent to the local reader loses its content, and nothing says so.
- A text page sent to Claude only costs money.

So every rule that is unsure sends the page to Claude. A table read as plain text
loses its rows and columns, so a born-digital table is rebuilt from where its words
sit, and when the code cannot place every piece of text in a cell, the page goes to
Claude. A scan with an invisible OCR layer still goes to Claude, because scanner OCR
is often poor and has no table structure.

Consecutive vision pages are sent together, up to `PDF_PAGES_PER_CHUNK`, so Claude
keeps the context across them: a table that continues on the next page, a heading
above a chart. Each figure crop is rendered at about the picture's own resolution, at
least 144 dpi, then sent like an uploaded image.

If PDFium cannot open a file that pypdf can, the whole file goes to Claude as before.

### How a born-digital table or text in columns is read

A born-digital PDF places every word at exact coordinates, so rows and columns can be
read with geometry alone. `domain/layout.py` does it the way Tabula's "stream" and
"lattice" modes do, on the words and lines the profiler collected:

1. **Lines.** Words whose vertical centres line up form a line.
2. **Pieces.** A line is cut where the space between two words is wider than 1.5 line
   heights (about four spaces), or where a drawn vertical line runs between them.
3. **Grids.** At least 3 nearby lines cut into pieces form a grid. Up to 2 lines in a
   row without a cut may sit inside it: a section row, or a paragraph end in one column.
4. **Columns.**
   - Ruled table: at least 3 vertical lines that run along 80% of the grid. The
     columns lie between them. Every line inside the border belongs to the table.
     When the table is ruled between its rows, the lines of a wrapped cell join their
     row.
   - Any other grid: columns lie at the strips of white space that no piece crosses.
     Horizontal rules (a booktabs header rule) are kept as part of the table.
   - Borders drawn cell by cell are joined into whole lines first.
5. **Decision** (`classify_grid`, thresholds in `RoutingThresholds`):

| The grid | Kind | Output |
| --- | --- | --- |
| not ruled, 2 to 4 columns of about the same width, at least 4 words per line in every column, 70% of the cells filled | `columns` | text read column by column, paragraph breaks kept |
| at least 50% of the cells filled, and one column of short cells (3 words or fewer on average) | `table` | Markdown table, first row as the header |
| a piece crosses a column boundary below the first 2 lines (a merged cell, a note across the table), two separate pieces fall into one column of an unruled grid, or neither shape fits | `table_layout` | the page goes to Claude |

Text above, between and below the grids keeps the text layer's order. Lines drawn
inside a table are its borders, not a drawing, so they do not count toward rules 5
and 6.

Why not a library: in a trial on the example pages, pdfplumber's line strategy read the
fully ruled table perfectly, but found nothing in the unruled and booktabs tables. Its
text strategy cut prose into tables and read a chart's gridlines as an empty table. It
would also add six packages to the Lambda, `cryptography` among them. The geometry
above uses only the PDFium data the profiler already reads.

### How a workbook is read

`infrastructure/loaders/xlsx_drawings.py` reads the parts openpyxl does not. It uses
`defusedxml`, because the file is untrusted input.

| Part | Where it lives | Output |
| --- | --- | --- |
| Cells | `xl/worksheets/sheetN.xml` | Markdown table |
| Charts | `xl/charts/chartN.xml`: type, title, series, categories, values, or the cells the series formula points to | Markdown table, or Chart.js with `CHART_FORMAT=chartjs`, plus a description |
| Shapes and connectors | `xl/drawings/drawingN.xml`: a connector names the shapes it joins (`a:stCxn`, `a:endCxn`); arrowheads give the direction | Mermaid flowchart |
| Lines drawn by hand | the same drawing: a plain line is not glued to anything, so its two ends are snapped to the nearest shape within 0.15 inch | the same flowchart |
| SmartArt | `xl/diagrams/dataN.xml`: items and their parent-child links | Mermaid hierarchy |
| Pictures | `xl/media/*`, attributed to the sheet that places them | Claude vision |

A sheet's cells are already a table, so they need no detection: they are written as
a Markdown table with no model, as before this change. Previously, charts and shapes
were dropped without a word, because openpyxl's read-only mode does not see them.

## How Microsoft does it

Microsoft's document services follow the same order: look at the layout first, then
send each part to the reader that fits it. The difference is that each step is a
paid model call. (Researched December 2026; check the current Azure documentation
before relying on a detail.)

**Azure AI Document Intelligence** offers several models:

- **Read**: OCR only, page by page.
- **Layout**: text, tables, selection marks, paragraphs, sections and figures, with
  Markdown output.
- **Prebuilt models**: fixed document types such as invoices, receipts and ID documents.
- **Custom models**: trained on your own documents.

For files that bundle several documents, a **custom classifier** labels each page or
each run of pages. Its split mode is `none`, `auto` or `perPage`. Each part then goes
to the extraction model trained for its type. This is "classify, then route", with
the classifier itself a model billed per page.

**Azure Content Understanding** (generally available since Ignite 2025) runs layout
first, then optional **figure analysis** on the figures it found:

- charts come back as Chart.js definitions
- flowcharts, sequence diagrams and Gantt charts come back as Mermaid
- a setting chooses Chart.js or a Markdown table for charts

The figure step is opt-in because it costs more than the layout pass.

**Azure AI Search indexing** handles mixed PDFs the cheapest way:

- the document's native text is extracted directly
- `imageAction: generateNormalizedImages` pulls out only the embedded images
- the OCR skill runs on those images only
- the Text Merge skill puts the OCR text back where each image was

Only the pictures are OCR'd, never the whole page. Our `local+figures` route copies
this pattern.

**MarkItDown** (open source) converts Office files and PDFs to Markdown for LLMs.
It reads native formats directly, and only calls an LLM or Document Intelligence when
the content is an image.

**Research models**, LayoutLMv3 and DiT (Document Image Transformer), classify page
images, for example on the RVL-CDIP dataset. Classifiers like these sit behind
page-type detection.

### What we take, and what we do differently

| Microsoft | Here |
| --- | --- |
| Layout model on every page, billed per page | Page profile from the PDF's own objects: free, milliseconds per page |
| Custom classifier to split and label pages | Rules on the profile (`decide_page`), with the reason written next to each decision |
| Native text, OCR only on extracted images, Text Merge | `local+figures`: text layer read locally, figures cropped and sent to Claude, in page order |
| Figure analysis: charts as Chart.js, diagrams as Mermaid | The same formats. Native workbook charts and shapes come from their XML; pictured ones come from Claude |
| `chartFormat`-style setting | `CHART_FORMAT=table` or `chartjs` |
| One extraction model per document type | One vision model (Claude) for everything visual: it keeps relationships, which plain OCR does not |

The difference that matters for cost: Microsoft pays a model to find out what a page
is, while here the file structure answers that for free. That works because most
business PDFs are born digital. A model is needed only where pixels must be read.

## Example

Run `python scripts/make_eval_example.py eval/example` to build a 10-page PDF with
every kind of page, plus a workbook. Then look at the routing plan. This is a dry run:
no API key is needed and no model is called.

```powershell
$env:PYTHONPATH = "src"; python -m entrypoints.cli eval/example/files/report.pdf --plan
```

```text
report.pdf (pdf)

part     kind              route          why
-------  ----------------  -------------  ---
page 1   text              local          1170 characters of text, no figures
page 2   scanned           vision         pictures cover 100% of the page, 0 visible characters
page 3   blank             skip           no text, figure or drawing
page 4   text_with_images  local+figures  520 characters of text read locally, 1 figure(s) to Claude
page 5   graphics          vision         4 drawn shapes cover 12% of the page: a chart or diagram
page 6   table             local          table of 4 rows x 3 columns read from word positions
page 7   graphics          vision         7 drawn shapes cover 4% of the page: a chart or diagram
page 8   scanned           vision         pictures cover 100% of the page, 0 visible characters (has an invisible OCR layer)
page 9   columns           local          text in 2 columns read column by column
page 10  table             local          ruled table of 4 rows x 3 columns read from word positions

10 part(s): 1 skip, 4 local, 1 local+figures, 4 vision. Claude would read 5 input(s).
```

Add `--json` for the same plan as JSON, including each figure's box. When the file is
processed without `--plan`, page 2, page 5 and pages 7 to 8 go to Claude in three
requests, and page 4's figure as an image. The tables on pages 6 and 10 (one with no
lines, one ruled) are rebuilt locally. Page 10 comes out as:

```markdown
Shipping rates

| Region | Days | Cost |
| --- | --- | --- |
| North | 2 | 4.90 |
| South | 3 | 6.50 |
| West | 5 | 8.00 |
```

The workbook needs no model at all: its chart and flowchart are read from the XML.

```powershell
$env:PYTHONPATH = "src"; python -m entrypoints.cli eval/example/files/flows.xlsx --plan
```

````markdown
## Chart: Orders by quarter (Orders)

| Category | Orders |
| --- | --- |
| Q1 | 120 |
| Q2 | 80 |
| Q3 | 150 |
| Q4 | 110 |

**Description**

Column chart 'Orders by quarter' with 1 series of 4 data points, read from the workbook's chart definition (data: 'Orders'!$B$2:$B$5).

## Diagram 1 (Orders)

```mermaid
flowchart LR
    n10["Receive order"]
    n11["Check stock"]
    n12["Ship parcel"]
    n10 --> n11
    n11 --> n12
```
````

## Configuration

| Variable | Values | Default | Effect |
| --- | --- | --- | --- |
| `CONTENT_ROUTING` | `auto`, `off` | `auto` | `off` sends every PDF page to Claude, as before this change. The CLI flag `--routing` overrides it. |
| `CHART_FORMAT` | `table`, `chartjs` | `table` | How charts read from a workbook are written |

The thresholds are in `RoutingThresholds` (`domain/routing.py`). They are starting
values. Calibrate them on a labelled sample of your own documents with
`python -m evaluation.cli routing`: aim for no under-routed page first, then for
fewer over-routed ones.

## Code map

| File | Role |
| --- | --- |
| `domain/routing.py` | Page kinds, routes, profile, thresholds and the rules (`decide_page`, `classify_grid`), plus coverage and column helpers. Pure, no I/O |
| `domain/layout.py` | Words and drawn lines into text lines, tables and text columns (`read_layout`). Pure, no I/O |
| `domain/figures.py` | Chart and diagram data, and how they are written: Markdown table, Chart.js, Mermaid |
| `infrastructure/loaders/pdf_profiler.py` | Measures a page from its PDF objects, and collects its words and drawn lines for the layout reader. Reads the text layer, crops figures |
| `infrastructure/loaders/routed_pdf_loader.py` | Profiles, decides and emits work items in page order: text, Markdown tables, figures, vision runs |
| `infrastructure/loaders/xlsx_drawings.py` | Charts, shapes, connectors, SmartArt and picture placement from the workbook XML |
| `infrastructure/loaders/tabular_loaders.py` | The xlsx and csv loaders, sheet by sheet: cells, then charts, diagrams, text boxes, pictures |
| `application/plan_file.py` | The dry run behind `--plan` |
| `evaluation/` | Metrics and the evaluation CLI. See [evaluation/README.md](evaluation/README.md) |

## Limits and next steps

- **Pages the rules cannot decide well.** One option is a cheap classifier (Claude
  Haiku on a small thumbnail) only for pages near a threshold. It is not built yet.
  First measure on your own documents how many pages that would be.
- **Mixed pages go to Claude whole.** A page with paragraphs and a vector chart is
  sent entirely, because a vector chart cannot be cropped from its paths alone. It is
  correct, but it costs more than cropping the chart region would.
- **Textract is only the outage fallback** (`OCR_FALLBACK`), never a routing choice.
  If Claude is down while a chart or diagram page is read, Textract returns the words
  without the relationships. The segment then shows the `aws-textract` model, so it
  can be found and read again.
- **Workbook parts not read yet**:
  - newer chart types stored as `chartex` (waterfall, treemap, sunburst, funnel); the
    plan lists them as `skip`
  - SmartArt layouts other than parent-child hierarchies
  - EMF and WMF pictures (as before)
- **Tables read locally.**
  - A merged cell or a note across the columns sends the page to Claude (rule 7).
  - A wrapped cell joins its row only in a table ruled between its rows. Elsewhere each
    line of the cell becomes a row of its own: the text is kept, the row is split.
  - The first row is taken as the header.
  - A table that continues on the next page comes out as two tables.
  - Scanned tables have no text layer, so they still go to Claude.
- **Reading order.** The text layer follows the content stream, which usually matches
  reading order for single-column pages. Text in 2 to 4 even columns is read column by
  column; other multi-column layouts go to Claude by rules 7 and 8. Rotated pages are
  not read for tables: text in columns there goes to Claude by rule 8.
