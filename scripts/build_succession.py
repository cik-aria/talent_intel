"""
build_succession.py — Successor candidates per incumbent / key role.

Reads the PocketBase-derived report cache (var/report_cache/data.json) and, for every current
Chairman / Group-CEO / MD / President incumbent, ranks candidate successors
and assigns each a readiness horizon (Ready-now / 1-2 yrs / 3-5 yrs).

Seniority comes from `career_stage` (99% coverage), role-suitability flags and
role seniority.

Retirement risk needs the incumbent's age; without one it is "Unknown", not Low.
Ex-officio seats (held by virtue of another office) are not succession roles, and a
chairman or CEO seat keeps one holder: when several people are recorded in the same
seat, the most recently appointed is kept and the rest are listed in `seat_conflicts`
for review.

Output: var/report_cache/succession.json  (consumed by public/succession.html)

Usage:
    python scripts/build_succession.py
    python scripts/build_succession.py --top 8 --min-score 35
"""

import argparse
import json
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

ROOT       = Path(__file__).resolve().parent.parent
DATA_JSON  = ROOT / "var" / "report_cache" / "data.json"
OUT_JSON   = ROOT / "var" / "report_cache" / "succession.json"

THIS_YEAR  = datetime.now().year

# Seniority / scoring tables

CAREER_RANK = {
    "Pinnacle": 5, "Portfolio": 4, "Senior Executive": 3,
    "Executive": 2, "Mid-career": 1, "": 2,
}
AVAIL_PTS = {
    "High": 12, "Medium": 9, "Med-Low": 6, "Limited": 4,
    "Low": 3, "Very Low": 1, "None": 0, "": 3,
}

# Age-appropriateness by role kind. A successor must be able to serve a
# meaningful term, so candidates above HARD_MAX are dropped entirely, and
# only those within the READY band (and younger than the incumbent) can be
# flagged "Ready-now". Chairman roles tolerate older candidates than CEO/MD.
HARD_MAX_AGE  = {"ceo": 63, "chairman": 71, "board": 70}
READY_MAX_AGE = {"ceo": 60, "chairman": 69, "board": 67}
# Minimum credible age and ideal band per role kind. Chairmen/board directors
# skew older (gravitas, track record); CEOs can step up younger. Below MIN_AGE
# a candidate is at best a long-term prospect; well below it they're excluded.
MIN_AGE   = {"ceo": 42, "chairman": 48, "board": 45}
IDEAL_AGE = {"ceo": (48, 60), "chairman": (55, 69), "board": (50, 67)}

# Sector classification (compact; mirrors build_relationships)


def current_age(p):
    """estimated_age is valid for age_valid_year (the year it was loaded or printed for); bring it forward to this year.
    Ages with no recorded year are used as stored."""
    age = p.get("estimated_age") or 0
    valid = p.get("age_valid_year") or 0
    return age + (date.today().year - valid) if age and valid and valid < date.today().year else age


def classify_sector(org: str) -> str:
    o = (org or "").lower()
    if not o:
        return "other"
    table = [
        ("banking",      ("bank", "rhb", "cimb", "maybank", "ambank", "alliance", "affin",
                          "hong leong", "public bank", "ocbc", "hsbc", "uob", "bsn", "agrobank")),
        ("insurance",    ("insurance", "takaful", "assurance", "allianz", "great eastern",
                          "etiqa", "prudential", "aia ", "axa ")),
        ("glc",          ("khazanah", "pnb", "kwsp", "kwap", "ltat", "tabung haji", "permodalan",
                          "jcorp", "ekovest", "sedc", "pkns", "sime darby", "ytl", "uem ",
                          "boustead", "petronas", "tnb ", "tenaga", "telekom malaysia", "axiata",
                          "celcom", "maxis", "digi")),
        ("conglomerate", ("genting", "mr d.i.y", "top glove", "press metal", "ioi ",
                          "kuala lumpur kepong", "hartalega", "supermax", "qsr", "berjaya")),
        ("tech",         ("digital", "tech", "mimos", "mdec", "skmm", "cybersecurity", "communications")),
        ("government",   ("ministry", "kementerian", "jabatan", "agency", "perbadanan", "lembaga",
                          "suruhanjaya", "commission", "authority", "council")),
        ("education",    ("university", "universiti", "institut", "college", "school", "research")),
        ("healthcare",   ("hospital", "medical", "health", "pharmaniaga")),
        ("plantation",   ("plantation", "felda", "felcra", "sawit", "estate")),
        ("property",     ("property", "real estate", "land", "sunrise", "i&p", "guocoland")),
        ("aviation",     ("aviation", "airport", "airlines", "mas ", "airasia", "firefly")),
        ("media",        ("media", "tv ", "broadcast", "astro", "rtm", "edge", "star ", "nst", "bernama")),
    ]
    for sector, kws in table:
        if any(k in o for k in kws):
            return sector
    return "other"

