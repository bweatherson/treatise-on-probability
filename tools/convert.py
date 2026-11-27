#!/usr/bin/env python3
"""Convert the Project Gutenberg LaTeX of Keynes's *A Treatise on Probability*
(PG #32625) into a Quarto book.

Usage:  python3 tools/convert.py /path/to/32625-t.tex  OUTPUT_DIR

Pipeline
  1. Pull out the body (Preface .. end of Bibliography).
  2. Turn folio comments into page tokens, strip comments and \\iffalse blocks.
  3. Harvest \\index entries (with the original 1921 page they sit on).
  4. Rewrite the Distributed Proofreaders macros into plain LaTeX that pandoc
     understands; DPalign*/DPgather* become ordinary AMS/array environments.
  5. Split into one chunk per chapter (macro-free now, so chunks stand alone).
  6. Run pandoc (latex -> json) on each chunk, post-process the AST, then
     pandoc (json -> markdown) and write a .qmd file.
  7. Build the subject index, the bibliography, and _quarto.yml.

Placeholder tokens (plain text that survives pandoc's LaTeX reader):
  ZZPAGE<folio>ZZ   original page break       -> [39]{#pg39 .pagenum}
  ZZPARA<n>ZZ       Keynes's numbered section -> [**3.**]{#s3 .paranum}
  ZZLABEL<key>ZZ    cross-reference target    -> []{#ref-key}
  ZZFNMARK<k>ZZ     \\footnotemark             -> footnote k
  ZZFNHOLD<k>ZZ     holder for \\footnotetext  (removed after use)
  ZZHRULEZZ         decorative rule           -> horizontal rule
"""

import json
import re
import subprocess
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

SENT = '\x00'  # sentinel for removed commands (whole-line cleanup)


# --------------------------------------------------------------------------
# Small LaTeX parsing helpers
# --------------------------------------------------------------------------

def match_brace(s, i):
    """s[i] == '{'. Return index just past the matching '}'."""
    depth = 0
    j, n = i, len(s)
    while j < n:
        c = s[j]
        if c == '\\':
            j += 2
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    raise ValueError(f'unbalanced brace at {i}: {s[i:i+120]!r}')


def match_bracket(s, i):
    """s[i] == '['. Return index just past the matching ']' (brace aware)."""
    db = dq = 0
    j, n = i, len(s)
    while j < n:
        c = s[j]
        if c == '\\':
            j += 2
            continue
        if c == '{':
            db += 1
        elif c == '}':
            db -= 1
        elif c == '[' and db == 0:
            dq += 1
        elif c == ']' and db == 0:
            dq -= 1
            if dq == 0:
                return j + 1
        j += 1
    raise ValueError(f'unbalanced bracket at {i}: {s[i:i+120]!r}')


def skip_sp(s, i):
    """Skip spaces and at most one newline (TeX argument scanning)."""
    nl = 0
    while i < len(s) and s[i] in ' \t\n':
        if s[i] == '\n':
            nl += 1
            if nl > 1:
                break
        i += 1
    return i


def replace_cmd(s, name, nopt, nreq, fn):
    """Replace every \\name[opt]..{req}.. using fn(opts, args) -> str."""
    pat = re.compile(r'\\' + re.escape(name) + (r'(?![A-Za-z])' if name[-1].isalpha() else ''))
    out, pos = [], 0
    while True:
        m = pat.search(s, pos)
        if not m:
            break
        out.append(s[pos:m.start()])
        j = m.end()
        opts = []
        for _ in range(nopt):
            k = skip_sp(s, j)
            if k < len(s) and s[k] == '[':
                e = match_bracket(s, k)
                opts.append(s[k + 1:e - 1])
                j = e
            else:
                opts.append(None)
        args = []
        for _ in range(nreq):
            k = skip_sp(s, j)
            if s[k] == '{':
                e = match_brace(s, k)
                args.append(s[k + 1:e - 1])
                j = e
            elif s[k] == '\\':
                mm = re.match(r'\\([A-Za-z]+|.)', s[k:])
                args.append(mm.group(0))
                j = k + mm.end()
            else:
                args.append(s[k])
                j = k + 1
        out.append(fn(opts, args))
        pos = j
    out.append(s[pos:])
    return ''.join(out)


def drop_cmd(s, name, nopt=0, nreq=0):
    return replace_cmd(s, name, nopt, nreq, lambda o, a: SENT)


ROMAN_VALUES = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100}


def roman_to_int(r):
    total, prev = 0, 0
    for ch in reversed(r.upper()):
        v = ROMAN_VALUES[ch]
        total += -v if v < prev else v
        prev = max(prev, v)
    return total


def chap_file(roman):
    return f'ch{roman_to_int(roman):02d}.qmd'


# --------------------------------------------------------------------------
# Stage 1-2: extract body, page tokens, comments
# --------------------------------------------------------------------------

def extract_body(src):
    lines = src.split('\n')
    start = lines.index('\\Preface')
    stop = next(i for i, l in enumerate(lines) if l.startswith('\\pdfbookmark[0]{Index}{Index}'))
    # back up over \cleardoublepage / \phantomsection
    while lines[stop - 1].strip() in ('\\cleardoublepage', '\\phantomsection', ''):
        stop -= 1
    return '\n'.join(lines[start:stop]) + '\n'


def strip_comments(s):
    out = []
    joined = False
    comment = re.compile(r'(?<!\\)%')
    for line in s.split('\n'):
        if joined:
            line = line.lstrip(' \t')
        # find an unescaped % (ignoring \\%)
        m = None
        for mm in comment.finditer(line):
            # count preceding backslashes
            k, bs = mm.start() - 1, 0
            while k >= 0 and line[k] == '\\':
                bs += 1
                k -= 1
            if bs % 2 == 0:
                m = mm
                break
        if m:
            content = line[:m.start()]
            if content.strip() == '':
                content = ''
            elif re.search(r'\\[A-Za-z]+$', content):
                content += ' '   # keep the control word from fusing with the next line
            out.append(content)
            joined = True
        else:
            if line.strip() == '' and out and not out[-1].endswith('\n') and joined:
                out.append('\n\n')
            else:
                out.append(line + '\n')
            joined = False
    return ''.join(out)


