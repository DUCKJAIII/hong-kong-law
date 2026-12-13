"""Grow a published Hong Kong git-for-law history append-only: new Caps. and newer consolidations go on top; nothing is
rewritten.

    python -X utf8 tools/append.py [--repo ../hong-kong-law] [--sources <folder>] [--today YYYY-MM-DD]
                                   [--caps 112,134] [--dry-run] [--corrections] [--reason <line>]

Only local bulk (or sparse delta) ZIP files in `--sources` are read; this tool makes no network requests.

What `main` already holds is read from git and `data/versions.json`: for each Cap., its newest `In-force` day and
verified version list. Then:
- a Cap. `main` does not hold yet is appended in full: its first version, then one commit per amending law per
  in-force day, in in-force order;
- a version of a Cap. `main` already holds, in force after the newest one there, is appended as a change from that
  newest held version, using `tools/build.py`'s own parser, source-note differ, commit messages and trailers;
- a version in force on or before the newest one there that `main` lacks (a back-filled consolidation), or a held
  version whose text differs from `main`, stops the run unless `--corrections` is given;
- versions dated after `--today` wait for a later run.

Author date: noon Hong Kong time (`UTC+8`, no summer time) on the `In-force` day, as in `tools/build.py`. Committer
date: monotonic (`max(author_timestamp, previous_committer_timestamp + 1)` in `+0800`), so committer dates never go
backwards and identical inputs produce identical hashes. Existing tags are never moved; new ones are added. A
`Kind: documentation` commit is appended last, updating `data/versions.json`, `caps.csv`, `laws.csv`,
`data/labelled.tsv`, touched `cap-*/README.md` tables, `corpus.json` and `tools/`, so the result pushes cleanly with a
fast-forward `git push`.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import build as B  # noqa: E402
import check_repo as C  # noqa: E402
import reproduce as R  # noqa: E402

DEFAULT_REASON = 'text corrected from the official bulk files'
BACKFILL_REASON = 'version added late in the bulk files: the published history had no version for this day'
RESTORE_REASON = 'the text in force now, restored at the tip after corrections to earlier versions'

LAW_LABEL_RE = re.compile(r'^(?:(L\.N\.|E\.R\.|G\.N\. \(E\.\)|G\.N\.A\.|G\.N\.) )?(\d+[A-Za-z]*) of (\d{4})$')
PREFIX_TO_KIND = {'': 'ord', 'L.N.': 'ln', 'E.R.': 'er', 'G.N.': 'gn', 'G.N.A.': 'gna', 'G.N. (E.)': 'gne'}


def parse_law_label(label: str) -> tuple:
    m = LAW_LABEL_RE.fullmatch(label.strip())
    if not m:
        return (99, 9999, 0, label)
    kind = PREFIX_TO_KIND[m.group(1) or '']
    return B.law_order((kind, int(m.group(3)), m.group(2)))


def day_before(day: str) -> str:
    return (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()


def parse_stamp(when: str) -> tuple[int, str]:
    s, tz = when.lstrip('@').split()
    return int(s), tz


def discover_available() -> tuple[list[dict], list[dict]]:
    """Discover all Caps. and undated placeholders across whichever bulk ZIPs exist in `B.CACHE`."""
    acts: dict[str, dict] = {}
    undated: list[dict] = []
    for name in B.ZIPS:
        p = B.zip_path(name)
        if not p.exists():
            continue
        z = B.open_zip(name)
        for n in z.namelist():
            m = B.MEMBER.match(n)
            if m:
                a = acts.setdefault(m.group(1), {'cap': m.group(1), 'slug': f'cap-{m.group(1).lower()}', 'files': []})
                a['files'].append({'zip': name, 'member': n, 'date': f'{m.group(3)}-{m.group(4)}-{m.group(5)}',
                                   'time': m.group(6)})
            elif B.UNDATED.match(n):
                undated.append({'cap': B.UNDATED.match(n).group(1), 'member': n, 'zip': name})
    for a in acts.values():
        a['zips'] = sorted({f['zip'] for f in a['files']}, key=B.ZIPS.index)
    for u in undated:
        u['has_versions'] = u['cap'] in acts
    return sorted(acts.values(), key=lambda a: B.cap_order(a['cap'])), undated


def read_repo_json(repo: Path, rel: str) -> dict:
    out = subprocess.run(['git', 'show', f'main:{rel}'], cwd=repo, capture_output=True, text=True, encoding='utf-8')
    if out.returncode:
        return {}
    return json.loads(out.stdout)


def read_repo_text(repo: Path, rel: str) -> str:
    out = subprocess.run(['git', 'show', f'main:{rel}'], cwd=repo, capture_output=True, text=True, encoding='utf-8')
    return out.stdout if out.returncode == 0 else ''


def historical_seen_texts(repo: Path, slug: str) -> dict[str, set[str]]:
    """All historical provision `.md` texts of `slug` on `main`, so `restores an earlier text` flags match a full build."""
    out = subprocess.run(
        ['git', 'log', '--raw', '--no-abbrev', '--format=', 'main', '--', slug,
         f':!{slug}/README.md', f':!{slug}/{B.ORDER_FILE}'],
        cwd=repo, capture_output=True, text=True, encoding='utf-8',
    ).stdout
    blob_to_keys: dict[str, set[str]] = {}
    for line in out.splitlines():
        if not line.startswith(':'):
            continue
        meta, _, path = line.partition('\t')
        if not path.endswith('.md') or path.endswith('/README.md'):
            continue
        parts = meta.split()
        if len(parts) >= 4 and parts[3] != '0' * 40:
            key = path[len(slug) + 1:-3]
            blob_to_keys.setdefault(parts[3], set()).add(key)
    if not blob_to_keys:
        return {}
    shas = sorted(blob_to_keys)
    raw = subprocess.run(
        ['git', 'cat-file', '--batch'], cwd=repo,
        input=''.join(f'{s}\n' for s in shas).encode('utf-8'),
        capture_output=True,
    ).stdout
    seen: dict[str, set[str]] = {}
    pos = 0
    for sha in shas:
        nl = raw.index(b'\n', pos)
        size = int(raw[pos:nl].split()[2])
        txt = raw[nl + 1:nl + 1 + size].decode('utf-8')
        pos = nl + 1 + size + 1
        for k in blob_to_keys[sha]:
            seen.setdefault(k, set()).add(txt)
    return seen


def expected_files_of(raw: bytes) -> tuple[dict[str, str], dict]:
    parsed = B.read_version(raw)
    exp = {B.file_name(k): u['text'] for k, u in parsed['units'].items()}
    exp[B.ORDER_FILE] = B.order_text(parsed['order']).decode('utf-8')
    return exp, parsed


def build_delta_act(act: dict, anchor_v: dict, new_vs: list[dict], seen_init: dict[str, set[str]],
                    prev_title: str) -> tuple[dict, dict[str, bytes]]:
    """Run `build.py`'s exact diff and cause attribution across `[anchor_v, *new_vs]` for an already-held Cap."""
    vs = [dict(anchor_v)] + [dict(v) for v in new_vs]
    blobs: dict[str, bytes] = {}

    def load(v: dict) -> dict:
        raw = B.open_zip(v['zip']).read(v['member'])
        parsed = B.read_version(raw)
        v['sha256'] = hashlib.sha256(raw).hexdigest()
        if parsed['title'] and not v.get('title'):
            v['title'] = parsed['title']
        v['doc_status'] = parsed['doc_status']
        data = B.order_text(parsed['order'])
        v['order_blob'] = B.blob_id(data)
        blobs[v['order_blob']] = data
        return parsed['units']

    def stub(u: dict, text: bool = False) -> dict:
        s = {'label': u['label'], 'status': u['status'], 'notes': u['notes'], 'sort': u['sort']}
        if text:
            data = u['text'].encode('utf-8')
            s['blob'] = B.blob_id(data)
            blobs[s['blob']] = data
        return s

    first_units = load(vs[0])
    vs[0]['units'] = {k: stub(u, False) for k, u in first_units.items()}
    title = prev_title or vs[0].get('title', '')
    changes = []
    problems = []
    seen: dict[str, set[str]] = {k: set(txts) for k, txts in seen_init.items()}
    for k, u in first_units.items():
        seen.setdefault(k, set()).add(u['text'])
    prev = dict(vs[0], units=first_units)

    for vi in range(1, len(vs)):
        cur = dict(vs[vi], units=load(vs[vi]))
        title = title or vs[vi].get('title', '')
        day = cur['in_force']
        keys = set(prev['units']) | set(cur['units'])
        changed = B.sort_keys(
            {**prev['units'], **cur['units']},
            [k for k in keys if (prev['units'].get(k) or {}).get('text') != (cur['units'].get(k) or {}).get('text')],
        )
        year = int(day[:4])
        union: set = set()
        newids: dict[str, set] = {}
        later: dict[str, set] = {}
        cap_added = (
            sum((u['notes'] for u in cur['units'].values()), Counter())
            - sum((u['notes'] for u in prev['units'].values()), Counter())
        )
        for k in keys:
            p, c = prev['units'].get(k), cur['units'].get(k)
            added = (c['notes'] if c else Counter()) - (p['notes'] if p else Counter())
            ids = {i for (i, t) in added if cap_added[(i, t)]}
            if ids and p:
                ids -= B.cites_in(p['text'], 9999)
            newids[k] = {i for i in ids if i[1] <= year}
            later[k] = ids - newids[k]
            union |= newids[k]

        er_day = None
        ers = {i for i in union if i[0] == 'er'}
        if len(ers) == 1 and len(union) > 1:
            er = next(iter(ers))
            old_lines = {t for u in prev['units'].values() for t in u['text'].split(B.PARA)}
            printed = any(
                m and ('er', int(m.group(2)), m.group(1)) == er
                for u in cur['units'].values() for t in u['text'].split(B.PARA) if t not in old_lines
                for m in B.ER_NOTE.finditer(t)
            )
            if printed:
                before = set()
                for u in prev['units'].values():
                    before |= {i for (i, _t) in u['notes']} | B.cites_in(u['text'], 9999)
                reprinted = (union - ers) & before
                if reprinted == union - ers:
                    er_day = {'er': er, 'reprinted': sorted(reprinted, key=B.law_order)}
                    union = {er}
        union_all = union | set(er_day['reprinted']) if er_day else union

        cause: dict[str, object] = {}
        why: dict[str, str] = {}
        flags: dict[str, list[str]] = {}
        for k in changed:
            p, c = prev['units'].get(k), cur['units'].get(k)
            ids = newids.get(k, set())
            dated = c is None or c['start'] == day or (c['head_start'] == day)
            plain = B.plain_citations(p, c, day) if not ids else set()
            if len(ids) == 1:
                cause[k], why[k] = next(iter(ids)), 'new source note'
            elif len(ids) > 1:
                cause[k], why[k] = ('candidates', tuple(sorted(ids, key=B.law_order))), 'two laws cited'
            elif len(plain) == 1:
                cause[k], why[k] = next(iter(plain)), 'plain citation'
            elif dated and len(union) == 1 and er_day:
                cause[k], why[k] = next(iter(union)), 'date only, editorial revision'
            elif dated and len(union) == 1:
                cause[k], why[k] = next(iter(union)), 'date only'
            elif dated and len(union) > 1:
                cause[k], why[k] = ('candidates', tuple(sorted(union, key=B.law_order))), 'two laws in this version'
            elif not ids and len(B.plain_citations(p, c, day, named=False)) == 1:
                cause[k], why[k] = next(iter(B.plain_citations(p, c, day, named=False))), 'plain citation, day not named'
            else:
                cause[k], why[k] = 'unexplained', 'no new source note, and the provision does not start on this day'
            fl = []
            if c and c['start'] and c['start'] > day:
                fl.append('startPeriod later than the version day')
            if c and c['text'] in seen.get(k, set()) and p and c['text'] != p['text']:
                fl.append('restores an earlier text')
            if later.get(k):
                fl.append('source note cites ' + ', '.join(B.law_label(i) for i in sorted(later[k], key=B.law_order))
                          + ', a later law, printed into this earlier version and ignored')
            if fl:
                flags[k] = fl

        for k, u in cur['units'].items():
            seen.setdefault(k, set()).add(u['text'])
        groups: dict[object, list[str]] = {}
        for k in changed:
            groups.setdefault(cause[k], []).append(k)
        for k in changed:
            if cause[k] == 'unexplained' or (isinstance(cause[k], tuple) and cause[k][0] == 'candidates'):
                problems.append(f'{day} {(cur["units"].get(k) or prev["units"][k])["label"]} ({why[k]})')
        pstub = {'units': {k: stub(prev['units'][k]) for k in changed if k in prev['units']}}
        cstub = {'zip': cur['zip'], 'member': cur['member'], 'sha256': cur['sha256'], 'date': cur['date'],
                 'units': {k: stub(cur['units'][k], True) for k in changed if k in cur['units']}}
        changes.append({'from': day, 'date': cur['date'], 'groups': groups, 'why': why, 'flags': flags,
                        'prev': pstub, 'cur': cstub, 'union': sorted(union_all, key=B.law_order),
                        'er_day': er_day,
                        'order_blob': cur['order_blob'] if cur['order_blob'] != prev['order_blob'] else None})
        prev = cur

    vs[-1]['units'] = {k: {'label': u['label'], 'sort': u['sort']} for k, u in prev['units'].items()}
    for v in vs[1:-1]:
        v.pop('units', None)
    zipinfo = [B.zip_info(z) for z in act['zips'] if B.zip_path(z).exists()]
    return {
        'act': act,
        'versions': vs,
        'changes': changes,
        'problems': problems,
        'title': title,
        'future': len(vs[0].get('future', [])),
        'status': vs[-1].get('doc_status', ''),
        'label': f'Cap. {act["cap"]}',
        'zipinfo': zipinfo,
    }, blobs


