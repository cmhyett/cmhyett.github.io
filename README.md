# cmhyett.github.io

Source for [cmhyett.github.io](https://cmhyett.github.io) and the CV PDF at
[cmhyett.github.io/cv.pdf](https://cmhyett.github.io/cv.pdf). Both are built
from the same data, so a fact is written down once.

## Where things live

| Path | What |
| --- | --- |
| `data/profile.yml` | Name, description, contact, links, homepage summary |
| `data/cv.yml` | Education, research, positions, awards, service, teaching, skills, languages |
| `data/talks.yml` | Talks and conference abstracts |
| `data/publications.bib` | Papers and preprints, one bib for everything |
| `data/checks.yml` | Settings for the data checks |
| `content/*.md` | Long-form pages such as the GSoC write-up (Markdown with front matter) |
| `templates/site/` | Jinja2 templates for the HTML pages |
| `templates/cv/cv.tex` | Jinja2 template for the LaTeX CV (moderncv) |
| `static/`, `images/` | Copied into the site as they are |
| `build.py` | Checks the data, renders the site and `cv.tex`, runs `latexmk` |

## Build

```sh
pip install -r requirements.txt
python build.py            # site in _build/site/, PDF at _build/site/cv.pdf
python build.py --no-pdf   # skip LaTeX
python build.py --check    # checks only
python -m http.server -d _build/site   # preview at http://localhost:8000
```

The PDF needs TeX Live with `latexmk`, `moderncv` and `fontawesome5`
(on Debian or Ubuntu: `texlive-latex-extra texlive-fonts-extra latexmk lmodern`).

## Checks

The build stops if any of these fail:

- a publication with no `doi`, `eprint` or `url`
- "expected", "to appear", "in preparation" and the like next to a year that has passed
- an `end: present` entry with no `confirmed:` date, or one confirmed more than a year ago
- a co-author spelled two ways across the bib and talks (unless listed in `data/checks.yml`)
- dates that don't parse, end before they start, or sit in the future
- unknown bib keywords or status values, repeated talk ids

## Deploy

`.github/workflows/deploy.yml` runs `build.py` on every push and pull request,
and deploys `_build/site/` to GitHub Pages on pushes to `main`. Pages' source
must be set to **GitHub Actions** (Settings → Pages → Build and deployment).
Nothing under `_build/` is committed.
