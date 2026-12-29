# White paper

_Bypassing Cloudflare: The Layers of Bot Protection and Their Weaknesses_

| File                    | What it is                                                                  |
| ----------------------- | --------------------------------------------------------------------------- |
| `Cloudflare_Bypass.tex` | The source. Text, figures, tables and references are all in this one file.  |
| `Cloudflare_Bypass.pdf` | The built paper. It is committed, because the documentation site serves it. |

## Generate the PDF

Run these from the repository root.

### With Tectonic (recommended)

[Tectonic](https://tectonic-typesetting.github.io/) is a single program that downloads the
LaTeX packages it needs on the first run, so that run needs a network connection.

```sh
scoop install tectonic     # Windows
brew install tectonic      # macOS
```

```sh
tectonic whitepaper/Cloudflare_Bypass.tex
```

This replaces `whitepaper/Cloudflare_Bypass.pdf` and leaves no other files behind.

### With TeX Live or MiKTeX

The same source builds with pdfLaTeX. Send the output to `build/`, which git ignores, then copy
the PDF back:

```sh
latexmk -pdf -outdir=build/whitepaper whitepaper/Cloudflare_Bypass.tex
cp build/whitepaper/Cloudflare_Bypass.pdf whitepaper/
```

If you have Docker but no LaTeX, put this in front of the `latexmk` command:

```sh
docker run --rm -v "${PWD}:/work" -w /work texlive/texlive:latest-small
```

The two engines use slightly different fonts, so line breaks can differ. The committed PDF is
built with Tectonic.

## Change the paper

1. Edit `Cloudflare_Bypass.tex`.
2. Update `\revisiondate` near the top. If a claim is withdrawn, add it to "Changes in This Revision"
   at the end.
3. Build it, and look through the pages for text that runs out of its column.
4. Commit the `.tex` and the `.pdf` together.

Some things to keep in mind:

- **References** are the `\bibitem` entries at the end of the file. They are numbered in the order
  they are listed, so put a new one where it is first cited. There is no BibTeX or Biber step.
- **Measurements** in the evidence section come from the JSON files in
  [`livetest/`](../livetest/README.md). If those are recorded again, update the numbers in the
  paper. It does not give the dates of the measurements. The main experiment is the folder
  `name_control/`, with one file for each round, and this prints its figures without using the
  network: `uv run python livetest/name_control.py report`. For the page with known settings it
  is `uv run python livetest/own_site.py report`, and for the large test with its single changes
  `uv run python livetest/own_report.py`. The recommended procedure and its shares come from
  `uv run python livetest/procedure.py`, and the test of further pages from
  `uv run python livetest/depth.py report`.
- **Patterns, not counts.** The counts depend on the address. The paper reports what came back in
  every round, with the range, and gives each operator one vote however many sites it has. A count
  of cases or of sites is given with the number of operators behind it, and a difference that rests
  on a few operators is called an indication.
- **Fifteen layers in five groups.** A layer is one question that a platform asks about a request, and the
  layers of a group share a weakness. A product is not a layer. The library counts nineteen, and the
  table at the end of [`docs/layers.md`](../docs/layers.md) relates the two, so change it when a layer is
  added to either.
- **Nothing about this project.** The paper does not mention the library, its scripts or this repository,
  and neither do the comments in the `.tex`.
- **Tested or documented.** Only the Free plan was tested. What the paper says about the paid plans and
  about other platforms comes from their own pages, and it has to say so each time.
- **Claims about Cloudflare** go out of date quickly. Cite the vendor's own page and the month it
  was read.
- **Instructions** belong in the documentation, in [`docs/by-hand.md`](../docs/by-hand.md). The
  listings there should run as printed. Run them after changing one.

## Where the PDF is used

`hooks/site_assets.py` copies it into the documentation site, and the main README, `mkdocs.yml`,
`docs/layers.md` and `docs/by-hand.md` link to it there. Keep the file name, or change all five. A push to `main` that touches this
folder publishes the site again.