def plan_cap_corrections(
    repo: Path,
    slug: str,
    label: str,
    title: str,
    held_vs: list[dict],
    commits: list[tuple[str, str]],
    corrections: list[dict],
    reason: str,
) -> list[dict]:
    """Plan `Kind: correction` commits for any held versions `<= last_day` whose text differs from `main`."""
    fixes: list[dict] = []
    cur_tip = C.files_at(str(repo), 'main', slug)
    for idx, v in enumerate(held_vs):
        day = v['in_force']
        nxt = held_vs[idx + 1]['in_force'] if idx + 1 < len(held_vs) else None
        end = day_before(nxt) if nxt else None
        raw = B.open_zip(v['zip']).read(v['member'])
        want, _parsed = expected_files_of(raw)
        have = C.files_on_day(str(repo), slug, day, commits, corrections)
        bad = sorted(f for f in set(have) | set(want) if have.get(f) != want.get(f))
        if not bad:
            continue
        sup = next((h for h, d in commits if d and d <= day), 'none')
        backfill = not any(d == day for _, d in commits)
        files_ops = {f'{slug}/{f}': (want[f].encode('utf-8') if f in want else None) for f in bad}
        for f in bad:
            if f in want:
                cur_tip[f] = want[f]
            else:
                cur_tip.pop(f, None)
        fixes.append({
            'slug': slug,
            'label': label,
            'title': title,
            'day': day,
            'to': end,
            'bad': bad,
            'files': files_ops,
            'supersedes': sup,
            'backfill': backfill,
            'reason': BACKFILL_REASON if backfill else reason,
            'restored': [],
        })
    if fixes:
        top = held_vs[-1]
        top_want, _ = expected_files_of(B.open_zip(top['zip']).read(top['member']))
        rest = sorted(f for f in set(cur_tip) | set(top_want) if cur_tip.get(f) != top_want.get(f))
        if rest:
            if fixes[-1]['day'] != top['in_force']:
                sup = next((h for h, d in commits if d and d <= top['in_force']), 'none')
                fixes.append({
                    'slug': slug,
                    'label': label,
                    'title': title,
                    'day': top['in_force'],
                    'to': None,
                    'bad': [],
                    'files': {},
                    'supersedes': sup,
                    'backfill': False,
                    'reason': RESTORE_REASON,
                    'restored': rest,
                })
            else:
                fixes[-1]['restored'] = [f for f in rest if f not in fixes[-1]['bad']]
            for f in rest:
                fixes[-1]['files'][f'{slug}/{f}'] = top_want[f].encode('utf-8') if f in top_want else None
    return fixes