# Sector adjacency groups — same group = "adjacent" experience
SECTOR_GROUPS = {
    "finance":  {"banking", "insurance", "glc"},
    "industry": {"conglomerate", "plantation", "property", "aviation"},
    "public":   {"government", "education", "healthcare"},
    "media_tech": {"tech", "media"},
}

def _sector_group(sector: str) -> str:
    for g, members in SECTOR_GROUPS.items():
        if sector in members:
            return g
    return "other"

def normalise_org(org: str) -> str:
    if not org:
        return ""
    org = re.sub(r"\s+(Berhad|Bhd|Sdn\.?\s*Bhd\.?|Group|Holdings?|Corporation|Corp\.?|Ltd\.?|Inc\.?|Plc\.?)$",
                 "", org.strip(), flags=re.IGNORECASE).strip()
    return re.sub(r"\s+", " ", org).lower()

# Role kind detection

_CEO_KW   = ("chief executive", " ceo", "group ceo", "group managing director",
             "managing director", "president", "director general", "director-general",
             "governor")
_NOT_TOP  = ("deputy", "vice president", "vice-president", "senior vice", "assistant",
             "acting")  # disqualify from being an *incumbent* (they're successors)
# Non-executive / independent board seats (succession for board directorships).
_BOARD_KW = ("non-executive director", "non executive director", "independent director",
             "independent non-executive", "non-independent non-executive",
             "senior independent", "commissioner", "trustee", "board member")

def role_kind(title: str, for_incumbent: bool = False) -> str | None:
    t = (title or "").lower()
    if for_incumbent and any(x in t for x in _NOT_TOP):
        return None
    if ("chairman" in t or "chairwoman" in t or re.search(r"\bchair\b", t)) and not \
            re.search(r"committee|\bnrc\b|\bexco\b|\barc\b|\bbrc\b|\brmc\b", t):
        return "chairman"
    if any(k in t for k in _CEO_KW):
        # "president" alone is noisy; require it not be a junior president variant
        if "president" in t and not any(k in t for k in _CEO_KW if k != "president"):
            if any(x in t for x in ("vice", "assistant", "deputy")):
                return None
        return "ceo"
    if for_incumbent and any(k in t for k in _BOARD_KW):
        return "board"
    return None

ROLE_LABEL = {"chairman": "Chairman", "ceo": "Group CEO / MD", "board": "Board Director (NED)"}

# Seats that go with another office, so there is no successor to plan for: Khazanah's
# chair is held by the Prime Minister. Board seats marked ex-officio are skipped too.
# (A CEO who sits on the board ex officio is still a CEO seat.)
EX_OFFICIO_SEATS = (("chairman", re.compile(r"^khazanah nasional")),)
_EX_OFFICIO = re.compile(r"ex[- ]?officio", re.I)

# The organisation's top seat, not a unit head or a title that only mentions the chair:
# "Managing Director, Global Markets", "CEO, <subsidiary>", "Co-Chief Executive",
# "Executive Vice Chairman" or "Chairman's Office" are not the Chairman / Group CEO seat.
_NOT_SEAT = re.compile(r"\bco[- ]?(chief|ceo)|vice[- ]chair|past chair|former|chairman'?s office|"
                       r"office of the chair|special advis|subsidiary|\bbranch\b|\bdivision\b|\bregional\b|"
                       r"\bregion\b|\bunit\b|head of|country head")
# Words that make a comma qualifier part of the seat ("Chairman, Independent Non-Executive
# Director", "Group MD / CEO, Executive Director") rather than naming a unit.
_SEAT_QUALIFIER = re.compile(r"director|executive|officer|\bceo\b|president|board|member|chair")

