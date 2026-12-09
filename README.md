# pdfa11y: free PDF accessibility remediation and metadata for OAKTRUST

The app has two tabs:

1. **Make accessible**: fixes PDFs for screen readers (described below).
2. **Metadata spreadsheet**: fills the OAKTRUST Dublin Core metadata template
   from the PDFs (see [Metadata tab](#metadata-tab)).

Checks and fixes the accessibility problems that take the most manual time in
Acrobat: **missing figure alt text** and **missing or wrong headings**. It also
fixes the title, language, tagging, bookmarks, links and tab order. Everything
runs on your own computer at no cost, and no document leaves the machine.

## Setup (once)

```powershell
.\setup.ps1
```

This installs what the tool needs and puts an **OAKTRUST PDF Accessibility**
shortcut on the desktop and in the Start menu.

### AI for figure alt text (pick one)

**Google Gemini API, free tier (for demos).**
1. Sign in at https://aistudio.google.com/apikey with a Google account and click *Create API key*.
2. In the app, open *Settings*, choose *Google Gemini API*, paste the key, click *Save settings*.
   The dot in the top-right corner turns green when the key works.

Only the cropped figure image, its caption and nearby text are sent, never the
whole PDF. **On the free tier Google may use what is sent to improve its
products, and people may review it.** Use it with public or sample documents only,
not unpublished submissions, until an approved service is chosen. Free-tier
rate limits apply; the app waits and retries automatically when it hits one.
The default model is `gemini-3.5-flash-lite`; any Gemini model that reads images
can be entered instead.

**Ollama (free, nothing leaves the computer).** Install from https://ollama.com, then:

```powershell
ollama pull gemma3:4b
```

and choose *Local AI (Ollama)* in Settings. `gemma3:4b` (about 3 GB) runs on a
16 GB laptop; `qwen2.5vl:7b` is better on complex charts.

Without either, the tool uses each figure's caption as alt text and flags it for review.
If the AI fails for a figure (bad key, no internet), that figure falls back to
its caption and the report says why.

## Using the app

1. Double-click **OAKTRUST PDF Accessibility**. It opens in your browser at
   `http://127.0.0.1:8765` (only this computer can reach it).
2. Drop one or many PDFs on the page. They are processed one after another.
3. Each file ends up as:
   - **Ready for OAKTRUST**: click *Download PDF*, spot-check, upload.
   - **Needs review**: click *Review*, fix or write the alt text next to each
     figure, check the heading outline, then click **Save alt text to PDF**. The
     file is re-checked at once and usually turns *Ready*.
   - **Could not process**: damaged or encrypted file; do it manually.
4. *Download all ready (ZIP)* gets every finished file at once.

Results are kept (in the `jobs` folder next to the app) until you click
*Remove*. Closing the app (*Settings → Close the app*) is optional; files
still waiting are picked up next time it opens.

## Metadata tab

Fills the OAKTRUST metadata template (`pdfmeta/metadata_template.xlsx`) with one
row per PDF: title, creator, advisor (`dc.contributor`), date, abstract,
publisher, type and language are read from each PDF; rights, publisher.digital,
format and description come from the batch settings.

1. Open the **2. Metadata spreadsheet** tab.
2. Either drop PDFs or a **.zip of PDFs**, or click **Use ready files** to use
   the files already made accessible in tab 1. Those rows list the
   `_accessible.pdf` name, which is the file you upload to OAKTRUST.
3. Optional: open **Batch settings** to change the fixed values. *Save as default*
   remembers them. `{month_year}` in a value becomes the current month (e.g.
   "File Converted for Accessibility on Dec 2026").
4. Click **Download spreadsheet** when it's ready. **Yellow cells** need a look:
   hover over one to see why. `review_status` says OK / CHECK / ERROR per row,
   and the *Processing log* sheet lists every file (including skipped non-PDFs).

**How fields are found.** Rules read the title page and abstract. If an AI is
available it reads the first 6 and last 2 pages too, and its answers are
checked against the PDF: the title and every name must appear in the text,
dates are made ISO, the type must be in the allowed list, and the abstract is
checked word for word. Choose the engine in *Settings → Metadata spreadsheet*:

| Setting | What happens |
|---|---|
| Local AI (Ollama) if running, otherwise rules *(default)* | Free; nothing leaves the computer. Uses the alt-text Ollama model unless *Ollama model for metadata* is set (`qwen2.5:7b` is good at this). |
| Google Gemini API | Uses the key saved for alt text. **The text of each PDF's first and last pages is sent to Google**: demo/public documents only, as for alt text. |
| Rules only | No AI. Fast; more cells get flagged. |

Your library's cataloguing rules (what counts as `dc.contributor`, which date
goes in `dc.date.created`, the allowed types, the standard batch values and
which column comes from where) are in **`pdfmeta/config.yaml`**, in plain
English. Edit them there, no coding needed. To change the template's columns,
replace `pdfmeta/metadata_template.xlsx` and update `columns:` in the config.

## Command line (optional)

```powershell
# 1. Check a file (score out of 100 plus each failing item)
py a11y.py check thesis.pdf

# 2. Fix one file -> thesis_accessible.pdf + thesis_accessible_report.html
py a11y.py fix thesis.pdf

# 3. Fix a whole folder of submissions
py a11y.py batch incoming\ processed\
```

`batch` sorts the results:

| Folder | Meaning |
|---|---|
| `processed\ready\` | Score ≥ 90, no critical failures, AI alt text accepted. Spot-check and upload. |
| `processed\needs_review\` | Something needs a person; the report says exactly what. |
| `processed\failed\` | The file couldn't be processed (damaged or encrypted). Do it manually. |
| `processed\reports\` | One HTML report per file, plus `summary.csv` for the whole batch. |

## Reviewing a file

Open its `_report.html`. It shows:

- the before → after score, and why the file needs review
- **every figure with its alt text in an editable box**, next to the image
- the **heading outline** (this is how screen reader users navigate), to check against the real sections
- every automated check, and the items only a person can judge

To correct alt text: edit the boxes, click **Download edits**, then run:

```powershell
py a11y.py apply-alt processed\needs_review\thesis.pdf thesis.alt-edits.json
```

## What it does

| Problem | Untagged PDF (LaTeX, scanned+OCR, "Print to PDF") | Tagged PDF (Word export) |
|---|---|---|
| No tags | Builds the full tag tree: H1–H6, P, L/LI, Caption, TOC, Figure, Link | Keeps the tags |
| Headings | Finds them by font size, bold, ALL CAPS and section numbers (1 / 1.2 / 1.2.3, "Chapter 3") | Turns bold or large "fake heading" paragraphs into real headings; fixes skipped levels |
| Figure alt text | Crops each figure and sends it, with its caption and nearby text, to the local AI | Same, for figures without alt text |
| Logos, rules, page numbers, running headers | Marked as artifacts (screen readers skip them) | Unchanged |
| Title / language / window title | Sets them (title taken from the title page) | Same |
| Bookmarks | Built from the headings | Same, if missing |
| Links | Tagged, with a description | Unchanged |

**PowerPoint / slide-deck PDFs** are detected automatically (landscape pages). On these:

- text boxes wrongly tagged as Figure (which hides their text) become readable text
- logos, shapes, background cards and images hidden under other images become artifacts
- each slide gets an H1 title (moved to the start of the reading order), an H2 subtitle and H3 card headings
- footers repeated on every slide are hidden from screen readers
- the first table row becomes column headers, flagged for a quick check

To fix text that a screen reader misreads (decorative fonts with broken
character maps), add an `actual_text` section to the edits file:

```json
{"alt": {"fig-p33-1": "..."}, "actual_text": {"Sav th Dates": "Save the Dates"}}
```

If an existing tag tree is badly incomplete (under 75% of the text tagged), the
tool discards it and re-tags from scratch. Use `--retag` or `--no-retag` to
force either behaviour.

The page appearance is never changed. Only invisible tags and metadata are added.

## Limits (still a person's job)

- **Tables**: simple tables below a "Table N" caption are tagged automatically (first row as headers). Others are tagged as text and the report lists their pages so you can tag them in Acrobat (Table/TR/TH/TD).
- **Scanned pages without text** need OCR first (e.g. OCRmyPDF, which is free). The checker flags these.
- **Equations**, **forms** and **vector drawings** (TikZ, drawn diagrams) aren't tagged as figures.
- **Reading order** follows the PDF's internal order. This is right for most single- and two-column layouts; check unusual layouts.
- The score covers machine-checkable items only, like Acrobat's checker. It doesn't measure alt-text quality or color contrast.

## Recommended final check

Before uploading, open the output in the free **PAC 2024** checker (axes4, a
PDF/UA validator) or run Acrobat's Accessibility Full Check. Both are
independent of this tool.

## Shared test server (Hugging Face Spaces)

For colleagues to test without installing anything, the same app runs as a
password-protected website on a free Hugging Face Space. Every push to `main`
on GitHub redeploys it automatically (`.github/workflows/deploy-hf.yml`).

**Set up once**

1. Create a free account at https://huggingface.co, then make an access token
   at https://huggingface.co/settings/tokens (type **Write**).
2. In this GitHub repository open *Settings → Secrets and variables → Actions*:
   - *Secrets* tab → **New repository secret**: name `HF_TOKEN`, value = the token.
   - *Variables* tab → **New repository variable**: name `HF_SPACE`, value =
     `<your-hf-username>/oaktrust-accessibility`.
3. Open the *Actions* tab → **Deploy to Hugging Face Space** → **Run workflow**.
   This creates the Space and uploads the app.
4. On the Space page open *Settings → Variables and secrets* and add:
   - secret `APP_PASSWORD`: the password testers will use (required).
   - secret `GEMINI_API_KEY`: optional; turns on AI alt text and AI metadata.
     Without it, alt text comes from captions and metadata from rules.
5. Wait for the Space to show **Running** (the first build takes a few minutes).

**Give testers** the direct address `https://<your-hf-username>-oaktrust-accessibility.hf.space`
and the password. The browser asks for a user name and password: any user name works.
Use the direct address, because the sign-in box does not appear inside the
Hugging Face page frame.

**Good to know**

- Use public or sample PDFs only: files are stored on Hugging Face's servers,
  and with a Gemini key, figure crops and page text go to Google's free tier.
- All testers share one list of files and one queue (files are processed one at a time).
- Settings are fixed by the Space secrets, and the page cannot close the server.
- The free Space sleeps after about two days without visitors (the next visit
  wakes it in about a minute). Restarts and redeploys clear all uploaded files.
- `serve.py` and the `Dockerfile` can run the same server anywhere Docker runs.

## Files

```
a11y.py              command-line entry point
launch.pyw           starts the web app (the desktop shortcut runs this)
serve.py, Dockerfile shared test server (password-protected; see above)
webapp/              the local web app (upload, review, download)
webapp/meta_routes.py  the Metadata tab's server side (its own queue)
pdfmeta/             metadata engine: pdf_text, rules, llm (Ollama/Gemini), postprocess, pipeline
pdfmeta/config.yaml  metadata rules, batch defaults, column mapping
pdfa11y/interp.py    reads page content: where every text, image and path is
pdfa11y/layout.py    lines -> blocks; heading / list / caption / TOC detection; heading levels
pdfa11y/tagger.py    builds tags for untagged PDFs
pdfa11y/repair.py    fixes already-tagged PDFs
pdfa11y/alttext.py   figure crops + AI alt text (Gemini API or local Ollama)
pdfa11y/audit.py     accessibility checker and score
pdfa11y/report.py    HTML review report
tests/               sample generators and independent verification scripts
```