def format_correction_message(fx: dict) -> str:
    span = f'from {fx["day"]} to {fx["to"]}' if fx['to'] else f'from {fx["day"]} on'
    subject = f'Correction: {fx["label"]}, version in force from {fx["day"]}'
    if len(subject) > 72:
        subject = subject[:69] + '...'
    msg = [subject, '']
    if fx['bad']:
        n = len(fx['bad'])
        msg += B.wrap(f'{fx["label"]} {fx["title"]}: the text main held for the version in force {span} differed from '
                      f'the bulk files in {n} file{"s" if n != 1 else ""}.') + ['']
    if fx['restored']:
        msg += B.wrap(f'{len(fx["restored"])} file(s) are set back to the newest held version so appended changes '
                      'build on the current text.') + ['']
    trailers = [
        'Kind: correction',
        f'In-force: {fx["day"]}',
        f'Corrects: {fx["slug"]} {fx["day"]}..{fx["to"] or ""}',
        f'Supersedes: {fx["supersedes"]}',
        f'Reason: {fx["reason"]}',
        f'Act-path: {fx["slug"]}',
    ] + [f'Files: {p}' for p in sorted(fx['files'])]
    return '\n'.join(msg).rstrip('\n') + '\n\n' + '\n'.join(trailers) + '\n'