def clean_sentinels(s):
    s = re.sub(r'(?m)^[ \t]*(?:' + SENT + r'[ \t]*)+\n', '', s)
    return s.replace(SENT, '')


# --------------------------------------------------------------------------
# Stage 3: index harvesting
# --------------------------------------------------------------------------

def harvest_index(s):
    entries = []
    out, pos = [], 0
    folio = None
    pat = re.compile(r'ZZPAGE([0-9a-z]+?)ZZ|\\index(?![A-Za-z])')
    while True:
        m = pat.search(s, pos)
        if not m:
            break
        if m.group(1):
            folio = m.group(1)
            out.append(s[pos:m.end()])
            pos = m.end()
            continue
        out.append(s[pos:m.start()])
        k = skip_sp(s, m.end())
        e = match_brace(s, k)
        entries.append((s[k + 1:e - 1], folio))
        out.append(SENT)
        pos = e
    out.append(s[pos:])
    return ''.join(out), entries


# --------------------------------------------------------------------------
# Stage 4: macro rewriting
# --------------------------------------------------------------------------

GREEK = {
    ">epagwg'h": 'ἐπαγωγή',
    "<ws `ep`i t`o pol'u": 'ὡς ἐπὶ τὸ πολύ',
}


def text_cleanup_for_label(t):
    """Clean the text of an \\lintertext / \\rintertext label for \\text{}."""
    t = t.replace('\\indent', '').replace('\\centering', '')
    t = replace_cmd(t, 'rlap', 0, 1, lambda o, a: a[0])
    t = replace_cmd(t, 'llap', 0, 1, lambda o, a: a[0])
    t = clean_sentinels(t)
    return t.strip()


LINT = re.compile(r'\\lintertext(?![A-Za-z])')
RINT = re.compile(r'\\rintertext(?![A-Za-z])')
ROWSEP = re.compile(r'\\\\\*?(?:\[\s*-?[\d.]+\s*(?:pt|ex|em|mm)\s*\])?')
INTER = re.compile(r'\\(?:short)?intertext(?![A-Za-z])')


def pull_cmd(row, rx):
    """Remove a top-level \\cmd{...} from row; return (row, arg or None)."""
    m = rx.search(row)
    if not m:
        return row, None
    k = skip_sp(row, m.end())
    e = match_brace(row, k)
    return row[:m.start()] + row[e:], row[k + 1:e - 1]


def parse_math_rows(body):
    """Split an alignment body into items: ('row', text) or ('inter', text)."""
    items, cur = [], []
    depth = env = 0
    j, n = 0, len(body)
    while j < n:
        c = body[j]
        if c == '\\':
            if body.startswith('\\begin{', j):
                env += 1
            elif body.startswith('\\end{', j):
                env -= 1
            elif depth == 0 and env == 0:
                m = ROWSEP.match(body, j)
                if m:
                    items.append(('row', ''.join(cur)))
                    cur = []
                    j = m.end()
                    continue
                m = INTER.match(body, j)
                if m:
                    items.append(('row', ''.join(cur)))
                    cur = []
                    k = skip_sp(body, m.end())
                    e = match_brace(body, k)
                    items.append(('inter', body[k + 1:e - 1]))
                    j = e
                    continue
            cur.append(body[j:j + 2])
            j += 2
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
        cur.append(c)
        j += 1
    items.append(('row', ''.join(cur)))
    return [(k, v) for k, v in items if k == 'inter' or v.strip()]


def split_amp(row):
    """Split an alignment row at top-level '&'."""
    cells, cur = [], []
    depth = env = 0
    j = 0
    while j < len(row):
        c = row[j]
        if c == '\\':
            if row.startswith('\\begin{', j):
                env += 1
            elif row.startswith('\\end{', j):
                env -= 1
            cur.append(row[j:j + 2])
            j += 2
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
        elif c == '&' and depth == 0 and env == 0:
            cells.append(''.join(cur))
            cur = []
            j += 1
            continue
        cur.append(c)
        j += 1
    cells.append(''.join(cur))
    return cells


def convert_dp_env(kind, body):
    """kind: 'gather' or 'align'. Return LaTeX for the replacement."""
    items = parse_math_rows(body)
    blocks = []  # list of ('math', rows) or ('text', str)
    for k, v in items:
        if k == 'inter':
            blocks.append(('text', v))
        else:
            row = v
            row, lint = pull_cmd(row, LINT)
            row, rint = pull_cmd(row, RINT)
            if not blocks or blocks[-1][0] != 'math':
                blocks.append(('math', []))
            blocks[-1][1].append((lint, row.strip(), rint))
    out = []
    for btype, content in blocks:
        if btype == 'text':
            t = content.replace('\\indent', '').replace('\\centering', '').strip()
            out.append('\n\n' + t + '\n\n')
            continue
        rows = content
        has_l = any(r[0] for r in rows)
        has_r = any(r[2] for r in rows)
        if not has_l and not has_r:
            env = 'gather*' if kind == 'gather' else 'align*'
            if kind == 'gather' and len(rows) == 1:
                out.append('\n\\[\n' + rows[0][1] + '\n\\]\n')
            else:
                out.append('\n\\begin{%s}\n%s\n\\end{%s}\n' % (
                    env, ' \\\\\n'.join(r[1] for r in rows), env))
            continue
        # array with label columns
        if kind == 'gather':
            cells = [[r[1]] for r in rows]
            body_spec = 'c'
            ncols = 1
        else:
            cells = [split_amp(r[1]) for r in rows]
            ncols = max(len(c) for c in cells)
            specs = []
            for i in range(ncols):
                specs.append('r' if i % 2 == 0 else 'l')
            body_spec = ''
            for i, sp in enumerate(specs):
                if i > 0:
                    body_spec += '@{}' if i % 2 == 1 else '@{\\qquad}'
                body_spec += sp
        spec = ('l@{\\qquad}' if has_l else '') + body_spec + ('@{\\qquad}l' if has_r else '')
        lines = []
        for (lint, _, rint), cs in zip(rows, cells):
            cs = cs + [''] * (ncols - len(cs))
            row = []
            if has_l:
                row.append('\\text{%s}' % text_cleanup_for_label(lint) if lint else '')
            for i, c in enumerate(cs):
                c = c.strip()
                if kind == 'align' and i % 2 == 1:
                    row.append('\\displaystyle{}' + c)
                else:
                    row.append('\\displaystyle ' + c if c else '')
            if has_r:
                row.append('\\text{%s}' % text_cleanup_for_label(rint) if rint else '')
            lines.append(' & '.join(row))
        out.append('\n\\[\n\\begin{array}{%s}\n%s\n\\end{array}\n\\]\n' % (spec, ' \\\\\n'.join(lines)))
    return ''.join(out)


