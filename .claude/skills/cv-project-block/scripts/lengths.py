"""Compare the length of CV entries, and of a candidate project block, with their peers.

    python .claude/skills/cv-project-block/scripts/lengths.py [--candidate block.txt]

Covers the four masters (English and French, two-page and one-page). For each entry: description
and bullet words, the heading title length (a title over the limit runs into its dates), and for
French the ratio to the English entry (French usually runs longer; a ratio far above its peers
means the translation is too heavy). Candidate file: an optional line "DESC: ..." then one bullet
per line starting with "- ", checked against the English masters. Run from the repo root with the
jobhunter conda env (see CLAUDE.md).
"""
import argparse
import re

MASTERS = {
    "EN 2 pages": ("templates/cv_base.tex", "en"),
    "EN 1 page": ("templates/cv_base_1page.tex", "en"),
    "FR 2 pages": ("templates/cv_base_fr.tex", "fr"),
    "FR 1 page": ("templates/cv_base_1page_fr.tex", "fr"),
}
SECTIONS = {
    "experience": r"\\section\{(PROFESSIONAL EXPERIENCE|EXPÉRIENCE PROFESSIONNELLE)\}",
    "projects": r"\\section\{(PROJECTS[^}]*|PROJETS[^}]*)\}",
    "skills": r"\\section\{(SKILLS|COMPÉTENCES)\}",
}
TITLE_LIMIT = {"en": 58, "fr": 66}   # the Job Hunter titles (57 English) fit, a 65-character one did not
ENTRY = re.compile(r"\\(resumeSubheading|resumeProjectHeadingFourItemResearch)\s*")


def group(s, start):
    """Brace-balanced group starting at s[start] == '{'; returns (content, index after it)."""
    depth = 0
    for i in range(start, len(s)):
        depth += (s[i] == "{") - (s[i] == "}")
        if depth == 0:
            return s[start + 1:i], i + 1
    return s[start + 1:], len(s)


def clean(t):
    t = re.sub(r"\\href\{[^}]*\}\{([^}]*)\}", r"\1", t)
    t = t.replace("\\%", "%").replace("\\&", "&").replace("\\_", "_").replace("\\,", " ").replace("~", " ")
    t = re.sub(r"\\[a-zA-Z]+", "", t)
    return re.sub(r"[{}$]", "", t)


def count(t):
    return len(clean(t).split())


def entries(tex, kind):
    """(title, description words, [bullet words]) for the experience or the projects section."""
    tex = "\n".join(l for l in tex.splitlines() if not l.lstrip().startswith("%"))
    pos = {k: re.search(p, tex).start() for k, p in SECTIONS.items()}
    body = tex[pos["experience"]:pos["projects"]] if kind == "experience" else tex[pos["projects"]:pos["skills"]]
    marks = list(ENTRY.finditer(body))
    out = []
    for k, m in enumerate(marks):
        block = body[m.end(): marks[k + 1].start() if k + 1 < len(marks) else len(body)]
        i, args = 0, []
        for _ in range(4):
            i = block.find("{", i)
            g, i = group(block, i)
            args.append(g)
        rest = block[i:]
        d = re.search(r"\\projectdesc\{", rest)
        desc = group(rest, d.end() - 1)[0] if d else ""
        bullets = [group(rest, x.end() - 1)[0] for x in re.finditer(r"\\resumeItem\{", rest)]
        out.append((clean(args[0]).strip(), count(desc), [count(x) for x in bullets]))
    return out


def read_candidate(path):
    desc, bullets = 0, []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith("DESC:"):
            desc = count(line[5:])
        elif line.startswith("- "):
            bullets.append(count(line[2:]))
    return desc, bullets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidate")
    args = ap.parse_args()
    totals = {}
    for label, (path, lang) in MASTERS.items():
        tex = open(path, encoding="utf-8").read()
        print(f"\n=== master {label} ({path})")
        print(f"{'entry':46} {'title':>5} {'desc':>4} {'bullets':>7}  words per bullet / total")
        rows = []
        for kind in ("experience", "projects"):
            for title, desc, bl in entries(tex, kind):
                rows.append((kind, title, desc, bl))
                total = desc + sum(bl)
                flag = " TITLE TOO LONG" if kind == "projects" and len(title) > TITLE_LIMIT[lang] else ""
                print(f"{kind[:3]} {title[:42]:42} {len(title):5d} {desc:4d} {len(bl):7d}  {bl} / {total}{flag}")
        totals[label] = [d + sum(b) for _, _, d, b in rows]
        if args.candidate and lang == "en":
            desc, bl = read_candidate(args.candidate)
            if "1 page" in label:
                desc, bl = 0, bl[:1]
            total = desc + sum(bl)
            heaviest = max(d + sum(b) for k, _, d, b in rows if k == "experience")
            longest = max(max(b, default=0) for k, _, _, b in rows if k == "projects")
            print(f"--> candidate: desc {desc}, bullets {bl}, total {total}")
            print(f"    heaviest experience: {heaviest}  ->  {'OK' if total < heaviest else 'TOO HEAVY'}")
            print(f"    longest peer project bullet: {longest}  ->  {'OK' if max(bl, default=0) <= longest else 'bullet too long'}")
    for en, fr in (("EN 2 pages", "FR 2 pages"), ("EN 1 page", "FR 1 page")):
        if len(totals[en]) == len(totals[fr]):
            ratios = [f"{b / a:.2f}" if a else "-" for a, b in zip(totals[en], totals[fr])]
            print(f"\nFR/EN word ratio per entry, {fr} (same entry order): {ratios}")


if __name__ == "__main__":
    main()
