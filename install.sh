#!/usr/bin/env bash
# Installs the LaTeX side preview for Claude Code:
#   tool  -> ~/.claude/tools/latex-preview/   (server.py, viewer.html, vendor/ = PDF.js 3.11)
#   skill -> ~/.claude/skills/latex-preview/  (SKILL.md)
# It copies files and nothing else. Run it again to update.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
base="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
mkdir -p "$base/tools/latex-preview/vendor" "$base/skills/latex-preview"
cp "$here/tool/server.py" "$here/tool/viewer.html" "$base/tools/latex-preview/"
cp "$here/tool/vendor/"* "$base/tools/latex-preview/vendor/"
cp "$here/skill/SKILL.md" "$base/skills/latex-preview/SKILL.md"
echo "Installed:"
echo "  $base/tools/latex-preview/server.py"
echo "  $base/tools/latex-preview/viewer.html"
echo "  $base/tools/latex-preview/vendor/ (PDF.js 3.11)"
echo "  $base/skills/latex-preview/SKILL.md"
missing=0
for c in python3 latexmk synctex; do
  if command -v "$c" >/dev/null 2>&1 || [ -x "/Library/TeX/texbin/$c" ]; then
    echo "  found $c"
  else
    echo "  MISSING $c"; missing=1
  fi
done
if [ "$missing" = 1 ]; then
  echo "latexmk and synctex come with TeX Live (Linux) or MacTeX (macOS). Install it, then start the preview."
fi
echo "Start a new Claude Code session (or reload skills), open a LaTeX project and say: open up the preview"