def convert_dp_envs(s):
    pat = re.compile(r'\\begin\{DP(gather|align)\*\}(\[[a-z]\])?')
    out, pos = [], 0
    while True:
        m = pat.search(s, pos)
        if not m:
            break
        kind = m.group(1)
        end_tag = '\\end{DP%s*}' % kind
        e = s.index(end_tag, m.end())
        out.append(s[pos:m.start()])
        out.append(convert_dp_env(kind, s[m.end():e]))
        pos = e + len(end_tag)
    out.append(s[pos:])
    return ''.join(out)


def split_native_intertext(s):
    """align*/gather*/alignat* containing \\intertext -> several displays."""
    pat = re.compile(r'\\begin\{(align\*|gather\*|alignat\*|aligned)\}(\{\d+\})?')
    out, pos = [], 0
    while True:
        m = pat.search(s, pos)
        if not m:
            break
        env = m.group(1)
        end_tag = '\\end{%s}' % env
        e = s.index(end_tag, m.end())
        body = s[m.end():e]
        if '\\intertext' not in body or env == 'aligned':
            out.append(s[pos:e + len(end_tag)])
            pos = e + len(end_tag)
            continue
        items = parse_math_rows(body)
        out.append(s[pos:m.start()])
        rows = []

        def flush():
            if rows:
                out.append('\n\\begin{%s}%s\n%s\n\\end{%s}\n' % (
                    env, m.group(2) or '', ' \\\\\n'.join(rows), env))
                rows.clear()
        for k, v in items:
            if k == 'inter':
                flush()
                out.append('\n\n' + v.replace('\\indent', '').replace('\\centering', '').strip() + '\n\n')
            else:
                rows.append(v.strip())
        flush()
        pos = e + len(end_tag)
    out.append(s[pos:])
    return ''.join(out)


def bracket_text(t):
    return '{[}' + t + '{]}'


def rewrite_macros(s):
    # editorial corrections
    s = replace_cmd(s, 'DPtypo', 0, 2, lambda o, a: a[1])
    s = replace_cmd(s, 'DPchg', 0, 2, lambda o, a: a[1])
    s = replace_cmd(s, 'DPnote', 0, 1, lambda o, a: SENT)

    # layout / pdf-only commands
    for name, no, nr in [('pdfbookmark', 1, 2), ('fancyhead', 1, 1), ('pagestyle', 0, 1),
                         ('thispagestyle', 0, 1), ('settowidth', 0, 2), ('setlength', 0, 2),
                         ('hspace*', 0, 1), ('hspace', 0, 1), ('vspace*', 0, 1), ('vspace', 0, 1),
                         ('addtocontents', 0, 2), ('fancyhf', 0, 0)]:
        if name.endswith('*'):
            s = s.replace('\\' + name, '\\' + name[:-1])  # treat starred same
            name = name[:-1]
        s = drop_cmd(s, name, no, nr)
    for name in ['phantomsection', 'cleardoublepage', 'clearpage', 'newpage', 'mainmatter',
                 'frontmatter', 'stretchyspace', 'tableofcontents', 'bigskip', 'medskip',
                 'smallskip', 'vfill', 'null', 'normalsize', 'footnotesize', 'small',
                 'scriptsize', 'raggedright', 'SetPageNumbers', 'noindent']:
        s = drop_cmd(s, name)
    s = re.sub(r'\\indent(?![A-Za-z])', '', s)
    s = re.sub(r'\\hfill(?![A-Za-z])', r'\\quad ', s)

    # semantic macros
    s = replace_cmd(s, 'First', 0, 1, lambda o, a: '\\textsc{%s}' % a[0])
    for name, rep in [('ie', '\\textit{i.e.}'), ('Ie', '\\textit{I.e.}'),
                      ('eg', '\\textit{e.g.}'), ('Eg', '\\textit{E.g.}'),
                      ('Primo', '1\\textsuperscript{o}'), ('Secundo', '2\\textsuperscript{o}'),
                      ('Tertio', '3\\textsuperscript{o}'),
                      ('ordth', '\\textsuperscript{\\textit{th}}')]:
        s = re.sub(r'\\' + name + r'(?![A-Za-z])\s?', lambda m, rep=rep: rep + (' ' if m.group(0).endswith(' ') else ''), s)
    s = replace_cmd(s, 'Ord', 0, 1, lambda o, a: a[0] + '\\textsuperscript{o}')
    s = s.replace('\\@', '')
    s = re.sub(r'\\Sum(?![A-Za-z])', r'\\sum', s)
    s = re.sub(r'\\Prod(?![A-Za-z])', r'\\prod', s)
    s = replace_cmd(s, 'PadTo', 1, 2, lambda o, a: a[1])
    s = replace_cmd(s, 'PadTxt', 1, 2, lambda o, a: a[1])
    s = re.sub(r'\\Z(?![A-Za-z])', r'\\phantom{0}', s)
    s = replace_cmd(s, 'textgreek', 0, 1, lambda o, a: GREEK[a[0]])
    s = replace_cmd(s, 'oldstylenums', 0, 1, lambda o, a: a[0])
    s = s.replace('§\\;', '§~')

    # numbered sections
    s = replace_cmd(s, 'Paragraph', 0, 1,
                    lambda o, a: 'ZZPARA%sZZ' % a[0].strip().rstrip('.'))
    s = replace_cmd(s, 'Section', 0, 1,
                    lambda o, a: '\\section*{%s}' % a[0].strip().title())
    s = replace_cmd(s, 'Appendix', 0, 1,
                    lambda o, a: '\\section*{Appendix: %s}' % smart_title(a[0]))

    # cross references
    s = replace_cmd(s, 'Chapref', 1, 1, chapref)
    s = replace_cmd(s, 'Partref', 1, 1,
                    lambda o, a: ((o[0] if o[0] is not None else 'Part') + '~' + a[0]).lstrip('~'))
    s = replace_cmd(s, 'Pagelabel', 0, 1, lambda o, a: 'ZZLABEL%sZZ' % a[0].replace(':', '-'))
    s = replace_cmd(s, 'Bibref', 1, 0,
                    lambda o, a: '\\href{bibliography.qmd}{%s}' % (o[0] or 'Bibliography'))

    # environments
    s = s.replace('\\begin{Quote}', '\\begin{epigraph}').replace('\\end{Quote}', '\\end{epigraph}')
    s = convert_subpars(s)
    s = re.sub(r'\\begin\{center\}\s*\\rule\{[^}]*\}\{[^}]*\}\s*\\end\{center\}', '\n\nZZHRULEZZ\n\n', s)
    return s


