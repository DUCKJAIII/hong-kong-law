"""Prints a Cap., or one provision of it, as it stood on a given day, from this repository's history.

    python tools/hkhistory.py 2010-01-01 cap-486 33       # section 33 of Cap. 486 on 1 January 2010
    python tools/hkhistory.py 2010-01-01 486 33           # the same (the folder name or the Cap. number)
    python tools/hkhistory.py 2020-01-01 cap-486          # the whole Ordinance on 1 January 2020
    python tools/hkhistory.py 2020-01-01 cap-486 2A       # section 2A (letters follow the number)
    python tools/hkhistory.py 2020-01-01 cap-486 sch1     # Schedule 1
    python tools/hkhistory.py 2020-01-01 cap-486 intro    # long title and commencement
    python tools/hkhistory.py 2020-01-01 cap-486 --commit # the commit that holds that day's text, with the law that made it

Each commit carries the day its change took effect in an `In-force:` trailer. The text in force on a day is the last
law commit on or before it (with any `Kind: correction` commits whose `Corrects:` range holds that day applied). The
record starts on 1 July 1997. Standard library only.
"""
import re
import subprocess
import sys


def git(*args: str) -> str:
    return subprocess.run(['git', *args], capture_output=True, text=True, encoding='utf-8', check=True).stdout


def order(path: str) -> tuple:
    """The order of a Cap.'s files: opening, sections by number and letters, schedules, anything else."""
    name = path.split('/', 1)[1][:-3]
    if name == 'intro':
        return (0, 0, '')
    m = re.fullmatch(r's-(\d+)([A-Za-z]*)', name)
    if m:
        return (1, int(m.group(1)), m.group(2))
    m = re.fullmatch(r'sch-?(\d*)([A-Za-z]*)', name)
    if m:
        return (2, int(m.group(1) or 0), m.group(2))
    return (3, 0, name)


def folder(cap: str) -> str:
    cap = cap.lower().removeprefix('cap').strip('-. ')
    return f'cap-{cap}'


def file_for(key: str) -> str:
    """'33' -> s-033.md, '2A' -> s-002A.md, 'sch1' or 'sch-1' -> sch-1.md; anything else is a file name."""
    k = key.strip()
    m = re.fullmatch(r's?\.?\s*(\d+)([A-Za-z]*)', k)
    if m:
        return f's-{int(m.group(1)):03d}{m.group(2).upper()}.md'
    m = re.fullmatch(r'sch(?:edule)?-?\s*(\d*)([A-Za-z]*)', k, re.I)
    if m:
        return (f'sch-{m.group(1)}{m.group(2).upper()}' if m.group(1) or m.group(2) else 'sch') + '.md'
    return k if k.endswith('.md') else f'{k}.md'


def law_commits(slug: str) -> list[tuple[str, str]]:
    out = git('log', '--format=%H%x09%(trailers:key=In-force,valueonly,separator=)%x09%(trailers:key=Kind,valueonly,separator=)',
              'main', '--', slug, f':!{slug}/README.md')
    rows = []
    for line in out.splitlines():
        parts = (line.split('\t') + ['', ''])[:3]
        h, d, kind = parts[0], parts[1].strip(), parts[2].strip().lower()
        if h and d and kind not in ('correction', 'documentation'):
            rows.append((h, d))
    return rows


def corrections_for(slug: str, rows: list[tuple[str, str]]) -> list[tuple[str, str, str, list[str]]]:
    out = git('log', '--reverse', '--format=%H%x1e%(trailers:key=Kind,valueonly,separator=)%x1e'
              '%(trailers:key=Corrects,valueonly,separator=%x1f)%x1e%(trailers:key=Files,valueonly,separator=%x1f)%x1d',
              'main', '--', slug)
    res = []
    for rec in out.split('\x1d'):
        h, kind, cor, named = (rec.strip('\n').split('\x1e') + ['', '', '', ''])[:4]
        if not h or kind.strip().lower() != 'correction':
            continue
        files = [f.strip() for f in named.split('\x1f') if f.strip().startswith(slug + '/')]
        for line in cor.split('\x1f'):
            ps = line.split()
            if len(ps) == 2 and ps[0] == slug and '..' in ps[1]:
                fr, _, to = ps[1].partition('..')
                if not to:
                    nxt = min((d for _, d in rows if d > fr), default='9999-12-31')
                    to = nxt
                    res.append((h, fr, to, files))
                else:
                    res.append((h, fr, to + 'z', files))
    return res


def state_at(day: str, slug: str) -> tuple[str, dict[str, str | None]]:
    rows = law_commits(slug)
    commit = next((h for h, d in rows if d <= day), '')
    if not commit:
        return '', {}
    overrides: dict[str, str | None] = {}
    last_commit = commit
    for h, fr, to, files in corrections_for(slug, rows):
        in_range = (fr <= day < to) if not to.endswith('z') else (fr <= day <= to[:-1])
        if in_range:
            have = set(git('ls-tree', '-r', '--name-only', h, f'{slug}/').splitlines())
            for f in files:
                overrides[f] = h if f in have else None
            last_commit = h
    return last_commit, overrides


def read_file(base_commit: str, overrides: dict[str, str | None], path: str) -> str | None:
    if path in overrides:
        if overrides[path] is None:
            return None
        return git('show', f'{overrides[path]}:{path}')
    try:
        return git('show', f'{base_commit}:{path}')
    except subprocess.CalledProcessError:
        return None


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    args = [a for a in sys.argv[1:] if a != '--commit']
    if len(args) < 2:
        sys.exit(__doc__)
    day, slug = args[0], folder(args[1])
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
        sys.exit(f'{day} is not a date (YYYY-MM-DD).')
    rows = law_commits(slug)
    base_commit = next((h for h, d in rows if d <= day), '')
    if not base_commit:
        sys.exit(f'{slug} is not in the record on {day} (the record starts on 1997-07-01).')
    eff_commit, overrides = state_at(day, slug)
    if '--commit' in sys.argv:
        sys.stdout.write(git('show', '-s', '--format=%H%n%an%n%B', eff_commit))
        return
    if len(args) > 2:
        name = file_for(args[2])
        txt = read_file(base_commit, overrides, f'{slug}/{name}')
        if txt is None:
            sys.exit(f'{slug}/{name} was not in the text on {day}.')
        sys.stdout.write(txt)
        return
    base_files = {f for f in git('ls-tree', '-r', '--name-only', base_commit, f'{slug}/').split('\n')
                  if f.endswith('.md') and not f.endswith('/README.md')}
    for f, src in overrides.items():
        if f.endswith('.md') and not f.endswith('/README.md'):
            if src is None:
                base_files.discard(f)
            else:
                base_files.add(f)
    order_txt = read_file(base_commit, overrides, f'{slug}/order.txt') or ''
    for f in in_order(slug, sorted(base_files), order_txt):
        txt = read_file(base_commit, overrides, f)
        if txt is not None:
            sys.stdout.write(txt + '\n')


def in_order(slug: str, files: list[str], order_txt: str) -> list[str]:
    """The files in the order of the official text, as the Cap.'s order.txt lists it on that day (the file names
    cannot give it: newer Caps put s. 3AA before s. 3A, older ones after it); any file it does not list comes after,
    by name."""
    listed = [f'{slug}/{n}' for n in order_txt.split('\n') if n]
    have = set(files)
    first = [f for f in listed if f in have]
    return first + sorted((f for f in files if f not in set(first)), key=order)


if __name__ == '__main__':
    main()
