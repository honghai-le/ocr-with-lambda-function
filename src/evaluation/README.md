# Evaluating routing and OCR output

Two questions, measured separately:

1. **Routing**: was each page sent to the reader it needs?
2. **Output**: is the Markdown that comes back correct, including tables, numbers, and
   the relationships in charts and diagrams?

The first is free to measure. The second costs Claude calls, so saved outputs are
re-scored for free.

## The metrics

### Routing (labelled pages, no model call)

| Metric | What it counts | Why it matters | Starting target |
| --- | --- | --- | --- |
| **Under-routing** | pages sent to a cheaper reader than they need, e.g. a chart page read as plain text | content lost with nothing to say so: the dangerous error | **0** on the labelled set |
| **Over-routing** | pages sent to Claude that the local reader would have read | money spent without need | as low as under-routing allows |
| Reach Claude | share of pages that go to Claude, whole or as figures | the cost driver | depends on your documents |
| Recall by kind | per labelled kind, the share that got at least the route it needs | shows which kind the rules miss | 100% for every kind |
| Confusion | labelled kind against predicted kind | shows what a missed kind was mistaken for | |

A page counts as correct when its route is exactly the one its kind needs:

| Labelled kind | Route it needs |
| --- | --- |
| `blank` | skip |
| `text`, `table`, `columns` | local |
| `text_with_images` | local+figures |
| anything else, `table_layout` included | vision |

Routes are ranked skip < local < local+figures < vision. A lower route than needed is
under-routing, a higher one is over-routing. A page labelled `table` that is read
locally as plain text also counts as under-routed: its route is right, but its rows
and columns are lost.

### Output (against expected Markdown)

| Metric | What it measures | Reads well when |
| --- | --- | --- |
| **CER** (character error rate) | edits (insert, delete, replace) to turn the output into the expected text, divided by its length. Computed on a word alignment, so line wrapping does not count | lower is better. Clean print should be well under 2% |
| **WER** (word error rate) | the same, in words | lower is better |
| **Word F1** | words in common, ignoring order | high word F1 with a high CER means reading-order trouble, not misread characters |
| **Number F1** | the numbers in both, matched exactly. A value the model marked `~` (read off a chart axis) may be within 5% | the error that costs most in business documents. Aim for 100% on printed numbers |
| **Table cell F1** | each cell paired with its column header | a misread header costs that whole column |
| **Table row F1** | whole rows matching exactly | strict: one wrong cell fails the row |
| **Diagram node F1** | the box labels | |
| **Diagram edge F1** | (from, to, direction), matched on the normalised box labels. Read from Mermaid or from `A → B` lines | **the relationship metric**: a correct set of words with a wrong arrow scores zero for that arrow |
| Structural issues | unclosed code fence, Mermaid without a header or without edges, table rows with different cell counts, values read off an axis | needs no reference at all: run it on every output in production |

Text and numbers are scored on the extracted content only. The model's
**Description** paragraphs are its own words, not extracted text, so they are left
out. Mermaid and Chart.js blocks are left out too: they are scored by the diagram
metrics.

### Why not cross-entropy, and where cross-validation fits

- **Cross-entropy and perplexity** need the probability the model gave each token. The
  Claude Messages API does not return token log-probabilities, so there is no
  per-token confidence to score. Cross-entropy is also a training loss, not a measure
  of whether a document was read correctly. **Agreement** replaces it: two
  independent reads that agree are likely right, and pages where they disagree go to
  review.
- **Cross-validation** fits the routing thresholds. When you tune `RoutingThresholds`
  on your labelled pages, tune on some folds and report on the held-out fold. A
  threshold tuned and measured on the same pages looks better than it will be in
  production.

## Three levels of reference

| Level | Reference | Cost | Use it for |
| --- | --- | --- | --- |
| 1. Labelled set | page kinds and expected Markdown written by a person | labelling time, plus Claude calls once | the real numbers: release decisions, model changes, threshold tuning |
| 2. Free ground truth | the file already holds the exact answer: the text layer of a born-digital page, the data of a native workbook chart | a few Claude calls | spot checks on any document, no labelling |
| 3. No reference | agreement between two reads, and structural checks | free (structure) or a few calls (agreement) | production monitoring: which outputs need a human look |

### Level 1: build a labelled set

1. **Sample by kind, not at random.** Most pages are plain text, so a random sample
   has almost no charts. Take about 30 to 50 pages of each kind you receive:
   - text
   - text with photos
   - scans
   - tables
   - charts
   - diagrams
   - slides
   - forms

   Take them from real files, across senders and years.
2. **Label each page by what it needs, not by how it looks.**
   - A text page with a photo of a chart is `text_with_images`: the photo can be
     cropped.
   - A text page with a vector chart is `chart`: the chart is drawn with paths and
     cannot be cropped from its objects.
   - A born-digital table is `table`: the code rebuilds it from where its words sit.
     If its structure is beyond that (merged cells, a note across the columns), label
     it `table_layout`: it needs Claude. A scanned table is `scanned`.
   - Born-digital text in two to four columns is `columns`.

   Kinds are the `ContentKind` values:
   - `blank`, `text`, `text_with_images`, `columns`
   - `scanned`, `table`, `table_layout`
   - `chart`, `diagram`, `graphics`
   - `image_layout`, `unreadable_text`, `picture`