def smart_title(t):
    small = {'of', 'on', 'the', 'and', 'a', 'an', 'in', 'to', 'for', 'with', 'by', 'or'}
    words = t.strip().lower().split()
    return ' '.join(w if (i > 0 and w in small) else w.capitalize() for i, w in enumerate(words))


def chapref(o, a):
    label = o[0] if o[0] is not None else 'Chapter'
    text = (label + '~' + a[0]) if label else a[0]
    return '\\href{%s}{%s}' % (chap_file(a[0]), text)


def convert_subpars(s):
    pat = re.compile(r'\\begin\{Subpars\}(.*?)\\end\{Subpars\}', re.S)

    def fix(m):
        body = m.group(1)
        body = replace_cmd(body, 'item', 1, 0, lambda o, a: '\n\n' + (o[0] or '') + '~')
        return '\\begin{subpars}\n' + body.strip() + '\n\\end{subpars}'
    return pat.sub(fix, s)


def convert_footnotemarks(s):
    """Pair each bare \\footnotemark with the next \\footnotetext."""
    notes = []
    marks = []

    def mark(o, a):
        if o[0] is not None:
            return '\\footnotemark[%s]' % o[0]  # handled manually
        k = len(marks)
        marks.append(k)
        return 'ZZFNMARK%dZZ' % k

    s = replace_cmd(s, 'footnotemark', 1, 0, mark)

    def text(o, a):
        notes.append(a[0])
        return SENT
    s = replace_cmd(s, 'footnotetext', 0, 1, text)
    assert len(notes) == len(marks), (len(notes), len(marks))
    return s, notes


# --------------------------------------------------------------------------
# Stage 5: special one-off fixes on the raw body (before generic rewriting)
# --------------------------------------------------------------------------

def special_fixes(s):
    # Preface signature block
    s = re.sub(r'\\hfill J\. M\. KEYNES\.\{\\qquad\}.*?\\end\{minipage\}\s*\\normalsize',
               r'\\begin{flushright}\nJ. M. KEYNES.\n\\end{flushright}\n\n'
               r"\\textsc{King's College, Cambridge}, \\textit{May} 1, 1920.\n",
               s, flags=re.S)
    # repeated footnote (same note as the previous \footnote on the page)
    s = s.replace('\\footnotemark[1]',
                  '\\footnote{These symbols were first employed by Leibnitz. See p.~155 below.}')
    # wrapped diagram (Chapter III): move it out of the paragraph
    s = re.sub(r'\\begin\{wrapfigure\}\{r\}\{2\.5in\}\s*\\includegraphics\[width=2\.5in\]\{\./images/050\.pdf\}\s*\\end\{wrapfigure\}\s*',
               '', s)
    s = s.replace('represented by~$OAI$.\n',
                  'represented by~$OAI$.\n\n\\begin{center}\n'
                  '\\includegraphics[width=2.5in]{images/diagram-p39.svg}\n\\end{center}\n', 1)
    # Lucretius at the end of Chapter XXXIII (set in a right-aligned minipage)
    s = re.sub(r'\\begin\{center\}\s*\\settowidth\{\\TmpLen\}\{materiem.*?\\end\{center\}',
               lambda m: '\\begin{quote}\nfateare necessest\\\\\nmateriem quoque \\textit{finitis} '
                         'differre figuris.\n\\end{quote}', s, count=1, flags=re.S)
    # sideways table (Chapter XXXII)
    s = s.replace('\\begin{sidewaystable}[hp]', '\\begin{center}')
    s = s.replace('\\end{sidewaystable}', '\\end{center}')
    s = s.replace('\\label{table:1}', ' ZZLABELtable1ZZ')
    s = s.replace('\\hyperref[table:1]{table}', '\\href{\\#ref-table1}{table}')
    s = s.replace('\\hyperref[note:ii]{Note~(ii.)}', '\\href{notes-part3.qmd\\#note-ii}{Note~(ii.)}')
    return s


# --------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------

def mark_structure(s):
    """Replace structural commands with \\x01 split markers."""
    def part(o, a):
        return '\x01PART\x02%s\x02%s\x01' % (a[0], ' '.join(a[1].split()))

    def chapter(o, a):
        return '\x01CHAPTER\x02%s\x02%s\x01' % (a[0], ' '.join(a[1].split()))

    def notes(o, a):
        return ('\x01NOTES\x02%s\x02%s\x01\\section*{(%s.) %s}\\label{note-%s}\n\n'
                % (a[0], a[1], a[0], ' '.join(a[2].split()), a[0]))

    s = replace_cmd(s, 'Part', 1, 2, part)
    s = replace_cmd(s, 'Chapter', 0, 2, chapter)
    s = replace_cmd(s, 'Notes', 0, 3, notes)
    s = replace_cmd(s, 'NoteSec', 0, 2,
                    lambda o, a: '\\section*{(%s.) %s}\\label{note-%s}' % (a[0], ' '.join(a[1].split()), a[0]))
    s = replace_cmd(s, 'Bibliography', 0, 0, lambda o, a: '\x01BIBLIOGRAPHY\x01')
    s = replace_cmd(s, 'Preface', 0, 0, lambda o, a: '\x01PREFACE\x01')
    return s


