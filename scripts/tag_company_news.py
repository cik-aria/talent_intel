"""Tag each newsroom headline by type with TypeSafe's Jev model, so the company profile can flag
leadership changes. One Choice question per headline; nothing but the headline text and company name
is sent. The key is read from TYPESAFE_API_KEY and never written anywhere.

A tag below 0.6 confidence is recorded as 'other' so a doubtful label is never shown.

Usage:
    python scripts/tag_company_news.py var/company_news.json
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

URL = "https://api.typesafe.ai/v1/systemone"
CRITERIA = {
    "leadership_change": "The headline announces an appointment, resignation, retirement, succession or change of a director, chairman, chief executive or other senior executive.",
    "results": "The headline reports financial results, earnings, dividends, a rating or a financial position.",
    "deal": "The headline announces an acquisition, disposal, contract, project award, partnership, joint venture or investment.",
    "other": "Anything else: products and launches, events, sponsorship, awards, community activity, notices.",
}
LABELS = {"leadership_change": "Leadership change", "results": "Results", "deal": "Deal or contract", "other": "Other"}
MIN_CONFIDENCE = 0.6


def tag(key, company, title):
    body = {"model": "jev-latest", "state": {"company": company, "headline": title},
            "questions": {"kind": {"type": "choice", "instructions": "What kind of announcement is `headline`?", "criteria": CRITERIA}}}
    for _ in range(4):
        r = requests.post(URL, headers={"Authorization": "Bearer " + key}, json=body, timeout=60)
        if r.status_code == 200:
            a = r.json()["answers"]["kind"]
            return (a["choice"] if a.get("confidence", 0) >= MIN_CONFIDENCE else "other"), round(a.get("confidence", 0), 2)
        if r.status_code not in (429, 503, 529):
            break
    return "other", 0.0


def main(path):
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        sys.exit("TYPESAFE_API_KEY is not set")
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    jobs = [(org, item) for org, e in data.items() for item in e.get("items", []) if "tag" not in item]
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda j: tag(key, data[j[0]].get("name", ""), j[1]["title"]), jobs))
    for (org, item), (label, conf) in zip(jobs, results):
        item["tag"], item["tag_confidence"] = label, conf
    Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    counts = {}
    for _, item in jobs:
        counts[item["tag"]] = counts.get(item["tag"], 0) + 1
    print(f"{len(jobs)} headlines tagged:", counts)


if __name__ == "__main__":
    main(sys.argv[1])