def is_top_seat(title: str, kind: str) -> bool:
    t = clean_text(title).lower()
    if kind not in ("chairman", "ceo"):
        return True
    if _NOT_SEAT.search(t.replace("’", "'")):
        return False
    if kind == "ceo" and "," in t:
        qualifier = t.split(",", 1)[1]
        if not _SEAT_QUALIFIER.search(qualifier):
            return False
    return True

def is_ex_officio(kind: str, person: dict) -> bool:
    org = (person.get("current_primary_org") or "").strip().lower()
    if any(kind == k and rx.search(org) for k, rx in EX_OFFICIO_SEATS):
        return True
    return kind in ("chairman", "board") and bool(_EX_OFFICIO.search(person.get("current_primary_role") or ""))

_ZERO_WIDTH = re.compile(r"[\u200B-\u200D\u2060\uFEFF]")

def clean_text(value) -> str:
    return re.sub(r"\s+", " ", _ZERO_WIDTH.sub("", str(value or ""))).strip()

def seat_since(person: dict, kind: str) -> int:
    """Year the person took up their current primary seat (0 if not recorded)."""
    org = normalise_org(person.get("current_primary_org", ""))
    years = [r.get("year_from") for r in person.get("roles", [])
             if r.get("is_current") and isinstance(r.get("year_from"), int)
             and normalise_org(r.get("organization", "")) == org
             and role_kind(r.get("role_title", ""), for_incumbent=True) == kind]
    return max(years) if years else 0

# Candidate features

def candidate_sectors(p: dict) -> set:
    cached = p.get("_secs")
    if cached is not None:
        return cached
    secs = set()
    for r in p.get("roles", []):
        secs.add(classify_sector(r.get("organization", "")))
    secs.add(classify_sector(p.get("current_primary_org", "")))
    secs.discard("other")
    p["_secs"] = secs   # memoise — reused across every incumbent comparison
    return secs

def candidate_orgs(p: dict) -> set:
    """Normalised set of every org this person has been associated with."""
    cached = p.get("_orgs")
    if cached is not None:
        return cached
    orgs = {normalise_org(r.get("organization", "")) for r in p.get("roles", [])}
    orgs.add(normalise_org(p.get("current_primary_org", "")))
    orgs.discard("")
    p["_orgs"] = orgs
    return orgs

# Domain / industry relevance
# Canonical domains used to match a candidate's *actual industry experience*
# (industry_experience + org_industry, ~97% populated) against the incumbent's
# domain — the core "relevant experience" signal, far finer than sector buckets.
DOMAIN_KW = {
    "finance":      ["bank", "financ", "invest", "insurance", "takaful", "asset manage",
                     "private equity", "capital market", "fund", "wealth", "securities",
                     "accounting", "audit", "treasury", "credit", "stock exchange", "bursa"],
    "energy":       ["oil", "gas", "petroleum", "energy", "power", "utilit", "electric",
                     "renewable", "solar"],
    "plantation":   ["plantation", "palm", "agricultur", "agribusiness", "rice", "estate",
                     "sawit", "commodit", "forestry"],
    "property":     ["property", "real estate", "construction", "reit", "housing", "township"],
    "infrastructure":["infrastructure", "engineer"],
    "telco_tech":   ["telecommunication", "telco", "technolog", "digital", "software",
                     "semiconductor", "information technology", "ict", "cyber", "electronics",
                     "communications"],
    "manufacturing":["manufactur", "industrial", "automotive", "glove", "chemical", "steel",
                     "cement", "packaging", "textile"],
    "healthcare":   ["health", "pharma", "medical", "hospital", "biotech"],
    "consumer_retail":["consumer", "retail", "fmcg", "trading", "food", "beverage",
                     "hospitality", "tourism", "leisure", "commerce", "gaming"],
    "transport_logistics":["aviation", "airline", "airport", "port", "logistic", "shipping",
                     "transport", "rail", "maritime"],
    "government":   ["government", "ministry", "regulat", "civil service", "public sector",
                     "public administration", "state development", "statutory", "authority",
                     "federal", "municipal", "zakat"],
    "media":        ["media", "broadcast", "publish", "printing", "advertising", "entertainment"],
    "education":    ["education", "universit", "academ", "training", "higher learning"],
    "legal_prof":   ["legal", "judiciary", "consulting", "professional services"],
    "conglomerate": ["conglomerate", "diversified"],
}