TRAIL = re.compile(r'(?:\s|ZZPAGE[0-9a-z]+?ZZ)+\Z')


def split_chunks(s):
    parts = s.split('\x01')
    chunks = []
    current_part = None
    pending_prefix = ''
    i = 1
    # parts[0] is whatever precedes \Preface (empty)
    while i < len(parts):
        marker = parts[i]
        content = parts[i + 1] if i + 1 < len(parts) else ''
        i += 2
        fields = marker.split('\x02')
        kind = fields[0]
        content = pending_prefix + content
        pending_prefix = ''
        # move trailing page tokens to the next chunk
        m = TRAIL.search(content)
        if m and i < len(parts):
            pending_prefix = m.group(0)
            content = content[:m.start()] + '\n'
        if kind == 'PART':
            current_part = (fields[1], fields[2])
            pending_prefix = content + pending_prefix
            continue
        if kind == 'PREFACE':
            chunks.append(dict(file='preface.qmd', title='Preface', part=None, kind='preface', tex=content))
        elif kind == 'CHAPTER':
            chunks.append(dict(file=chap_file(fields[1]), roman=fields[1],
                               title='Chapter %s: %s' % (fields[1], fields[2]),
                               part=current_part, kind='chapter', tex=content))
        elif kind == 'NOTES':
            chunks.append(dict(file='notes-part3.qmd', title=fields[2], part=current_part,
                               kind='notes', tex=content))
        elif kind == 'BIBLIOGRAPHY':
            chunks.append(dict(file='bibliography.qmd', title='Bibliography', part=None,
                               kind='bibliography', tex=content))
    return chunks


# --------------------------------------------------------------------------
# Bibliography
# --------------------------------------------------------------------------

def convert_biblio(tex):
    # the list is interrupted once (\\end{Biblio} ... \\begin{Biblio}) at a page break
    tex = re.sub(r'\\end\{Biblio\}(\s*(?:ZZPAGE[0-9a-z]+?ZZ)?\s*)\\begin\{Biblio\}', r'\1', tex)
    tex = tex.replace('\\begin{Biblio}', '').replace('\\end{Biblio}', '\n\\end{biblio}\n')
    first = [True]

    def sect(o, a):
        pre = '' if first[0] else '\n\\end{biblio}\n'
        first[0] = False
        return pre + '\n\\section*{%s}\n\\begin{biblio}\n' % a[0]
    tex = replace_cmd(tex, 'Bibsect', 1, 1, sect)

    def item(o, a):
        lab = o[0] or ''
        if lab.strip() == '\\bysame':
            return '\n\n———'
        return '\n\n\\textsc{%s}' % lab.strip()
    tex = replace_cmd(tex, 'BibItem', 1, 0, item)
    tex = replace_cmd(tex, 'Bibnote', 1, 0,
                      lambda o, a: '\n\n\\begin{bibnote}\n%s\n\\end{bibnote}\n\n' % bracket_text(o[0] or ''))
    return tex


# --------------------------------------------------------------------------
# Pandoc AST post-processing
# --------------------------------------------------------------------------

INLINE_TYPES = {'Str', 'Emph', 'Underline', 'Strong', 'Strikeout', 'Superscript', 'Subscript',
                'SmallCaps', 'Quoted', 'Cite', 'Code', 'Space', 'SoftBreak', 'LineBreak',
                'Math', 'RawInline', 'Link', 'Image', 'Note', 'Span'}
BLOCK_TYPES = {'Plain', 'Para', 'LineBlock', 'CodeBlock', 'RawBlock', 'BlockQuote',
               'OrderedList', 'BulletList', 'DefinitionList', 'Header', 'HorizontalRule',
               'Table', 'Figure', 'Div'}

TOKEN = re.compile(r'ZZ(PAGE|PARA|LABEL|FNMARK|FNHOLD|HRULE)([0-9a-z-]*?)ZZ')


def Str(t):
    return {'t': 'Str', 'c': t}


def Span(ident, classes, inl):
    return {'t': 'Span', 'c': [[ident, classes, []], inl]}


class Ctx:
    def __init__(self, notes):
        self.notes = notes            # k -> list of blocks
        self.used_ids = set()
        self.header_id = ''
        self.pages = []               # folios seen in this chunk
        self.labels = []


def token_inline(kind, val, ctx):
    if kind == 'PAGE':
        ctx.pages.append(val)
        return [Span('pg' + val, ['pagenum'], [Str(val)])]
    if kind == 'PARA':
        ident = 's' + val
        if ctx.header_id.startswith('note-'):
            ident = ctx.header_id + '-s' + val
        elif ident in ctx.used_ids and ctx.header_id:
            ident = ctx.header_id + '-s' + val
        ctx.used_ids.add(ident)
        return [Span(ident, ['paranum'], [{'t': 'Strong', 'c': [Str(val + '.')]}])]
    if kind == 'LABEL':
        ctx.labels.append(val)
        return [Span('ref-' + val, [], [])]
    if kind == 'FNMARK':
        return [{'t': 'Note', 'c': ctx.notes[int(val)]}]
    if kind == 'HRULE':
        return [Str('ZZHRULEZZ')]
    return []


def parbox_to_array(o, a):
    """\\parbox[pos]{width}{text} (in math) -> a one-column array of \\text lines."""
    body = a[1].replace('\\centering', '').replace('\\medskip', '')
    align = 'c' if '\\centering' in a[1] else 'l'
    if '\\\\' in body:
        lines = re.split(r'\\\\', body)
    else:
        lines = body.split('\n')
    lines = [' '.join(l.split()) for l in lines if l.strip()]
    pos = '[%s]' % o[0] if o[0] in ('t', 'b') else ''
    return '\\begin{array}%s{@{}%s@{}}%s\\end{array}' % (
        pos, align, ' \\\\ '.join('\\text{%s}' % l for l in lines))


