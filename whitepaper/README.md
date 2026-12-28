# White paper

_A Layered Model of Modern Web Bot Protection and the Structural Limits of Its Circumvention_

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
  paper. It does not give the dates of the measurements. The main experiment is
  `header_control.json`, and this prints its figures without using the network:
  `uv run python livetest/header_control.py --report`
- **There are two runs of it.** The paper reports the second and compares it with the first,
  which is `header_control_first.json`. Put that path after `--report` to print its figures. The
  paper counts one site there differently: it sent the Python connection with browser headers a
  compressed challenge page, which the script took for content.
- **Claims about Cloudflare** go out of date quickly. Cite the vendor's own page and the month it
  was read.
- **Code listings** should run as printed. Run them after changing one.

## Where the PDF is used

`hooks/site_assets.py` copies it into the documentation site, and the main README and `mkdocs.yml`
link to it there. Keep the file name, or change all three. A push to `main` that touches this
folder publishes the site again.
