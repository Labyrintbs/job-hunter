"""Flag bullets whose last printed line holds only a few words (a small rewording would save a line).

    python .claude/skills/cv-project-block/scripts/short_last_lines.py cv1.pdf [cv2.pdf ...] [--max-words 3]

Reads each PDF with pdftotext (dalas env, see CLAUDE.md), groups the lines of every bullet and
prints the ones whose last line has at most --max-words words, with the page and the bullet start.
"""
import argparse
import os
import re
import subprocess

PDFTOTEXT = "/Users/tuboshu/opt/anaconda3/envs/dalas/bin/pdftotext"
ENV = {**os.environ, "DYLD_LIBRARY_PATH": "/Users/tuboshu/opt/anaconda3/envs/dalas/lib"}
BULLET = re.compile(r"^(\s*)[•·]\s+(.*)")


def pages(pdf):
    text = subprocess.run([PDFTOTEXT, "-layout", pdf, "-"], capture_output=True, text=True, env=ENV).stdout
    return text.split("\f")


def bullets(page):
    """(start text, last line) for every bullet of a page."""
    lines, out, i = page.splitlines(), [], 0
    while i < len(lines):
        m = BULLET.match(lines[i])
        if not m:
            i += 1
            continue
        indent, last, j = len(m.group(1)), m.group(2), i + 1
        # a link line leaves a blank line inside the bullet, so look past single blank lines
        while j < len(lines):
            k = j + 1 if not lines[j].strip() and j + 1 < len(lines) else j
            nxt = lines[k]
            if not nxt.strip() or BULLET.match(nxt) or len(nxt) - len(nxt.lstrip()) <= indent:
                break
            last, j = nxt.strip(), k + 1
        out.append((m.group(2)[:60], last))
        i = j
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdfs", nargs="+")
    ap.add_argument("--max-words", type=int, default=3)
    args = ap.parse_args()
    for pdf in args.pdfs:
        flagged = 0
        for n, page in enumerate(pages(pdf), 1):
            for start, last in bullets(page):
                words = len(last.split())
                if words <= args.max_words:
                    flagged += 1
                    print(f"{os.path.basename(os.path.dirname(pdf)) or pdf} p{n}: '{start}...' ends with {words} word(s): '{last}'")
        if not flagged:
            print(f"{pdf}: no bullet ends on a line of {args.max_words} words or fewer")


if __name__ == "__main__":
    main()