def fix_math(tex):
    tex = tex.replace('·', '\\cdot ').replace('±', '\\pm ')
    # LaTeX constructs that MathJax does not implement
    tex = replace_cmd(tex, 'parbox', 1, 2, parbox_to_array)
    tex = replace_cmd(tex, 'hdotsfor', 1, 1, lambda o, a: ' & '.join(['\\cdots'] * int(a[0])))
    tex = replace_cmd(tex, 'multicolumn', 0, 3, lambda o, a: a[2])
    tex = re.sub(r'\\renewcommand\{\\arraystretch\}\{[^}]*\}', '', tex)
    if '\\cline{1-1}' in tex:   # Czuber's birth figures (Chapter XXIX)
        tex = tex.replace('\\llap{$m$} = 4,311,076', 'm = 4,311,076')
        tex = re.sub(r'(n = 4,052,193)', r'\\underline{\1}', tex)
        tex = re.sub(r'\\cline\{1-1\}\s*\\rule\{0pt\}\{12pt\}', '', tex)
    tex = re.sub(r'\n{2,}', '\n', tex)
    return tex.strip()


def process_inlines(inls, ctx):
    out = []
    for el in inls:
        t = el['t']
        if t == 'Str' and 'ZZ' in el['c']:
            text = el['c']
            pos = 0
            for m in TOKEN.finditer(text):
                if m.start() > pos:
                    out.append(Str(text[pos:m.start()]))
                out.extend(token_inline(m.group(1), m.group(2), ctx))
                pos = m.end()
            if pos < len(text):
                out.append(Str(text[pos:]))
            continue
        if t == 'Math':
            mtype, tex = el['c']
            extra = []
            for m in TOKEN.finditer(tex):
                extra.extend(token_inline(m.group(1), m.group(2), ctx))
            tex = TOKEN.sub(' ', tex)
            el = {'t': 'Math', 'c': [mtype, fix_math(tex)]}
            out.append(el)
            out.extend(extra)
            continue
        if t == 'Span':
            (ident, classes, kv), content = el['c']
            if not ident and not classes and not kv:
                out.extend(content)
                continue
            if kv and [k for k, _ in kv] == ['label'] and ident:
                el = Span(ident, classes, content)
        out.append(el)
    # merge adjacent Str
    merged = []
    for el in out:
        if merged and el['t'] == 'Str' and merged[-1]['t'] == 'Str':
            merged[-1] = Str(merged[-1]['c'] + el['c'])
        else:
            merged.append(el)
    return merged


def is_inline_list(x):
    return isinstance(x, list) and x and isinstance(x[0], dict) and x[0].get('t') in INLINE_TYPES


def is_block_list(x):
    return isinstance(x, list) and x and isinstance(x[0], dict) and x[0].get('t') in BLOCK_TYPES


def walk(x, ctx):
    if isinstance(x, dict):
        if x.get('t') == 'Header':
            lvl, attr, inl = x['c']
            if attr[0]:
                ctx.header_id = attr[0]
            # pandoc puts \label as a span inside; hoist it to the header id
            new_inl = []
            for el in inl:
                if el['t'] == 'Span' and el['c'][0][0].startswith('note-') and not el['c'][1]:
                    attr = [el['c'][0][0], attr[1], attr[2]]
                    ctx.header_id = attr[0]
                else:
                    new_inl.append(el)
            x = {'t': 'Header', 'c': [lvl, attr, new_inl]}
        return {k: walk(v, ctx) for k, v in x.items()}
    if is_inline_list(x):
        return process_inlines([walk(el, ctx) for el in x], ctx)
    if is_block_list(x):
        return process_blocks([walk(el, ctx) for el in x], ctx)
    if isinstance(x, list):
        return [walk(el, ctx) for el in x]
    return x


def only_pages(inls):
    """True if inline list consists only of page spans and whitespace."""
    has = False
    for el in inls:
        if el['t'] in ('Space', 'SoftBreak'):
            continue
        if el['t'] == 'Span' and 'pagenum' in el['c'][0][1]:
            has = True
            continue
        return False
    return has


def strip_ws(inls):
    while inls and inls[0]['t'] in ('Space', 'SoftBreak'):
        inls = inls[1:]
    while inls and inls[-1]['t'] in ('Space', 'SoftBreak'):
        inls = inls[:-1]
    return inls


def prepend_into(block, inls):
    """Prepend inlines into the first paragraph of block; True on success."""
    t = block['t']
    if t in ('Para', 'Plain'):
        block['c'] = inls + [{'t': 'Space'}] + block['c']
        return True
    if t == 'Div':
        for b in block['c'][1]:
            if prepend_into(b, inls):
                return True
            break
    if t == 'BlockQuote':
        if block['c']:
            return prepend_into(block['c'][0], inls)
    return False


def process_blocks(blocks, ctx):
    out = []
    for b in blocks:
        if b['t'] in ('Para', 'Plain'):
            c = b['c']
            if len(c) == 1 and c[0]['t'] == 'Str' and c[0]['c'] == 'ZZHRULEZZ':
                out.append({'t': 'HorizontalRule'})
                continue
        out.append(b)
    # move trailing page markers to the start of the next paragraph and
    # merge page-only paragraphs forward
    result = []
    carry = []
    for b in out:
        if b['t'] in ('Para', 'Plain') and only_pages(b['c']):
            carry += strip_ws(b['c']) + [{'t': 'Space'}]
            continue
        if carry and b['t'] == 'Header':
            result.append(b)
            continue
        if carry:
            if prepend_into(b, strip_ws(carry)):
                carry = []
            else:
                result.append({'t': 'Para', 'c': strip_ws(carry)})
                carry = []
        if b['t'] == 'Para':
            c = strip_ws(b['c'])
            trail = []
            while c and c[-1]['t'] == 'Span' and 'pagenum' in c[-1]['c'][0][1]:
                trail.insert(0, c.pop())
                c = strip_ws(c)
            if trail and c:
                b = {'t': 'Para', 'c': c}
                carry = trail + [{'t': 'Space'}]
        result.append(b)
    if carry:
        result.append({'t': 'Para', 'c': strip_ws(carry)})
    return result


def extract_holders(blocks):
    """Remove 'ZZFNHOLDk' paragraphs, returning {k: note blocks}."""
    notes = {}
    keep = []
    for b in blocks:
        if b['t'] == 'Para' and b['c'] and b['c'][0]['t'] == 'Str' and b['c'][0]['c'].startswith('ZZFNHOLD'):
            k = int(re.match(r'ZZFNHOLD(\d+)ZZ', b['c'][0]['c']).group(1))
            note = next(el for el in b['c'] if el['t'] == 'Note')
            notes[k] = note['c']
            continue
        keep.append(b)
    return keep, notes


