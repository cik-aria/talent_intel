"""List likely duplicate person records for human review. Read-only; merges nothing.

Reads a verified PocketBase snapshot and groups people whose names normalise to the same key
(honorifics, ranks, bin/binti and Haji removed), or where one name's words are contained in the
other's and the two share an organisation. Each group carries the evidence a reviewer needs:
organisations, current titles, ages and honorifics.

    python scripts/find_duplicate_people.py --snapshot D:/git/solutions/talent_pipeline/var/pb_cache/latest.json \
        --out var/duplicates/duplicates.json
"""
import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.artifacts import atomic_json  # noqa: E402
from talent_ingest.general_reader.diff import loose_key, person_key  # noqa: E402
from talent_ingest.identity import normalize  # noqa: E402
from talent_ingest.pocketbase import load_snapshot  # noqa: E402


def org_resolver(organisations):
    """Map a role's free-text organisation to an org_id when it names exactly one organisation."""
    names = {}
    for org in organisations:
        for name in (org.get('name'), org.get('full_name')):
            if name:
                names.setdefault(normalize(name), set()).add(org['org_id'])

    def resolve(text):
        text = normalize(text or '')
        hits = set(names.get(text, set()))
        if not hits:
            for name, ids in names.items():
                if len(name) >= 10 and f' {name} ' in f' {text} ':
                    hits |= ids
        return next(iter(hits)) if len(hits) == 1 else None
    return resolve


def org_keys(person, resolve):
    keys = set()
    for role in person.get('roles') or []:
        if role.get('org_id'):
            keys.add(role['org_id'])
        elif role.get('organization'):
            keys.add(resolve(role['organization']) or 'text:' + normalize(role['organization']))
    return keys


def current_titles(person):
    return sorted({f"{r.get('role_title')} @ {r.get('organization') or r.get('org_id')}"
                   for r in person.get('roles') or [] if r.get('is_current') is True})


def summary(person):
    return {'id': person['id'], 'full_name': person.get('full_name'), 'honorifics': person.get('honorifics'),
            'preferred_name': person.get('preferred_name'), 'estimated_age': person.get('estimated_age'),
            'current_primary': f"{person.get('current_primary_role') or ''} @ {person.get('current_primary_org') or ''}",
            'current_roles': current_titles(person), 'role_count': len(person.get('roles') or []),
            'is_manually_edited': person.get('is_manually_edited')}


def find_groups(people, organisations):
    resolve = org_resolver(organisations)
    by_id = {p['id']: p for p in people}
    keyed = {p['id']: loose_key(person_key(p.get('full_name', ''))) for p in people}
    orgs = {p['id']: org_keys(p, resolve) for p in people}
    pairs = {}

    by_loose = defaultdict(list)
    for pid, key in keyed.items():
        if key:
            by_loose[key].append(pid)
    for ids in by_loose.values():
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                pairs[tuple(sorted((a, b)))] = 'same_name'

    # Word-subset names at a shared organisation ("Mohd Zuki Ali" / "Mohd Ali"), and a preferred
    # name that equals another record's name ("Chung Cheng Chan" preferred "Reagan Chan").
    by_org = defaultdict(set)
    for pid, keys in orgs.items():
        for k in keys:
            by_org[k].add(pid)
    for members in by_org.values():
        members = sorted(members)
        if len(members) > 400:
            continue
        for i, a in enumerate(members):
            ta = set(keyed[a].split())
            for b in members[i + 1:]:
                pair = tuple(sorted((a, b)))
                if pair in pairs:
                    continue
                tb = set(keyed[b].split())
                small, large = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
                if len(small) >= 2 and small < large:
                    pairs[pair] = 'name_contained'
    for p in people:
        pref = loose_key(person_key(p.get('preferred_name') or ''))
        if pref and pref != keyed[p['id']]:
            for other in by_loose.get(pref, []):
                if other != p['id']:
                    pairs.setdefault(tuple(sorted((p['id'], other))), 'preferred_name')

    # Union pairs into groups.
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        parent[find(a)] = find(b)
    groups = defaultdict(set)
    for a, b in pairs:
        groups[find(a)].update((a, b))

    out = []
    for members in groups.values():
        members = sorted(members)
        reasons = sorted({pairs[p] for p in pairs if p[0] in members and p[1] in members})
        shared = set.intersection(*(orgs[m] for m in members))
        any_shared = any(orgs[a] & orgs[b] for i, a in enumerate(members) for b in members[i + 1:])
        ages = {by_id[m].get('estimated_age') for m in members if by_id[m].get('estimated_age')}
        age_conflict = bool(ages) and max(ages) - min(ages) > 6
        distinctive = min(len(keyed[m].split()) for m in members) >= 3
        if 'same_name' in reasons and any_shared and not age_conflict:
            confidence = 'high'
        elif not age_conflict and (any_shared or ('same_name' in reasons and distinctive)):
            confidence = 'medium'
        else:
            confidence = 'low'
        out.append({'confidence': confidence, 'reasons': reasons, 'shared_organisations': sorted(shared),
                    'any_shared_organisation': any_shared, 'age_conflict': age_conflict,
                    'people': [summary(by_id[m]) for m in members]})
    rank = {'high': 0, 'medium': 1, 'low': 2}
    return sorted(out, key=lambda g: (rank[g['confidence']], -len(g['people']), g['people'][0]['full_name'] or ''))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--snapshot', required=True)
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    snapshot = load_snapshot(Path(args.snapshot))
    groups = find_groups(snapshot['collections']['people'], snapshot['collections']['organisations'])
    atomic_json(Path(args.out), {'pb_snapshot_sha256': snapshot['sha256'], 'pb_snapshot_fetched_at': snapshot['fetched_at'],
                                 'groups': groups})
    counts = defaultdict(int)
    for g in groups:
        counts[g['confidence']] += 1
    print(f"{len(groups)} groups ({dict(counts)}), {sum(len(g['people']) for g in groups)} records")


if __name__ == '__main__':
    main()