def _clean_industry(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"\(.*?\)", "", t)                      # drop "(10)", "(variable)"
    t = re.sub(r"\b\d+\s*(yrs?|years?)?\b", "", t)     # drop "30yrs", "20"
    t = re.sub(r"\bvariable\b", "", t)
    return t.strip(" ,;")

def canon_domains(text: str) -> set:
    c = _clean_industry(text)
    if not c:
        return set()
    return {dom for dom, kws in DOMAIN_KW.items() if any(k in c for k in kws)}

def person_domains(p: dict) -> set:
    """Canonical domains from a person's industry_experience + org_industry. Memoised."""
    cached = p.get("_doms")
    if cached is not None:
        return cached
    doms = set()
    for t in (p.get("industry_experience") or []):
        doms |= canon_domains(t)
    doms |= canon_domains(p.get("org_industry", ""))
    doms |= canon_domains(p.get("current_primary_org", ""))   # org name often carries domain
    p["_doms"] = doms
    return doms

_DOMAIN_LABEL = {
    "finance": "finance/banking", "energy": "energy", "plantation": "plantation/agri",
    "property": "property", "infrastructure": "infrastructure/engineering",
    "telco_tech": "telco/technology", "manufacturing": "manufacturing", "healthcare": "healthcare",
    "consumer_retail": "consumer/retail", "transport_logistics": "transport/logistics",
    "government": "government/public", "media": "media", "education": "education",
    "legal_prof": "legal/professional", "conglomerate": "conglomerate",
}

# Adjacency clusters — domains that share talent pools / transferable leadership
# (e.g. a finance leader credibly chairs property or conglomerate boards). Used
# for partial relevance credit when there's no exact domain match.
DOMAIN_CLUSTER = {
    "finance": "capital", "property": "capital", "infrastructure": "capital",
    "energy": "industrial", "manufacturing": "industrial", "plantation": "industrial",
    "transport_logistics": "industrial",
    "consumer_retail": "consumer", "media": "consumer", "telco_tech": "consumer",
    "government": "public", "education": "public", "healthcare": "public",
    "legal_prof": "prof",
    # "conglomerate" is intentionally omitted — handled as a universal connector.
}

def _clusters(doms: set) -> set:
    return {DOMAIN_CLUSTER[d] for d in doms if d in DOMAIN_CLUSTER}


def retirement_risk(p: dict) -> str:
    age = current_age(p)
    tenure = p.get("years_in_current_role") or 0
    if not age:
        return "Unknown"   # 0 means the age was never recorded
    base = "Low"
    if age >= 64:
        base = "High"
    elif age >= 58:
        base = "Medium"
    if base == "Medium" and tenure >= 10:
        base = "High"
    if base == "Low" and (age >= 56 and tenure >= 12):
        base = "Medium"
    return base

# Justification prose