def run_pandoc(args, data):
    r = subprocess.run(['pandoc'] + args, input=data.encode('utf-8'), capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode())
    err = r.stderr.decode().strip()
    return r.stdout.decode('utf-8'), err


DEBUG_DIR = None


def chunk_to_markdown(chunk, fn_notes):
    tex = chunk['tex']
    if DEBUG_DIR:
        (DEBUG_DIR / (chunk['file'] + '.tex')).write_text(tex, encoding='utf-8')
    # append holders for footnotetexts whose marks are in this chunk
    marks = [int(k) for k in re.findall(r'ZZFNMARK(\d+)ZZ', tex)]
    for k in marks:
        tex += '\n\nZZFNHOLD%dZZ\\footnote{%s}\n' % (k, fn_notes[k])
    js, err = run_pandoc(['-f', 'latex', '-t', 'json'], tex)
    if err:
        print(f'[{chunk["file"]}] pandoc reader: {err}', file=sys.stderr)
    doc = json.loads(js)
    blocks, notes = extract_holders(doc['blocks'])
    ctx = Ctx(notes)
    for k in notes:
        notes[k] = walk(notes[k], ctx)
    doc['blocks'] = walk(blocks, ctx)
    md, err = run_pandoc(['-f', 'json', '-t', 'markdown-smart', '--wrap=none',
                          '--shift-heading-level-by=1'], json.dumps(doc))
    if err:
        print(f'[{chunk["file"]}] pandoc writer: {err}', file=sys.stderr)
    chunk['pages'] = ctx.pages
    chunk['labels'] = ctx.labels
    return md


# --------------------------------------------------------------------------
# Links for Keynes's references to his own numbered sections
# --------------------------------------------------------------------------

SECT = re.compile(r'(§§?)\u00a0(\d+)')


def link_sections(md, here, anchors):
    """Turn '§ 12' into a link to the numbered section it names.

    The target chapter comes from an adjacent chapter link ('Chapter XIV. § 4',
    '§ 18 of Chapter IV', '§ 3 of Note (ii.)'); otherwise it is the current
    chapter. References that do not resolve to an existing anchor (e.g. to
    sections of Locke's Essay) are left alone."""
    out, pos = [], 0
    for m in SECT.finditer(md):
        before = md[max(0, m.start() - 60):m.start()]
        after = md[m.end():m.end() + 80]
        if re.search(r'\]\([^)]*$', before) or before.endswith('['):
            continue  # already inside a link
        target, frag = here, 's' + m.group(2)
        mb = re.search(r'\]\((ch\d\d\.qmd)\)\.?\s*\(?$', before)
        more = r'(?:\s*[,–-]\s*\d+|\s+(?:and|to)\s+\d+)*'   # '§§ 5, 6 of', '§§ 7–9 of'
        ma = re.match(more + r'\s+of\s+\[(?:Chapter|Chap\.)[^\]]*\]\((ch\d\d\.qmd)\)', after)
        mn = re.match(more + r'\s+of\s+\[Note[^\]]*\]\(notes-part3\.qmd#(note-[iv]+)\)', after)
        if mb:
            target = mb.group(1)
        elif ma:
            target = ma.group(1)
        elif mn:
            target, frag = 'notes-part3.qmd', mn.group(1) + '-s' + m.group(2)
        elif re.search(r'(next|previous|preceding|following) chapter[^.]*$', before) or \
                re.search(r'chap\.|book|Essay', before, re.I) or here == 'notes-part3.qmd':
            continue
        if frag not in anchors.get(target, set()):
            continue
        href = ('' if target == here else target) + '#' + frag
        out.append(md[pos:m.start()])
        out.append('[%s](%s)' % (m.group(0), href))
        pos = m.end()
    out.append(md[pos:])
    return ''.join(out)


# --------------------------------------------------------------------------
# Subject index
# --------------------------------------------------------------------------

def latex_to_md_inline(t):
    t = re.sub(r'\\textit\{([^{}]*)\}', r'*\1*', t)
    t = re.sub(r'\\emph\{([^{}]*)\}', r'*\1*', t)
    t = re.sub(r'\\textsc\{([^{}]*)\}', r'[\1]{.smallcaps}', t)
    t = re.sub(r'\\textrm\{([^{}]*)\}', r'\1', t)
    t = t.replace('``', '“').replace("''", '”').replace('`', '‘').replace("'", '’')
    t = t.replace('---', '—').replace('--', '–')
    t = t.replace('~', ' ').replace('\\ ', ' ').replace('\\@', '').replace('\\,', ' ')
    t = re.sub(r'\$([^$]*)\$', r'$\1$', t)
    t = t.replace('{', '').replace('}', '')
    return ' '.join(t.split())


def sort_key(t):
    t = re.sub(r'\\[A-Za-z]+', '', t)
    t = re.sub(r'[{}`\'"$*\[\]]', '', t)
    t = unicodedata.normalize('NFKD', t)
    t = ''.join(ch for ch in t if not unicodedata.combining(ch))
    return t.lower().strip()


def split_level(t):
    """Split 'key@display' at top level."""
    depth = 0
    for i, ch in enumerate(t):
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
        elif ch == '@' and depth == 0:
            return t[:i], t[i + 1:]
    return t, t


def split_top_char(t, sep):
    parts, depth, cur = [], 0, ''
    for ch in t:
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
        if ch == sep and depth == 0:
            parts.append(cur)
            cur = ''
        else:
            cur += ch
    parts.append(cur)
    return parts


