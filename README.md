# A Treatise on Probability — Quarto edition

John Maynard Keynes, *A Treatise on Probability* (Macmillan, 1921), as a Quarto book.

## Build

```bash
quarto render          # HTML book in _book/
quarto preview         # live preview
```

## Files

- `index.qmd` — landing page (title page and notes on this edition); written by hand.
- `preface.qmd`, `ch01.qmd` … `ch33.qmd`, `notes-part3.qmd`, `bibliography.qmd`, `subject-index.qmd` — **generated** by `tools/convert.py`.
- `_quarto.yml`, `styles.css`, `mathjax-config.html` — book configuration; written by hand.
- `images/` — the Chapter III diagram and the Macmillan device (converted from the PG PDFs).

## Regenerating the chapters

The chapter files were produced from the Project Gutenberg LaTeX source (eBook #32625):

```bash
python3 tools/convert.py /path/to/32625-t.tex .
```

This **overwrites** every generated `.qmd` file listed above, so hand edits to those files will be lost if you re-run it. Pass a third argument (a directory) to dump the intermediate per-chapter LaTeX for debugging.

What the converter does:

- Rewrites the Distributed Proofreaders macros (`\DPtypo`, `\Chapref`, `\Paragraph`, `DPalign*`/`DPgather*`, …) into plain LaTeX, splits the book by chapter, and runs pandoc on each piece.
- Marks the start of every 1921 page with a span such as `[39]{#pg39 .pagenum}`.
- Gives each of Keynes's numbered sections an anchor (`#s20`) and links his "§ n" cross-references to them.
- Rebuilds the subject index from the transcribers' `\index{}` entries, with page numbers linking to the page markers.