3. **Write the expected Markdown in the output's own format.** Tables as Markdown
   tables, diagrams as Mermaid (or `A → B` lines), chart data as a table. Two people
   should label a part of the set separately. Where they disagree, the label rule is
   unclear: fix the rule, not just the page.
4. **Record it in a manifest**, with paths relative to the manifest file:

```json
{
  "documents": [
    {
      "file": "files/annual-report.pdf",
      "pages": {"1": "text", "2-3": "scanned", "4": "chart", "5": "text_with_images"},
      "gold": "gold/annual-report.md"
    },
    {"file": "files/flows.xlsx", "gold": "gold/flows.md"}
  ]
}
```

`scripts/make_eval_example.py` builds a small set whose truth is known by
construction. Use it to try the commands below before labelling your own.

```powershell
python scripts/make_eval_example.py eval/example
```

### Level 2: references the file already holds

- **Born-digital pages.** Their text layer is exact. Send a few of them to Claude
  anyway and compare. This measures Claude's reading accuracy on your kind of
  document without labelling anything. The text layer follows the content stream, so
  trust word F1 over CER when the page layout is complex.
- **Native workbook charts and shapes.** Their XML holds the exact data and
  connections. To test Claude on charts, put the same chart in a PDF or a picture and
  compare Claude's table against the XML. You get a chart test set with perfect labels.

### Level 3: no reference

- **Two reads of the same page**, compared with the same metrics. Low edge F1 between
  two reads of a diagram means the model is unsure of the relationships: send that
  page to review.
- **Claude against Textract, for text-only scans.** Compare the words only. Never use
  Textract as a check on relationships: it does not read them.
- **Structural issues** on every output: free, and they catch broken Mermaid or
  ragged tables before anyone reads the result.

## Commands

Run from the repository root. In PowerShell, set the import path once per session:

```powershell
$env:PYTHONPATH = "src"
```

**Routing** against the labelled pages. Free and fast, so it fits in CI:

```powershell
python -m evaluation.cli routing eval/example/manifest.json
```

```text
Routing on 10 labelled page(s)

  correct route     100.0%
  under-routed        0.0%   content can be lost: target 0
  over-routed         0.0%   sent to Claude without need: costs money
  reach Claude       50.0%   whole page or its figures

Recall by expected kind (got at least the route it needs):
  blank              100.0%
  chart              100.0%
  columns            100.0%
  ...

Confusion (expected kind -> predicted kinds):
  chart              graphics 1
  table              table 2
  columns            columns 1
  ...
```

When a page is misrouted, the report lists it with the rule's reason, under-routed
pages first. That shows which threshold to move.

**Output** against expected Markdown. Documents without a saved output are processed
with Claude, and the output is saved. Later runs re-score the saved files for free:

```powershell
python -m evaluation.cli ocr eval/example/manifest.json --outputs eval/outputs
```

The table below shows the scorer on the example workbook. The first row is the real
output, which is read from the XML. The second row is a copy changed by hand to show
how errors register: one digit changed (150 to 160), one arrow reversed, and one value
written as `~108`.

```text
document                        CER    WER  words  numbers  cells   rows  edges
-------------------------------------------------------------------------------
flows.xlsx                     0.0%   0.0% 100.0%   100.0% 100.0% 100.0% 100.0%
flows.xlsx (changed by hand)   2.5%   8.3%  93.2%    88.9%  87.5%  75.0%  50.0%
-------------------------------------------------------------------------------
overall                        1.3%   4.2%  96.6%    94.4%  93.8%  87.5%  75.0%

Structural issues:
  flows.xlsx (changed by hand): 1 value(s) read off a chart axis (marked ~)
```

The `~108` still counts as a match for 110, because it is within 5%. The reversed arrow
halves the edge F1 of a two-edge diagram, while CER moves by only 2.5%. That is why diagrams get their own metric.

**Crosscheck** of any PDF, with no labels (level 2 and 3). It sends `--pages`
born-digital pages to Claude and compares them with the text layer. It reads
`--repeat` vision pages twice and reports the agreement:

```powershell
python -m evaluation.cli crosscheck path/to/file.pdf --pages 3 --repeat 2
```

Every command takes `--json` for machine-readable output. `ocr` and `crosscheck` take
`--model opus|sonnet`, to compare models on the same set.

## A working routine

1. **Before turning routing on for a new document source**: label about 100 pages,
   run `routing`, and tune `RoutingThresholds` with cross-validation until
   under-routing is 0.
2. **In CI**: run `routing` on the labelled set. It is free, so a change to the rules
   cannot quietly start losing pages.
3. **When the model, prompt or effort changes**: run `ocr` on the labelled set with
   both settings and compare numbers, cells and edges side by side. Cost per document
   is in the `--json` output.
4. **In production**: keep structural checks on every output, and run a small
   `crosscheck` sample each week. Send low-agreement pages to a person; once checked,
   they make good new labelled examples.

## Limits of these metrics

- CER counts reading-order differences as errors; word F1 does not. Read them together.
- Edge F1 matches boxes by their normalised label. A typo in a box label breaks every
  edge of that box, which is strict, but a mislabelled box is a real error.
- Table F1 compares cells, not layout. Merged cells and multi-line headers are only
  approximated.
- Agreement between two reads is not accuracy. Two reads can agree on the same
  mistake, so use level 1 for decisions and levels 2 and 3 to find pages to check.