def build_index(entries, page_file, folio_order):
    tree = {}
    order = {f: i for i, f in enumerate(folio_order)}

    def node(d, key, disp):
        sk = sort_key(key)
        if sk not in d:
            d[sk] = dict(disp=disp, locs=[], sub={})
        return d[sk]

    for raw, folio in entries:
        parts = split_top_char(raw, '|')
        enc, fmt = ('|'.join(parts[:-1]), parts[-1]) if len(parts) > 1 else (raw, '')
        d, n = tree, None
        for lev in split_top_char(enc, '!'):
            key, disp = split_level(lev)
            n = node(d, key, disp)
            d = n['sub']
        if re.search(r'\\textit\{(vide|See|see)\}', enc) or folio is None:
            continue
        n['locs'].append((folio, fmt))

    def resolve(folio):
        if folio in page_file:
            return page_file[folio], folio
        for f in folio_order[order.get(folio, -1) + 1:]:
            if f in page_file:
                return page_file[f], f
        return None, folio

    def fmt_locs(locs):
        seen, items = set(), []
        for folio, fmt in sorted(locs, key=lambda x: order.get(x[0], 0)):
            if fmt == ')' or (folio, fmt) in seen:
                continue
            seen.add((folio, fmt))
            f, anchor = resolve(folio)
            label = folio + {'inote': ' n.', 'ifoll': ' f.', '(': ' ff.'}.get(fmt, '')
            items.append(f'[{label}]({f}#pg{anchor})' if f else label)
        return ', '.join(items)

    def emit(d, depth, lines):
        for sk in sorted(d):
            n = d[sk]
            locs = fmt_locs(n['locs'])
            text = latex_to_md_inline(n['disp'])
            lines.append('    ' * depth + '- ' + text + ('  ' + locs if locs else ''))
            emit(n['sub'], depth + 1, lines)

    out = ['# Index {.unnumbered}', '',
           '::: {.callout-note appearance="simple"}',
           'Page numbers are those of the 1921 Macmillan edition. They appear in the text as '
           'grey markers like [39]{.pagenum}, and each number below links to the start of that '
           'page. *n.* = in a footnote; *f.* = and the following page. As in the original, the '
           'index does not cover the Bibliography.',
           ':::', '']
    letters = defaultdict(dict)
    for sk, n in tree.items():
        letters[sk[:1].upper() if sk[:1].isalpha() else '#'][sk] = n
    for letter in sorted(letters):
        out += [f'## {letter} {{.unnumbered}}', '', '::: {.subject-index}']
        emit(letters[letter], 0, out)
        out += [':::', '']
    return '\n'.join(out)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    global DEBUG_DIR
    src_path, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
    if len(sys.argv) > 3:
        DEBUG_DIR = Path(sys.argv[3])
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    src = src_path.read_text(encoding='utf-8')
    body = extract_body(src)

    # page tokens
    body = re.sub(r'(?m)^%% -----File: \d+\.png---Folio (\w+)-------[ \t]*$',
                  lambda m: 'ZZPAGE%sZZ' % m.group(1), body)
    body = re.sub(r'(?ms)^\\iffalse\b.*?^\\fi\b[^\n]*\n', '', body)
    body = strip_comments(body)
    body = special_fixes(body)

    folio_order = re.findall(r'ZZPAGE([0-9a-z]+?)ZZ', body)
    body, idx_entries = harvest_index(body)
    body = clean_sentinels(body)

    body = rewrite_macros(body)
    body, fn_notes = convert_footnotemarks(body)
    body = convert_dp_envs(body)
    body = split_native_intertext(body)
    body = clean_sentinels(body)

    # keep only the last of several consecutive page tokens (blank pages)
    body = re.sub(r'ZZPAGE[0-9a-z]+?ZZ(\s*)(?=ZZPAGE)', '', body)

    body = mark_structure(body)
    chunks = split_chunks(body)

    # label -> file (for \Pageref)
    label_file = {}
    for ch in chunks:
        for lab in re.findall(r'ZZLABEL([0-9a-z-]+?)ZZ', ch['tex']):
            label_file[lab] = ch['file']

    for ch in chunks:
        m = re.match(r'\s*((?:ZZPAGE[0-9a-z]+?ZZ\s*)+)', ch['tex'])
        if m:
            last = re.findall(r'ZZPAGE[0-9a-z]+?ZZ', m.group(1))[-1]
            ch['tex'] = last + '\n' + ch['tex'][m.end():]
        if ch['kind'] == 'preface':
            ch['tex'] = 'ZZPAGEvZZ ' + ch['tex'].lstrip()

    for ch in chunks:
        tex = ch['tex']
        here = ch['file']

        def pageref(o, a, here=here):
            lab = a[0]
            f = label_file.get(lab, here)
            target = ('' if f == here else f) + '\\#ref-' + lab
            pre = o[0] if o[0] is not None else 'p.'
            text = (pre + '~' + lab) if pre else lab
            return '\\href{%s}{%s}' % (target, text)
        tex = replace_cmd(tex, 'Pageref', 1, 1, pageref)
        if ch['kind'] == 'bibliography':
            tex = convert_biblio(tex)
        ch['tex'] = tex

    page_file = {}
    parts_order = []
    for ch in chunks:
        md = chunk_to_markdown(ch, fn_notes)
        for p in ch['pages']:
            page_file[p] = ch['file']
        title = ch['title']
        title_md = latex_to_md_inline(title)
        header = f'# {title_md} {{.unnumbered}}\n\n'
        if ch['kind'] == 'preface':
            header = '# Preface {.unnumbered}\n\n'
        md = md.replace('![image](images/diagram-p39.svg){width="2.5in"}',
                        '![](images/diagram-p39.svg){width="2.5in" fig-alt="Diagram: paths of '
                        'probabilities running from O (impossibility) to I (certainty), through '
                        'points A, U, V, W, X, Y, Z"}')
        (out_dir / ch['file']).write_text(header + md, encoding='utf-8')
        print('wrote', ch['file'], file=sys.stderr)

    # second pass: link section references
    anchors = {}
    for ch in chunks:
        text = (out_dir / ch['file']).read_text(encoding='utf-8')
        anchors[ch['file']] = set(re.findall(r'\{#([\w-]+) \.paranum\}', text))
    nlinks = 0
    for ch in chunks:
        f = out_dir / ch['file']
        text = f.read_text(encoding='utf-8')
        new = link_sections(text, ch['file'], anchors)
        nlinks += new.count('](') - text.count('](')
        f.write_text(new, encoding='utf-8')
    print('section links:', nlinks, file=sys.stderr)

    (out_dir / 'subject-index.qmd').write_text(build_index(idx_entries, page_file, folio_order),
                                               encoding='utf-8')



if __name__ == '__main__':
    main()
