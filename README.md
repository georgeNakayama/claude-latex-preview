# LaTeX side preview for Claude Code

An Overleaf-style preview that sits beside your chat with Claude. It compiles your LaTeX on every change and
shows the real PDF. You select text, or draw a box over a plot, an equation or a table, write what should
change, and press **Send to Claude**. Claude gets your comment together with the matching source line and a
picture of the marked area, edits the `.tex`, and replies under your comment.

- Works with any LaTeX project: papers, theses, CVs, Beamer slides.
- Several documents at once (a paper and its supplement), one tab each.
- LaTeX errors are shown with file and line while the last good PDF stays on screen.
- One Python file and one HTML file. Standard library only. The server listens on your own machine only.

## Install with one prompt

Paste this into Claude Code (the Code tab of the Claude desktop app works best, because the PDF then opens in
the side pane):

```
Install the LaTeX side preview from https://github.com/weiweiwu007/claude-latex-preview: clone it, read install.sh, run it, then open the preview for the LaTeX document in this folder.
```

After that, in any LaTeX project, just say **"open up the preview"**.

## Install by hand

```bash
git clone https://github.com/weiweiwu007/claude-latex-preview.git
```

```bash
bash claude-latex-preview/install.sh
```

The script copies two things into `~/.claude` and does nothing else:

| What | Where |
|---|---|
| The tool (`server.py`, `viewer.html`, and PDF.js in `vendor/`) | `~/.claude/tools/latex-preview/` |
| The skill that tells Claude how to use it | `~/.claude/skills/latex-preview/SKILL.md` |

Run it again to update. To remove the preview, delete those two folders.

## What you need

- Claude Code. In the desktop app the preview opens in the side Browser pane; in a terminal or an IDE Claude
  starts the server and you open `http://localhost:8931` in your browser.
- Python 3.
- `latexmk` and `synctex`. Both come with [MacTeX](https://tug.org/mactex/) on macOS and with TeX Live on Linux.
- macOS or Linux. Windows has not been tried.

## How to use it

1. Open your LaTeX project in Claude Code and say "open up the preview".
2. Read the PDF. To ask for a change:
   - **Text:** select it and press the **Comment** button that appears.
   - **Anything else** (a figure, an equation, a table, empty space): switch to **Box**, or hold Option, and drag.
3. Press **Send to Claude**. Claude makes the changes; the PDF refreshes by itself.

Optional: to make Claude use the preview every time you touch LaTeX, add a line such as
"Whenever we write or edit LaTeX, use the `latex-preview` skill before the first edit" to `~/.claude/CLAUDE.md`.

## Try it without your own document

```bash
python3 ~/.claude/tools/latex-preview/server.py serve --root claude-latex-preview/example --main sample.tex
```

Then open `http://localhost:8931`.

## Where things are stored

Everything the preview writes for a project goes into `<project>/.latex-preview/` (build files, your comments,
pictures of the marked areas). Add `.latex-preview/` to your `.gitignore`. By default the compiled PDF is also
copied next to the `.tex` file; pass `--no-copy` to turn that off.

## Commands

```
server.py serve  --root <project> --main <file.tex> [more.tex ...] [--port 8931] [--engine xelatex|lualatex|pdflatex] [--no-copy]
server.py status --root <project>
server.py inbox  --root <project> [--all]
server.py done <id> --root <project> --reply "what changed"
```

## License

MIT. The copy of [PDF.js](https://mozilla.github.io/pdf.js/) 3.11.174 in `tool/vendor/` is Mozilla's, under the Apache 2.0
license (`tool/vendor/LICENSE-pdfjs.txt`).