class Appender:
    """`git fast-import` onto an existing `main` with monotonic committer timestamps."""

    def __init__(self, repo: Path, head: str, head_ct: int):
        self.p = subprocess.Popen(['git', 'fast-import', '--quiet', '--done'], cwd=repo, stdin=subprocess.PIPE)
        self.marks = 0
        self.blobs: dict[str, int] = {}
        self.parent: str | int = head
        self.ct = head_ct

    def w(self, b: bytes):
        self.p.stdin.write(b)

    def blob(self, sha: str, data: bytes):
        if sha in self.blobs:
            return
        self.marks += 1
        self.blobs[sha] = self.marks
        self.w(b'blob\nmark :%d\ndata %d\n' % (self.marks, len(data)) + data + b'\n')

    def commit(self, author: tuple[str, str], when: str, message: str,
               ops: list[tuple[str, str | None]]) -> int:
        self.marks += 1
        astamp, tz = parse_stamp(when)
        self.ct = max(astamp, self.ct + 1)
        msg = message.encode('utf-8')
        out = [
            b'commit refs/heads/main\nmark :%d\n' % self.marks,
            f'author {author[0]} <{author[1]}> {astamp} {tz}\n'.encode('utf-8'),
            f'committer {B.COMMITTER[0]} <{B.COMMITTER[1]}> {self.ct} {tz}\n'.encode('utf-8'),
            b'data %d\n' % len(msg), msg, b'\n',
            (f'from {self.parent}\n' if isinstance(self.parent, str) else f'from :{self.parent}\n').encode('ascii'),
        ]
        for path, sha in ops:
            if sha is None:
                out.append(f'D {path}\n'.encode('utf-8'))
            else:
                out.append(f'M 100644 :{self.blobs[sha]} {path}\n'.encode('utf-8'))
        out.append(b'\n')
        self.w(b''.join(out))
        self.parent = self.marks
        return self.marks

    def tag(self, name: str, target: int | str):
        ref = f':{target}' if isinstance(target, int) else target
        self.w(f'reset refs/tags/{name}\nfrom {ref}\n\n'.encode('utf-8'))

    def close(self):
        self.w(b'done\n')
        self.p.stdin.close()
        if self.p.wait():
            raise SystemExit('git fast-import failed')


def parse_cap_readme_counts(text: str) -> tuple[dict[str, int], dict[str, str]]:
    """Extract existing `(changes_count, last_changed)` per file from a Cap.'s `README.md` table."""
    counts: dict[str, int] = {}
    lastday: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith('| ') or line.startswith('| Provision ') or line.startswith('| ---'):
            continue
        cells = [c.strip() for c in line.strip('|').split('|')]
        if len(cells) < 4:
            continue
        m = re.search(r'\(([^)]+\.md)\)', cells[1])
        if not m:
            continue
        key = m.group(1)[:-3]
        try:
            counts[key] = int(cells[2])
        except ValueError:
            counts[key] = 0
        lastday[key] = cells[3]
    return counts, lastday


def render_cap_readme(label: str, title: str, total_versions: int, first_in_force: str, last_in_force: str,
                      status: str, last_units: dict[str, dict], counts: dict[str, int],
                      lastday: dict[str, str]) -> bytes:
    lines = [
        f'# {label}: {title}',
        '',
        f'{total_versions} version{"s" if total_versions != 1 else ""} in the record, in force from {first_in_force} '
        f'(the last from {last_in_force}).',
        '',
    ]
    if status and status != 'In effect':
        lines += [f'Status in the last version: {status} (as the Department of Justice records it).', '']
    lines += ['| Provision | File | Changes | Last changed |', '| --- | --- | ---: | --- |']
    for k in last_units:
        u = last_units[k]
        fn = B.file_name(k)
        lines.append(f'| {u["label"]} | [{fn}]({fn}) | {counts.get(k, 0)} | {lastday.get(k, "")} |')
    return ('\n'.join(lines) + '\n').encode('utf-8')


