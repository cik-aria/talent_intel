"""Split the relationships graph into small per-person networks for the profile link.

The full graph (var/report_cache/relationships_graph.json, ~18 MB) is what the explorer
needs. Opening one person's network only needs their connections, so this writes
SHARDS (256) files, each holding the networks of the people whose slug hashes to it:

    {"shard": 17, "people": {slug: [[other_slug, type, label, weight], ...]},
     "nodes": {slug: {label, org, role, sector, degree}}}

`nodes` covers every person the shard mentions, so one download draws the network.
The page computes the same hash to fetch one shard (see shard_of in relationships.html).

Output: var/report_cache/relationships_ego/relationships_ego_NNN.json, published to
site_datasets under the same keys.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SHARDS = 256
GRAPH = ROOT / "var" / "report_cache" / "relationships_graph.json"
DATA_JSON = ROOT / "var" / "report_cache" / "data.json"
OUT_DIR = ROOT / "var" / "report_cache" / "relationships_ego"


def shard_of(slug: str) -> int:
    """Same arithmetic as the page: h = h*31 + UTF-16 code unit (JS charCodeAt), kept to 32 bits."""
    data = slug.encode("utf-16-le")
    h = 0
    for i in range(0, len(data), 2):
        h = (h * 31 + (data[i] | data[i + 1] << 8)) & 0xFFFFFFFF
    return h % SHARDS


def shard_key(n: int) -> str:
    return f"relationships_ego_{n:03d}"


def main():
    from talent_ingest.pocketbase import load_report
    from talent_ingest.report_cache import write_dataset

    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    source_report = load_report(DATA_JSON)
    # Neighbour entries only need enough to label a dot and a table row.
    clip = lambda text, n: text if len(text or "") <= n else text[:n - 1].rstrip() + "…"
    nodes = {n["id"]: {"label": n.get("label"), "org": clip(n.get("org") or "", 70), "role": clip(n.get("role") or "", 90),
                       "sector": n.get("sector"), "degree": n.get("degree")} for n in graph["nodes"]}

    links = {slug: [] for slug in nodes}
    for e in graph["edges"]:
        s, t = e["source"], e["target"]
        if s in links:
            links[s].append([t, e["type"], e.get("label", ""), e.get("weight")])
        if t in links:
            links[t].append([s, e["type"], e.get("label", ""), e.get("weight")])

    shards = [{"people": {}, "nodes": {}} for _ in range(SHARDS)]
    for slug, own in links.items():
        shard = shards[shard_of(slug)]
        shard["people"][slug] = own
        for other in [slug] + [link[0] for link in own]:
            if other in nodes:
                shard["nodes"][other] = nodes[other]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sizes = []
    for n, shard in enumerate(shards):
        path = OUT_DIR / f"{shard_key(n)}.json"
        write_dataset(path, {"shard": n, "shards": SHARDS, **shard}, source_report)
        sizes.append(path.stat().st_size)
    print(f"Wrote {SHARDS} network shards to {OUT_DIR}: "
          f"{min(sizes) // 1024}-{max(sizes) // 1024} KB each, {sum(sizes) // 1024 // 1024} MB total")


if __name__ == "__main__":
    main()
