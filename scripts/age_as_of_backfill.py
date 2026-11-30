"""Record where each loaded age came from, for ages loaded by the enrichment loader before it kept that.

estimated_age holds the printed age brought forward to the year it was loaded. This adds three numbers
beside it, from the loader's own ledgers: age_printed (the figure printed in the source), age_source_year
(the year that figure applies to) and age_valid_year (the year estimated_age is valid for). With them the
age can be brought forward again each January and shown with its date.

Ages with no ledger entry (loaded by earlier pipelines) are left alone: their source year is unknown.
Only empty provenance fields on a person whose age still equals the ledger's value are written.

Usage (on the VPS, after taking a backup):
    python3 age_as_of_backfill.py --pb http://127.0.0.1:8090 --env /root/talent_pipeline/.env --ledgers 'ledger-*.jsonl' [--apply]
Without --apply it only reports what it would write.
"""
import argparse
import glob
import json
import sys
from pathlib import Path

from dotenv import dotenv_values

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from talent_ingest import enrichment_load as el  # noqa: E402
from talent_ingest.monthly_load import Writer  # noqa: E402


def candidates(paths):
    """{person_id: (printed, source_year, valid_year, age_after)} from the ledgers, oldest first."""
    found, skipped = {}, 0
    for path in sorted(paths):
        last = {}
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get('op') == 'enrich_facts':
                last[e['id']] = e.get('facts') or {}
            elif e.get('op') == 'enrich_person' and 'estimated_age' in (e.get('after') or {}):
                if (e.get('before') or {}).get('estimated_age') not in (0, None, ''):
                    continue
                used = ((last.get(e['id']) or {}).get('estimated_age') or [None])[0]
                if not used or 'as_of_year_used' not in used:
                    skipped += 1
                    continue
                printed, base, valid = int(used['printed']), int(used['as_of_year_used']), int(e['at'][:4])
                age = printed + (valid - base)
                if age != e['after']['estimated_age']:
                    skipped += 1
                    continue
                found[e['id']] = (printed, base, valid, age)
    return found, skipped


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--pb', required=True)
    ap.add_argument('--env', required=True)
    ap.add_argument('--ledgers', required=True)
    ap.add_argument('--out-ledger', default='ledger-age-as-of.jsonl')
    ap.add_argument('--apply', action='store_true')
    args = ap.parse_args(argv)
    found, skipped = candidates(glob.glob(args.ledgers))
    print(len(found), 'ages traced to a source;', skipped, 'ledger entries could not be matched')
    if not args.apply:
        years = {}
        for printed, base, valid, age in found.values():
            years[base] = years.get(base, 0) + 1
        print('source years:', dict(sorted(years.items())))
        return
    env = dotenv_values(args.env)
    w = Writer(args.pb, env['PB_ADMIN_EMAIL'], env['PB_ADMIN_PASSWORD'], args.out_ledger)
    el.ensure_age_fields(w)
    written = changed = 0
    for pid, (printed, base, valid, age) in found.items():
        rec = w.get('people', pid)
        if rec.get('merged_into') or rec.get('estimated_age') != age or (rec.get('age_valid_year') or 0) > 0:
            changed += 1
            continue
        w.update('people', pid, {'age_printed': printed, 'age_source_year': base, 'age_valid_year': valid}, rec, 'age_as_of')
        written += 1
    print('written', written, '| skipped because the record had changed or already had them', changed)


if __name__ == '__main__':
    main()