def build_justification(cand, kind, horizon, *, internal, shared_domains, direct_sector,
                        adj_sector, inc_sector, age, avail, rl, inc_name, inc_age):
    """Compose a readable, defensible rationale sentence for this candidate."""
    lead = {
        "Ready-now": "Credible to step in now",
        "1-2 yrs":   "A near-term (1–2 year) development candidate",
        "3-5 yrs":   "A longer-term (3–5 year) prospect",
    }[horizon]

    pos = []
    if internal:
        pos.append("already sits inside the organisation")
    if kind == "chairman":
        if cand.get("is_chairman"):       pos.append("chairs another board")
        elif cand.get("is_board_member") or cand.get("is_ne_director"):
            pos.append("is a sitting board director")
        elif cand.get("is_csuite"):       pos.append("is a board-capable C-suite executive")
    elif kind == "ceo":
        if cand.get("is_csuite"):         pos.append("is a current C-suite executive")
        elif cand.get("career_stage") in ("Pinnacle", "Portfolio"):
            pos.append("is a senior-executive bench leader")
    else:  # board
        if cand.get("is_chairman") or cand.get("is_board_member") or cand.get("is_ne_director"):
            pos.append("is an experienced board director")
        elif cand.get("is_csuite"):       pos.append("is a C-suite executive ready for a board seat")

    # Relevant-experience clause — the heart of the match.
    if shared_domains:
        labels = [_DOMAIN_LABEL.get(d, d) for d in sorted(shared_domains)][:3]
        pos.append(f"with directly relevant {', '.join(labels)} experience")
    elif direct_sector:
        pos.append(f"with {inc_sector}-sector experience")
    elif adj_sector:
        pos.append("with adjacent-sector experience")
    nb = (cand.get("num_current_boards") or 0) + (cand.get("num_past_boards") or 0)
    if kind in ("chairman", "board") and nb >= 3:
        pos.append(f"and {nb} board appointments")

    body = ", ".join(pos) if pos else "a senior leader in the cohort"

    runway = ""
    if age:
        margin = (inc_age - age) if inc_age else None
        qual = "ample" if age <= 55 else ("sufficient" if age <= READY_MAX_AGE[kind] else "limited")
        runway = f" At {age}{f' (vs incumbent {inc_age})' if inc_age else ''}, runway to serve is {qual}."

    availability = ""
    if avail in ("High", "Medium"):
        availability = f" Availability is {avail.lower()}."
    elif avail in ("Very Low", "None"):
        availability = " Likely committed elsewhere (low availability)."

    caveat = ""
    if rl == "medium":
        caveat = " Caveat: a medium risk flag warrants review before shortlisting."
    elif rl == "high":
        caveat = " Caveat: a high risk flag — verify thoroughly before considering."

    return f"{lead}: {body}.{runway}{availability}{caveat}"


# Scoring