def update_metadata_files(
    repo: Path,
    today: str,
    prev_manifest: dict,
    new_built: list[dict],
    ext_built: list[dict],
    undated: list[dict],
) -> dict[str, bytes]:
    """Produce updated metadata and tool files for the appended `Kind: documentation` commit."""
    docs: dict[str, bytes] = {}

    zips_by_name = {b['name']: dict(b) for b in prev_manifest.get('bulk_files', [])}
    for zname in B.ZIPS:
        if B.zip_path(zname).exists():
            info = B.zip_info(zname)
            if zname not in zips_by_name or not str(info.get('sha256', '')).startswith('sparse-etag:'):
                zips_by_name[zname] = info
            else:
                zips_by_name[zname] = {**zips_by_name[zname], 'bytes': info['bytes'],
                                       'last_modified': info['last_modified']}

    caps_by_id: dict[str, dict] = {
        c['cap'].removeprefix('Cap. ').strip(): dict(c) for c in prev_manifest.get('caps', [])
    }
    for b in new_built:
        cid = b['act']['cap']
        caps_by_id[cid] = {
            'cap': b['label'],
            'slug': b['act']['slug'],
            'title': b['title'],
            'bulk_files': [z['name'] for z in b['zipinfo']],
            'versions': [
                {'date': v['date'], 'in_force': v['in_force'], 'file': v['zip'], 'member': v['member'],
                 'sha256': v['sha256']}
                for v in b['versions']
            ],
            'not_in_record': b['versions'][0].get('skipped_before', [])
            + [s for v in b['versions'] for s in v.get('superseded_same_day', [])],
            'not_yet_in_force': b['versions'][0].get('future', []),
        }
    for b in ext_built:
        cid = b['act']['cap']
        old = caps_by_id[cid]
        appended_vs = [
            {'date': v['date'], 'in_force': v['in_force'], 'file': v['zip'], 'member': v['member'],
             'sha256': v['sha256']}
            for v in b['versions'][1:]
        ]
        merged_zips = sorted(
            set(old.get('bulk_files', [])) | {z['name'] for z in b['zipinfo']},
            key=lambda n: B.ZIPS.index(n) if n in B.ZIPS else 99,
        )
        caps_by_id[cid] = {
            **old,
            'title': b['title'] or old.get('title', ''),
            'bulk_files': merged_zips,
            'versions': old['versions'] + appended_vs,
            'not_in_record': old.get('not_in_record', [])
            + [s for v in b['versions'][1:] for s in v.get('superseded_same_day', [])],
            'not_yet_in_force': b['versions'][0].get('future', []),
        }

    ordered_cids = sorted(caps_by_id, key=B.cap_order)
    prev_undated = set(prev_manifest.get('undated_placeholders_not_read', []))
    cur_undated = sorted(prev_undated | {u['member'] for u in undated})
    manifest_out = {
        'built': today,
        'source': [R.DATASET, R.CURRENT_DATASET],
        'bulk_files': [zips_by_name[k] for k in sorted(zips_by_name)],
        'caps': [caps_by_id[cid] for cid in ordered_cids],
        'undated_placeholders_not_read': cur_undated,
    }
    docs['data/versions.json'] = (json.dumps(manifest_out, ensure_ascii=False, indent=1) + '\n').encode('utf-8')

    prev_caps_csv: dict[str, list[str]] = {}
    caps_txt = read_repo_text(repo, 'caps.csv')
    if caps_txt:
        for row in list(csv.reader(io.StringIO(caps_txt)))[1:]:
            if row:
                prev_caps_csv[row[0].removeprefix('Cap. ').strip()] = row
    for b in new_built:
        cid = b['act']['cap']
        kind = 'subsidiary legislation' if not cid.isdigit() else 'ordinance'
        prev_caps_csv[cid] = [
            b['label'], b['title'], b['act']['slug'] + '/', kind,
            ' '.join(caps_by_id[cid]['bulk_files']),
            str(len(b['versions'])), b['versions'][0]['in_force'], b['versions'][-1]['in_force'],
            str(len(b['versions'][-1]['units'])), b.get('status', ''),
        ]
        counts: dict[str, int] = {}
        lastday: dict[str, str] = {}
        for ch in b['changes']:
            for keys in ch['groups'].values():
                for k in keys:
                    counts[k] = counts.get(k, 0) + 1
                    lastday[k] = ch['from']
        docs[f'{b["act"]["slug"]}/README.md'] = render_cap_readme(
            b['label'], b['title'], len(b['versions']), b['versions'][0]['in_force'],
            b['versions'][-1]['in_force'], b.get('status', ''), b['versions'][-1]['units'], counts, lastday,
        )
    for b in ext_built:
        cid = b['act']['cap']
        cmeta = caps_by_id[cid]
        kind = 'subsidiary legislation' if not cid.isdigit() else 'ordinance'
        prev_status = prev_caps_csv.get(cid, [''] * 10)[9] if cid in prev_caps_csv else ''
        status = b.get('status') or prev_status
        prev_caps_csv[cid] = [
            cmeta['cap'], cmeta['title'], cmeta['slug'] + '/', kind,
            ' '.join(cmeta['bulk_files']),
            str(len(cmeta['versions'])), cmeta['versions'][0]['in_force'], cmeta['versions'][-1]['in_force'],
            str(len(b['versions'][-1]['units'])), status,
        ]
        counts, lastday = parse_cap_readme_counts(read_repo_text(repo, f'{cmeta["slug"]}/README.md'))
        for ch in b['changes']:
            for keys in ch['groups'].values():
                for k in keys:
                    counts[k] = counts.get(k, 0) + 1
                    lastday[k] = ch['from']
        docs[f'{cmeta["slug"]}/README.md'] = render_cap_readme(
            cmeta['cap'], cmeta['title'], len(cmeta['versions']), cmeta['versions'][0]['in_force'],
            cmeta['versions'][-1]['in_force'], status, b['versions'][-1]['units'], counts, lastday,
        )

    cbuf = io.StringIO()
    cw = csv.writer(cbuf, lineterminator='\n')
    cw.writerow(['cap', 'title', 'folder', 'kind', 'bulk_files', 'versions', 'first_in_force', 'last_in_force',
                 'files_now', 'status'])
    for cid in sorted(prev_caps_csv, key=B.cap_order):
        cw.writerow(prev_caps_csv[cid])
    docs['caps.csv'] = cbuf.getvalue().encode('utf-8')

    laws_txt = read_repo_text(repo, 'laws.csv')
    law_rows: dict[tuple[str, str], dict] = {}
    if laws_txt:
        for r in csv.DictReader(io.StringIO(laws_txt)):
            caps_map: dict[str, int] = {}
            for item in (r['provisions'] or '').split('; '):
                if ': ' in item:
                    cn, cnt = item.rsplit(': ', 1)
                    caps_map[cn] = int(cnt)
            cites = [c for c in (r['cited_as'] or '').split('; ') if c]
            law_rows[(r['in_force'], r['law'])] = {
                'law': r['law'], 'kind': r['kind'], 'in_force': r['in_force'],
                'caps': caps_map, 'cited': cites,
            }
    for b in new_built + ext_built:
        for ch in b['changes']:
            for g, keys in ch['groups'].items():
                if isinstance(g, tuple) or g == 'unexplained':
                    continue
                lk = (ch['from'], B.law_label(g))
                entry = law_rows.setdefault(lk, {
                    'law': B.law_label(g), 'kind': B.law_kind(g), 'in_force': ch['from'],
                    'caps': {}, 'cited': [],
                })
                entry['caps'][b['label']] = entry['caps'].get(b['label'], 0) + len(keys)
                for t in B.new_citations(ch, keys, g):
                    if t not in entry['cited']:
                        entry['cited'].append(t)

    lbuf = io.StringIO()
    lw = csv.DictWriter(lbuf, fieldnames=['law', 'kind', 'in_force', 'provisions', 'cited_as'], lineterminator='\n')
    lw.writeheader()
    for (_day, _lbl), r in sorted(law_rows.items(), key=lambda x: (x[0][0], parse_law_label(x[0][1]))):
        ordered_caps = sorted(r['caps'].items(), key=lambda kv: B.cap_order(kv[0].removeprefix('Cap. ').strip()))
        lw.writerow({
            'law': r['law'],
            'kind': r['kind'],
            'in_force': r['in_force'],
            'provisions': '; '.join(f'{c}: {n}' for c, n in ordered_caps),
            'cited_as': '; '.join(r['cited']),
        })
    docs['laws.csv'] = lbuf.getvalue().encode('utf-8')

    labelled_txt = read_repo_text(repo, 'data/labelled.tsv')
    header = 'cap\tin_force\tprovision\tlabel'
    body_rows: list[str] = []
    seen_lrows: set[str] = set()
    if labelled_txt:
        for row in labelled_txt.splitlines()[1:]:
            if row and row not in seen_lrows:
                body_rows.append(row)
                seen_lrows.add(row)
    for b in new_built + ext_built:
        for ch in b['changes']:
            for k in sorted(ch['why']):
                if ch['why'][k] != 'new source note':
                    row = f'{b["label"]}\t{ch["from"]}\t{R.label_of(ch, k)}\t{ch["why"][k]}'
                    if row not in seen_lrows:
                        body_rows.append(row)
                        seen_lrows.add(row)
            for k in sorted(ch['flags']):
                for f in ch['flags'][k]:
                    row = f'{b["label"]}\t{ch["from"]}\t{R.label_of(ch, k)}\t{f}'
                    if row not in seen_lrows:
                        body_rows.append(row)
                        seen_lrows.add(row)
    body_rows_sorted = [
        r for _idx, r in sorted(
            enumerate(body_rows),
            key=lambda item: (
                B.cap_order(item[1].split('\t', 2)[0].removeprefix('Cap. ').strip()),
                item[1].split('\t', 2)[1],
                item[0],
            ),
        )
    ]
    docs['data/labelled.tsv'] = ('\n'.join([header] + body_rows_sorted) + '\n').encode('utf-8')

    prev_corpus = read_repo_json(repo, 'corpus.json')
    all_days = [v['in_force'] for cid in ordered_cids for v in caps_by_id[cid]['versions'] if v['in_force'] <= today]
    rt = max(all_days) if all_days else prev_corpus.get('record_to', today)
    n_ord = sum(1 for cid in ordered_cids if cid.isdigit())
    n_sub = len(ordered_cids) - n_ord
    corpus = {
        **prev_corpus,
        'corpus': 'hk/national/acts',
        'name': f'Hong Kong law: every Cap. in the Department of Justice bulk files ({n_ord} ordinances and {n_sub} items of subsidiary legislation)',
        'label': 'Hong Kong',
        'language': 'en',
        'acts': [f'{caps_by_id[cid]["cap"]} {caps_by_id[cid]["title"]}' for cid in ordered_cids],
        'history_from': '1997-07-01',
        'record_to': rt,
        'record_note': (
            f'Every Cap. (ordinances and subsidiary legislation) in English, from the text in force on 1 July '
            f'1997 (or a later first version) to the last version dated on or before {today} in the '
            f'Department of Justice bulk files on DATA.GOV.HK; data retrieved {today}.'
        ),
        'in_force_trailer': 'In-force',
        'built': today,
        'checked_on': today,
        'history': 'in-force',
    }
    docs['corpus.json'] = (json.dumps(corpus, ensure_ascii=False, indent=2) + '\n').encode('utf-8')

    for tname in ('append.py', 'build.py', 'check_repo.py', 'hkhistory.py', 'reproduce.py', 'test_repo.py'):
        tp = HERE / tname
        if tp.exists():
            docs[f'tools/{tname}'] = tp.read_bytes().replace(b'\r\n', b'\n')

    return docs


def append_repo(
    repo: Path,
    today: str,
    caps_arg: str | None = None,
    dry_run: bool = False,
    corrections: bool = False,
    reason: str = DEFAULT_REASON,
    allow_ahead: bool = False,
) -> dict:
    if B.git(repo, 'status', '--porcelain', '--untracked-files=no').strip():
        raise SystemExit(f'{repo} has uncommitted changes; refusing')
    head = B.git(repo, 'rev-parse', 'main').strip()
    if not allow_ahead:
        origin = subprocess.run(
            ['git', 'rev-parse', '--verify', '-q', 'origin/main'], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        if origin and origin != head:
            raise SystemExit(f'main {head[:12]} is not origin/main {origin[:12]}: reset to origin/main or pass --allow-ahead')

    head_ct = int(B.git(repo, 'log', '-1', '--format=%ct', 'main').strip())
    B.BUILD_DAY = today
    os.environ['HK_BUILD_DAY'] = today
    B._zips.clear()

    prev_manifest = read_repo_json(repo, 'data/versions.json')
    held_caps_meta = {
        c['cap'].removeprefix('Cap. ').strip(): c for c in prev_manifest.get('caps', [])
    }
    by_cap_commits, corr_by_cap = C.commits_by_cap(str(repo))
    existing_tags = set(B.git(repo, 'tag', '--list').split())

    acts, undated = discover_available()
    acts = B.select(acts, caps_arg)

    new_built: list[dict] = []
    ext_built: list[dict] = []
    all_blobs: dict[str, bytes] = {}
    fixes: list[dict] = []
    problems: list[str] = []

    for act in acts:
        cid = act['cap']
        slug = act['slug']
        if not any(f['date'] <= today for f in act['files']):
            continue
        vs = B.versions(act, offline=True)
        held = held_caps_meta.get(cid)
        if held is None and slug not in by_cap_commits:
            b, blobs = B.build_act(act, offline=True)
            new_built.append(b)
            all_blobs.update(blobs)
            continue

        held_vs_meta = (held or {}).get('versions', [])
        tag_days = [t.split('/', 1)[1] for t in existing_tags if t.startswith(slug + '/')]
        git_days = [d for _, d in by_cap_commits.get(slug, []) if d]
        meta_days = [v['in_force'] for v in held_vs_meta]
        last_day = max(meta_days + tag_days + git_days)
        first_held_day = held_vs_meta[0]['in_force'] if held_vs_meta else min(tag_days + git_days)

        older_or_eq = [v for v in vs if v['in_force'] <= last_day]
        newer = [v for v in vs if v['in_force'] > last_day]

        full_chain_supplied = bool(older_or_eq) and older_or_eq[0]['in_force'] == first_held_day and len(older_or_eq) >= len(held_vs_meta)
        held_day_set = set(meta_days or (tag_days + git_days))
        cap_has_issue = False
        for v in older_or_eq:
            if full_chain_supplied and v['in_force'] not in held_day_set:
                cap_has_issue = True
                if not corrections:
                    problems.append(f'{slug} {v["in_force"]}: back-filled version not on main (pass --corrections)')
                continue
            raw = B.open_zip(v['zip']).read(v['member'])
            want, _ = expected_files_of(raw)
            have = C.files_on_day(str(repo), slug, v['in_force'], by_cap_commits.get(slug, []), corr_by_cap.get(slug, []))
            if have != want:
                cap_has_issue = True
                if not corrections:
                    bad = sorted(f for f in set(have) | set(want) if have.get(f) != want.get(f))
                    problems.append(f'{slug} {v["in_force"]}: main differs in {len(bad)} file(s), e.g. {bad[:3]}')

        if cap_has_issue and corrections:
            fixes.extend(plan_cap_corrections(
                repo, slug, f'Cap. {cid}', (held or {}).get('title', ''),
                older_or_eq, by_cap_commits.get(slug, []), corr_by_cap.get(slug, []), reason,
            ))

        if not newer:
            continue
        anchors = [v for v in older_or_eq if v['in_force'] == last_day]
        if not anchors:
            raise SystemExit(
                f'Cap. {cid} ({slug}): new version(s) after {last_day} found, '
                f'but predecessor XML for {last_day} is missing from --sources'
            )
        seen_git = historical_seen_texts(repo, slug)
        b, blobs = build_delta_act(act, anchors[-1], newer, seen_git, (held or {}).get('title', ''))
        ext_built.append(b)
        all_blobs.update(blobs)

    if problems:
        raise SystemExit('main does not match --sources for versions it already holds:\n  ' + '\n  '.join(problems[:40]))

    ext_slugs = {b['act']['slug'] for b in ext_built}
    raw_plan = B.plan_commits(new_built + ext_built)
    plan = [p for p in raw_plan if not (p[4]['kind'] == 'start' and p[4]['b']['act']['slug'] in ext_slugs)]

    summary = {
        'head': head,
        'today': today,
        'new_caps': [b['label'] for b in new_built],
        'extended_caps': [b['label'] for b in ext_built],
        'corrections': len(fixes),
        'law_commits': len(plan),
    }
    if dry_run or (not plan and not fixes):
        summary['main'] = head
        summary['tags_added'] = 0
        return summary

    fi = Appender(repo, head, head_ct)
    for sha in sorted(all_blobs):
        fi.blob(sha, all_blobs[sha])

    for fx in fixes:
        ops: list[tuple[str, str | None]] = []
        for path, raw_b in sorted(fx['files'].items()):
            if raw_b is None:
                ops.append((path, None))
            else:
                bsha = B.blob_id(raw_b)
                fi.blob(bsha, raw_b)
                ops.append((path, bsha))
        fi.commit(B.COMMITTER, B.commit_date(fx['day']), format_correction_message(fx), ops)

    last_idx: dict[tuple[str, str], int] = {}
    order_of: dict[tuple[str, str], str | None] = {}
    for idx, (day, _r, _o, _ai, c) in enumerate(plan):
        if c['kind'] == 'start':
            pairs = [(c['b'], None)]
        elif c['kind'] == 'law':
            pairs = [(b, ch) for b, ch, _k in c['parts']]
        else:
            pairs = [(c['b'], c['ch'])]
        for b, ch in pairs:
            key = (b['act']['slug'], day)
            last_idx[key] = idx
            order_of[key] = b['versions'][0]['order_blob'] if ch is None else ch['order_blob']

    new_tags: dict[str, int | str] = {}
    law_days: dict[tuple, list[tuple[str, int]]] = {}
    for idx, (day, _rank, _o, _ai, c) in enumerate(plan):
        touched: list[tuple[dict, list[str], bool]] = []
        ops = []
        if c['kind'] == 'start':
            b = c['b']
            for key, u in sorted(b['versions'][0]['units'].items()):
                ops.append((f'{b["act"]["slug"]}/{B.file_name(key)}', u['blob']))
            author, msg, trailers = B.start_message(b, day)
            touched.append((b, list(b['versions'][0]['units']), True))
            law = None
        elif c['kind'] == 'law':
            law = c['law']
            author, msg, trailers, _p = B.law_message(c, day)
            for b, ch, keys in c['parts']:
                for k in keys:
                    u = ch['cur']['units'].get(k)
                    ops.append((f'{b["act"]["slug"]}/{B.file_name(k)}', u['blob'] if u else None))
                touched.append((b, keys, False))
        else:
            law = None
            b, ch, keys = c['b'], c['ch'], c['keys']
            author, msg, trailers = {
                'candidates': B.candidate_message,
                'unexplained': B.unexplained_message,
                'unchanged': B.unchanged_message,
            }[c['kind']](c, day)
            for k in keys:
                u = ch['cur']['units'].get(k)
                ops.append((f'{b["act"]["slug"]}/{B.file_name(k)}', u['blob'] if u else None))
            touched.append((b, keys, False))
        for b, _k, _s in touched:
            key = (b['act']['slug'], day)
            if last_idx[key] == idx and order_of[key]:
                ops.append((f'{b["act"]["slug"]}/{B.ORDER_FILE}', order_of[key]))
        message = '\n'.join(msg).rstrip('\n') + '\n\n' + '\n'.join(trailers) + '\n'
        mark = fi.commit(author, B.commit_date(day), message, ops)
        for b, _k, _s in touched:
            tname = f'{b["act"]["slug"]}/{day}'
            if tname not in existing_tags:
                new_tags[tname] = mark
        if law is not None:
            law_days.setdefault(law, []).append((day, mark))

    # Git ref files (`refs/tags/ord/2026-8`) cannot coexist with child paths (`refs/tags/ord/2026-8/2026-11-13`),
    # and published tags are never moved or deleted. If `base_tag` already exists as a ref on `main`, leave it untouched
    # (matching mexico-law/tools/append.py); if `base_tag/<day>` tags are already in use or `len(days) > 1`, add `<day>` tags.
    for law, days in law_days.items():
        base_tag = B.tag_of(law)
        if base_tag in existing_tags:
            continue
        prior_day_tags = [t for t in existing_tags if t.startswith(base_tag + '/')]
        if not prior_day_tags and len(days) == 1:
            new_tags[base_tag] = days[0][1]
        else:
            for day, mark in days:
                dt_tag = f'{base_tag}/{day}'
                if dt_tag not in existing_tags:
                    new_tags[dt_tag] = mark

    docs_files = update_metadata_files(repo, today, prev_manifest, new_built, ext_built, undated)
    sys.path.insert(0, str(HERE.parent / 'gitlaw_common'))
    try:
        from publish_gate import publish_gate
    except ImportError:
        if os.environ.get('GITLAW_PUBLIC_REBUILD') != '1':
            raise SystemExit('publish gate missing: run from lexifina/scripts, or set GITLAW_PUBLIC_REBUILD=1')

        def publish_gate(files):
            return files

    docs_files = publish_gate(docs_files)
    doc_ops: list[tuple[str, str | None]] = []
    for path, raw_b in sorted(docs_files.items()):
        bsha = B.blob_id(raw_b)
        fi.blob(bsha, raw_b)
        doc_ops.append((path, bsha))

    total_appended = len(plan) + len(fixes)
    doc_msg = (
        'Documentation, tables, tools, corpus.json and data/versions.json\n\n'
        f'Appended {total_appended} commit{"s" if total_appended != 1 else ""} to {head[:12]}'
        + (f' ({len(fixes)} correction{"s" if len(fixes) != 1 else ""})' if fixes else '')
        + f'; data read {today}.\nNo law text changes.\n\n'
        f'In-force: {today}\nKind: documentation\n'
    )
    fi.commit(B.COMMITTER, B.commit_date(today), doc_msg, doc_ops)

    for name in sorted(new_tags):
        fi.tag(name, new_tags[name])
    fi.close()

    B.git(repo, 'checkout', '-q', '-f', 'main')
    new_head = B.git(repo, 'rev-parse', 'main').strip()
    if subprocess.run(['git', 'merge-base', '--is-ancestor', head, new_head], cwd=repo).returncode:
        raise SystemExit('internal error: previous main is not an ancestor of new main')

    summary.update({'main': new_head, 'tags_added': len(new_tags)})
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--repo', default=str(B.ROOT.parent / 'hong-kong-law'))
    ap.add_argument('--sources', default=None, help='folder holding the bulk or delta ZIPs (default: next to tools/)')
    ap.add_argument('--today', default=None, help='the build day (default: newest source ZIP mtime)')
    ap.add_argument('--caps', default=None, help='only these Caps., comma-separated')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--corrections', action='store_true',
                    help='append Kind: correction commits where held versions differ instead of stopping')
    ap.add_argument('--reason', default=DEFAULT_REASON, help='Reason trailer for correction commits')
    ap.add_argument('--allow-ahead', action='store_true',
                    help='allow appending onto a local main that is already ahead of origin/main')
    args = ap.parse_args(argv)

    if args.sources:
        B.CACHE = Path(args.sources).resolve()
        os.environ['HK_SOURCES'] = str(B.CACHE)
    today = args.today or B.data_day()
    res = append_repo(
        repo=Path(args.repo).resolve(),
        today=today,
        caps_arg=args.caps,
        dry_run=args.dry_run,
        corrections=args.corrections,
        reason=args.reason,
        allow_ahead=args.allow_ahead,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