def score_candidate(cand: dict, kind: str, inc_sector: str, inc_org_norm: str, inc_age: int,
                    inc_domains: set | None = None, inc_skills: set | None = None,
                    inc_name: str = ""):
    """Return (score, horizon, rationale[], justification) or None if not credible.

    The match is driven by RELEVANT EXPERIENCE & FIT: the candidate's actual
    industry domains (from industry_experience + org_industry) matched against
    the incumbent's domain, their functional role fit, and internal-org status.
    Generic seniority is only a modest baseline so relevance drives the ranking.
    """
    inc_domains = inc_domains or set()
    rationale = []
    rank = CAREER_RANK.get(cand.get("career_stage", ""), 2)

    # Base seniority (max 20) — modest, so relevance/fit drive the ranking
    score = rank * 4
    if rank >= 5:
        rationale.append("Pinnacle-stage leader")
    elif rank >= 3:
        rationale.append(f"{cand.get('career_stage')} tier")

    # Internal candidate — same organisation as the incumbent (max 18)
    internal = bool(inc_org_norm and inc_org_norm in candidate_orgs(cand))
    if internal:
        score += 18
        rationale.insert(0, "Internal candidate (same organisation)")

    # Functional fit (max ~18)
    if kind == "chairman":
        if cand.get("is_chairman"):
            score += 18; rationale.append("Already serves as a Chairman")
        elif cand.get("is_board_member") or cand.get("is_ne_director"):
            score += 12; rationale.append("Sitting board director / NED")
        elif cand.get("is_csuite"):
            score += 7;  rationale.append("C-suite executive (board-capable)")
    elif kind == "ceo":
        if cand.get("is_csuite"):
            score += 18; rationale.append("Current C-suite executive")
        elif rank >= 4:
            score += 10; rationale.append("Senior executive bench")
    else:  # board (NED)
        if cand.get("is_chairman") or cand.get("is_board_member") or cand.get("is_ne_director"):
            score += 18; rationale.append("Experienced board director")
        elif cand.get("is_csuite"):
            score += 11; rationale.append("C-suite executive ready for a board seat")
        elif rank >= 4:
            score += 6;  rationale.append("Senior executive bench")

    # Relevant experience & fit (dominant signal, max ~30)
    # Primary: exact overlap of the candidate's real industry domains with the
    # incumbent's. Then transferable (shared talent-pool) experience across
    # adjacent clusters or a diversified conglomerate background. Last: the
    # coarse sector bucket.
    cdoms = person_domains(cand)
    shared_domains = cdoms & inc_domains
    adj_domain = (not shared_domains) and bool(_clusters(cdoms) & _clusters(inc_domains))
    has_conglomerate = (not shared_domains) and ("conglomerate" in cdoms) and bool(inc_domains)
    csecs = candidate_sectors(cand)
    direct_sector = inc_sector in csecs
    adj_sector = (not direct_sector) and (_sector_group(inc_sector) in {_sector_group(s) for s in csecs})

    if shared_domains:
        score += min(16 + 7 * (len(shared_domains) - 1), 30)
        labels = [_DOMAIN_LABEL.get(d, d) for d in sorted(shared_domains)][:3]
        rationale.append("Relevant experience: " + ", ".join(labels))
    elif adj_domain:
        score += 11; rationale.append("Transferable cross-industry experience")
    elif has_conglomerate:
        score += 8;  rationale.append("Diversified conglomerate background")
    elif direct_sector:
        score += 8;  rationale.append(f"{inc_sector.title()}-sector experience")
    elif adj_sector:
        score += 4;  rationale.append("Adjacent-sector experience")

    # Skills alignment with the incumbent (light, max 6)
    if inc_skills:
        cskills = {s.lower().strip() for s in (cand.get("core_skills") or []) if s and s.lower() != "none"}
        shared_skills = cskills & inc_skills
        if shared_skills:
            score += min(2 * len(shared_skills), 6)

    # Availability (max 12) — cohort skews "low", so this only nudges
    score += AVAIL_PTS.get(cand.get("availability_normalized", ""), 3)

    # Experience (max 6)
    yrs = cand.get("years_total_experience") or 0
    score += min(yrs / 7.0, 6)

    # Board breadth for board-type roles (max 6)
    if kind in ("chairman", "board"):
        nb = (cand.get("num_current_boards") or 0) + (cand.get("num_past_boards") or 0)
        score += min(nb * 1.5, 6)

    # Relevance gate
    # Don't suggest someone with no connection to the role: require either an
    # internal tie, a matched industry domain, or (fallback) sector overlap.
    # Lenient by design — the ranking, not exclusion, does the heavy lifting.
    if not (internal or shared_domains or adj_domain or has_conglomerate or direct_sector or adj_sector):
        return None

    # Risk penalty
    rl = (cand.get("risk_level") or "").lower()
    if rl == "high":
        score -= 25; rationale.append("⚠ High risk flag")
    elif rl == "medium":
        score -= 10; rationale.append("Medium risk flag")

    # Age-appropriateness
    # A successor must be able to serve a meaningful term and should not be the
    # same age as — or older than — the incumbent they would replace.
    age      = current_age(cand)
    hard_max = HARD_MAX_AGE[kind]
    ready_max = READY_MAX_AGE[kind]
    min_age  = MIN_AGE[kind]
    lo, hi   = IDEAL_AGE[kind]

    if age:
        # Hard gate: too old to be a credible successor for this kind of role.
        if age > hard_max:
            return None
        # Can't "succeed" someone your own age or older — must be younger.
        if inc_age and age >= inc_age:
            return None
        # Far below the role's typical age (esp. chairman/board) — not credible.
        if kind in ("chairman", "board") and age < min_age - 6:
            return None
        if age < min_age:
            score -= 15  # below typical age for this role — long-term prospect only
            rationale.append(f"Age {age} — below typical {ROLE_LABEL[kind]} age")
        elif lo <= age <= hi:
            score += 4;  rationale.append(f"Age {age} — age-appropriate for the role")
        elif age > ready_max:
            score -= 10  # capable but limited runway — grooming/interim only

    score = max(0, min(100, round(score)))

    # Horizon by profile + age, not by absolute score
    board_fn = cand.get("is_chairman") or cand.get("is_board_member") or cand.get("is_ne_director")
    strong_fn = (kind == "chairman" and board_fn) or \
                (kind == "ceo" and cand.get("is_csuite")) or \
                (kind == "board" and (board_fn or cand.get("is_csuite")))
    # ready_level = candidate already operates AT this level (not merely senior),
    # so Ready-now stays scarce and meaningful.
    cand_kind = role_kind(cand.get("current_primary_role", ""))   # chairman|ceo|None
    ready_level = (kind == "chairman" and cand.get("is_chairman")) or \
                  (kind == "ceo" and (cand_kind == "ceo" or (internal and cand.get("is_csuite")))) or \
                  (kind == "board" and board_fn)
    high_risk = rl == "high"

    # Ready-now requires a *known*, age-appropriate profile: at or above the
    # role's minimum age, within the ready band, and younger than the incumbent.
    age_ready = bool(age) and min_age <= age <= ready_max and (not inc_age or age <= inc_age - 2)
    # Long-horizon (3-5 yr) prospects should skew younger — an older candidate
    # would age out of the role before maturing into it.
    age_emerging = (not age) or age <= ready_max

    # Ready-now is the scarce, high-confidence tier: needs a *real* relevance tie
    # (internal or matched industry domain — not just a coarse sector), top tier,
    # functional fit, age-appropriate runway, clean risk, and a high score.
    strong_relevance = bool(internal or shared_domains)
    if strong_relevance and ready_level and strong_fn and age_ready and not high_risk and score >= 70:
        horizon = "Ready-now"
    elif (strong_relevance or direct_sector or adj_sector or strong_fn) and rank >= 3 and not high_risk:
        horizon = "1-2 yrs"
    elif score >= 30 and age_emerging:
        horizon = "3-5 yrs"
    else:
        return None

    avail = cand.get("availability_normalized", "")
    justification = build_justification(
        cand, kind, horizon, internal=bool(internal), shared_domains=shared_domains,
        direct_sector=direct_sector, adj_sector=adj_sector, inc_sector=inc_sector,
        age=age, avail=avail, rl=rl, inc_name=inc_name, inc_age=inc_age,
    )
    return score, horizon, rationale[:4], justification


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=8, help="Max successors per chair/CEO role")
    ap.add_argument("--top-board", type=int, default=6, help="Max successors per board seat")
    ap.add_argument("--min-score", type=int, default=30)
    args = ap.parse_args()

    if not DATA_JSON.exists():
        raise SystemExit(f"ERROR: {DATA_JSON} not found — run build_data.py first")

    import sys
    sys.path.insert(0,str(ROOT))
    from talent_ingest.pocketbase import load_report
    data = load_report(DATA_JSON)
    people = data.get("people", [])
    print(f"Loaded {len(people)} people from data.json")

    # Drop name-collision records (namesake conflations) entirely — they distort
    # both incumbents and the candidate pool.
    before = len(people)
    people = [p for p in people if not p.get("is_collision")]
    if before != len(people):
        print(f"Excluded {before - len(people)} name-collision records")

    # Identify incumbents (current top role), grouped by (org, kind)
    incumbents = []
    ex_officio = not_seat = 0
    for p in people:
        kind = role_kind(p.get("current_primary_role", ""), for_incumbent=True)
        if kind and not is_top_seat(p.get("current_primary_role", ""), kind):
            not_seat += 1
        elif kind and is_ex_officio(kind, p):
            ex_officio += 1
        elif kind:
            incumbents.append((kind, p))
    if ex_officio:
        print(f"Skipped {ex_officio} ex-officio seat(s)")
    if not_seat:
        print(f"Skipped {not_seat} unit-head / non-seat titles (not the organisation's chairman or CEO)")

    # A chairman or CEO seat has one holder. Keep the most recently appointed (then the
    # most recently updated record); list the others for review.
    seats = defaultdict(list)
    for kind, p in incumbents:
        if kind in ("chairman", "ceo"):
            seats[(kind, p.get("current_primary_org_id") or normalise_org(p.get("current_primary_org", "")))].append(p)
    dropped, seat_conflicts = set(), []
    for (kind, _), holders in seats.items():
        if len(holders) < 2:
            continue
        holders.sort(key=lambda h: (seat_since(h, kind), h.get("last_updated") or "", h.get("id") or ""), reverse=True)
        kept, rest = holders[0], holders[1:]
        dropped.update(h.get("id") for h in rest)
        seat_conflicts.append({
            "role": ROLE_LABEL[kind], "org": clean_text(kept.get("current_primary_org", "")),
            "kept": {"id": kept.get("id"), "name": clean_text(kept.get("full_name")), "since": seat_since(kept, kind) or None},
            "also_recorded": [{"id": h.get("id"), "name": clean_text(h.get("full_name")),
                               "since": seat_since(h, kind) or None} for h in rest],
        })
    incumbents = [(k, p) for k, p in incumbents if not (k in ("chairman", "ceo") and p.get("id") in dropped)]
    if seat_conflicts:
        print(f"Seat conflicts: {len(seat_conflicts)} chairman/CEO seats had more than one holder; "
              f"kept the most recent, {len(dropped)} listed for review")
    by_kind = defaultdict(int)
    for k, _ in incumbents:
        by_kind[k] += 1
    print(f"Found {len(incumbents)} incumbent roles: {dict(by_kind)}")

    out_roles = []
    horizon_tally = defaultdict(int)

    for kind, inc in incumbents:
        inc_sector   = classify_sector(inc.get("current_primary_org", ""))
        inc_org_norm = normalise_org(inc.get("current_primary_org", ""))
        inc_age      = current_age(inc)
        inc_id       = inc.get("id")
        inc_domains  = person_domains(inc)
        inc_skills   = {s.lower().strip() for s in (inc.get("core_skills") or [])
                        if s and s.lower() != "none"}

        scored = []
        for cand in people:
            if cand.get("id") == inc_id:
                continue
            res = score_candidate(cand, kind, inc_sector, inc_org_norm, inc_age,
                                  inc_domains=inc_domains, inc_skills=inc_skills,
                                  inc_name=inc.get("full_name", ""))
            if not res:
                continue
            s, horizon, rationale, justification = res
            if s < args.min_score:
                continue
            scored.append({
                "id":           cand.get("id"),
                "name":         clean_text(cand.get("full_name")),
                "current_role": cand.get("current_primary_role", ""),
                "current_org":  cand.get("current_primary_org", ""),
                "career_stage": cand.get("career_stage", ""),
                "age":          current_age(cand) or None,
                "availability": cand.get("availability_normalized", ""),
                "photo":        cand.get("photo_url", "") or "",
                "score":        s,
                "horizon":      horizon,
                "justification": justification,
            })

        scored.sort(key=lambda x: -x["score"])
        scored = scored[:(args.top_board if kind == "board" else args.top)]
        if not scored:
            continue
        for s in scored:
            horizon_tally[s["horizon"]] += 1

        out_roles.append({
            "org":      inc.get("current_primary_org", ""),
            "org_id":   inc.get("current_primary_org_id", ""),
            "sector":   inc_sector,
            "role":     ROLE_LABEL[kind],
            "kind":     kind,
            "incumbent": {
                "id":           inc_id,
                "name":         clean_text(inc.get("full_name")),
                "age":          inc_age,
                "tenure_years": inc.get("years_in_current_role"),
                "career_stage": inc.get("career_stage", ""),
                "photo":        inc.get("photo_url", "") or "",
            },
            "retirement_risk": retirement_risk(inc),
            "successors":      scored,
        })

    # Sort roles: highest retirement risk first, then by # ready-now successors
    risk_rank = {"High": 0, "Medium": 1, "Low": 2, "Unknown": 3}
    out_roles.sort(key=lambda r: (
        risk_rank.get(r["retirement_risk"], 3),
        -sum(1 for s in r["successors"] if s["horizon"] == "Ready-now"),
    ))

    out = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "method": "career stage + role suitability + sector adjacency + availability",
        "stats": {
            "roles": len(out_roles),
            "incumbents_scanned": len(incumbents),
            "horizons": dict(horizon_tally),
            "high_retirement_risk": sum(1 for r in out_roles if r["retirement_risk"] == "High"),
            "retirement_risk": {k: sum(1 for r in out_roles if r["retirement_risk"] == k)
                                for k in ("High", "Medium", "Low", "Unknown")},
            "ex_officio_skipped": ex_officio,
            "non_seat_titles_skipped": not_seat,
        },
        "seat_conflicts": seat_conflicts,
        "roles": out_roles,
    }
    from talent_ingest.report_cache import write_dataset
    write_dataset(OUT_JSON,out,data)
    size_kb = OUT_JSON.stat().st_size / 1024
    print(f"\nWrote {OUT_JSON} ({size_kb:.0f} KB)")
    print(f"  {len(out_roles)} roles with successors | horizons: {dict(horizon_tally)}")
    print(f"  retirement risk: {out['stats']['retirement_risk']}")


if __name__ == "__main__":
    main()
