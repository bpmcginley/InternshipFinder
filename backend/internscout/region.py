"""Location labels: every US and US-remote role is kept, and (since 2026-09-30) every Canadian one.
Each location gets a kind: new_england (ME, NH, VT, MA, RI, CT), nyc_metro (50 mi of Midtown), us (any
other state, or just "United States"), remote (US-remote), or canada (a province, or just "Canada",
remote or not). A posting is kept if ANY of its locations is in the US or Canada."""

from __future__ import annotations
import re
from collections import Counter, defaultdict
from .config import REGION, wanted_states
from .geo import (
    REMOTE_RE,
    STATE_NAMES,
    _CITY_ONLY,
    _NON_US,
    _US_COUNTRY_RE,  # noqa: F401
    ca_metro,
    canada_of,
    city_of,
    haversine_miles,
    locate,
    pretty_location,
    state_of,
)

IN_CITY = {
    "boston|MA",
    "cambridge|MA",
    "new york|NY",
    "new york city|NY",
    "nyc|NY",
    "manhattan|NY",
    "brooklyn|NY",
    "queens|NY",
    "bronx|NY",
    "long island city|NY",
}
BASELINE_KINDS = ("new_england", "nyc_metro")
# Canadian provinces whose postings get the per-posting detail calls (a description, which tags the
# field) the way a wanted US state's do: the ones holding the big metros (Toronto, Ottawa, Waterloo,
# Montreal, Vancouver, Calgary, Edmonton).
CA_DETAIL_PROVINCES = frozenset({"ON", "QC", "BC", "AB"})
ON_SITE_KINDS = ("new_england", "nyc_metro", "us")
_SPLIT = re.compile(r"\s*(?:;|\||\s/\s|\sor\s|\n)\s*")
# Big posting cities outside the gazetteer, so "New York, Chicago" is read as two cities, not one.
_MAJOR = {
    "chicago": "IL",
    "seattle": "WA",
    "redmond": "WA",
    "bellevue": "WA",
    "austin": "TX",
    "dallas": "TX",
    "houston": "TX",
    "san antonio": "TX",
    "san francisco": "CA",
    "los angeles": "CA",
    "san jose": "CA",
    "san diego": "CA",
    "palo alto": "CA",
    "mountain view": "CA",
    "menlo park": "CA",
    "sunnyvale": "CA",
    "santa clara": "CA",
    "irvine": "CA",
    "sacramento": "CA",
    "denver": "CO",
    "boulder": "CO",
    "atlanta": "GA",
    "miami": "FL",
    "orlando": "FL",
    "tampa": "FL",
    "phoenix": "AZ",
    "salt lake city": "UT",
    "detroit": "MI",
    "ann arbor": "MI",
    "minneapolis": "MN",
    "raleigh": "NC",
    "charlotte": "NC",
    "durham": "NC",
    "nashville": "TN",
    "baltimore": "MD",
    "columbus": "OH",
    "st. louis": "MO",
    "kansas city": "MO",
    "las vegas": "NV",
    "washington dc": "DC",
    "washington d.c.": "DC",
    "new york": "NY",
    "new york city": "NY",
    "sf": "CA",
    "la": "CA",
    "dc": "DC",
    # A board that names only the park (IBM, Cisco, NetApp, Biogen all post there) was dropped as
    # an unplaceable location, since no state follows it.
    "research triangle park": "NC",
    "rtp": "NC",
}


def _known_city(part: str) -> str | None:
    p = part.strip().lower()
    return _MAJOR.get(p) or (_CITY_ONLY[p][2] if p in _CITY_ONLY else None)


# "Cambridge, MA, Arlington, VA" -> split after each state code, but keep "Boston, MA, United States" whole.
_NEXT_CITY = r"(?=(?!United States|USA?\b|Canada\b|Remote\b|Hybrid\b|On[- ]?site\b)[A-Z][a-z])"
_AFTER_STATE = re.compile(r"(?<=[\s,][A-Z]{2}),\s*" + _NEXT_CITY)
# "Seattle, WA, Remote, Boston, MA" or "Seattle, WA, USA, Boston, MA": the same split one word on, after
# the work mode or country that stays with its town (was: the suffix kept the whole string as one
# location, and Boston was lost).
_AFTER_SUFFIX = re.compile(
    r"[\s,][A-Z]{2}\s*,\s*(?:United States|USA?|Canada|Remote|Hybrid|On[- ]?site)\b(\s*,\s*)"
    + _NEXT_CITY
)


def _split_cities(loc: str) -> list[str]:
    """'New York, Chicago' -> ['New York', 'Chicago']; 'Brooklyn, New York' and 'Boston, MA' stay whole."""
    cut = _AFTER_SUFFIX.search(loc)
    if cut:
        return _split_cities(loc[: cut.start(1)].strip()) + _split_cities(loc[cut.end(1) :].strip())
    pieces = _AFTER_STATE.split(loc)
    if len(pieces) > 1:
        return [q for p in pieces for q in _split_cities(p.strip())]
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    if len(parts) < 2:
        return [loc]
    states = [_known_city(p) for p in parts]
    if not all(states):
        return [loc]
    last = parts[-1].lower()
    if len(parts) == 2 and last in STATE_NAMES and STATE_NAMES[last] == states[0]:
        return [loc]  # "Brooklyn, New York" is a city and its state
    return parts


# Words that may accompany a US-remote location. Anything left over ("Remote - HU", "Virtual, BR") is
# a non-US qualifier, so the posting is not US-remote. The second line is the plain English a board
# writes around the word: "Remote - US: All locations" is how Greenhouse boards say it, and one
# unlisted filler word was enough to throw the posting out of the country - not down-ranked, gone,
# because a listing with no US location at all never passes the filter. Nothing here names a place,
# so the check still does the job it is for: "Remote - Serbia" keeps its leftover and stays out.
_REMOTE_NOISE = re.compile(
    r"\b(?:remote|anywhere|work from home|wfh|virtual|home ?based|hybrid|telecommute|distributed|in|the|of|"
    r"any|location|locations|only|flexible|nationwide|based|u\.?s\.?a?|united states(?: of america)?|america|"
    r"east coast|eastern|northeast|us time ?zones?|est|et|"
    r"all|fully|various|multiple|worker|position|"
    r"continental|mainland|lower)\b|[^a-z]+",
    re.I,
)


def remote_ok(loc: str) -> bool:
    return not _REMOTE_NOISE.sub("", loc.lower())


def split_locations(locations) -> list[str]:
    out = []
    for loc in locations or []:
        if not isinstance(loc, str):
            continue
        for p in _SPLIT.split(loc):
            if p and p.strip():
                out += _split_cities(p.strip())
    return out


# "Chicago" and "Chicago, United States" name the same city and no state, but only the first reached
# the map above: the comma made _state read the country as if it were a region of its own.
_JUST_COUNTRY = re.compile(
    r"^(?:the\s+)?(?:u\.?\s?s\.?\s?a?\.?|united states(?: of america)?|america)$", re.I
)


def _city_only(loc: str) -> bool:
    """True for a bare city, and for a city whose only companion is the country."""
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    return len(parts) == 1 or all(_JUST_COUNTRY.match(p) for p in parts[1:])


def _state(loc: str) -> str | None:
    return state_of(loc) or (_city_only(loc) and _MAJOR.get(city_of(loc))) or None


def maybe_in_region(loc: str) -> bool:
    """Cheap, network-free check fetchers use before a per-job detail call. True for US-remote,
    an unknown state, or a wanted state (the baseline plus states students picked)."""
    loc = _without_mode(loc)
    prov = canada_of(loc) if loc else None
    if prov is not None:
        # was: prov in CA_DETAIL_PROVINCES. A province students picked (the ingest's wanted states,
        # from the Worker's /demand) gets the detail calls too, like a picked US state.
        return prov in CA_DETAIL_PROVINCES or prov in wanted_states()
    if not loc or _NON_US.search(loc):
        return False
    st = _state(loc)
    return st is None or st in wanted_states()


# A work mode after the place: "Vienna, VA, Remote", "Berlin, CT, Hybrid", "Milan, IL, Onsite".
_MODE_SUFFIX = re.compile(r"\s*,\s*(?:remote|hybrid|on[- ]?site|in[- ]office)\s*$", re.I)


def _without_mode(loc: str) -> str:
    """The place without a trailing work mode, which classify_location reads from the raw string. The
    namesake rule in geo lets "Vienna, VA" through only with the state last, so with the mode left on
    (was: kept whole since PR #94) the town read as the foreign city and the location had no region."""
    bare = _MODE_SUFFIX.sub("", loc or "")
    return bare if bare.strip() else loc


def explicitly_foreign(loc: str) -> bool:
    """Recheck old location labels without geocoding or dropping ambiguous places."""
    place = pretty_location(_without_mode(loc))
    return bool(place and _NON_US.search(place) and canada_of(place) is None)


def classify_location(loc: str) -> dict | None:
    """{kind: new_england|nyc_metro|us|remote|canada, state, lat, lng, distance, in_city} or None.
    A Canadian location's state is its province code (None when it names only the country), and it
    carries the metro it is in, when it is in one of geo.CA_METROS'."""
    raw_loc = loc
    loc = pretty_location(_without_mode(loc))
    prov = canada_of(loc) if loc else None
    if prov is not None:
        remote = bool(REMOTE_RE.search(raw_loc))
        hit = ca_metro(loc, prov) if not remote else None
        return {
            "kind": "canada",
            "state": prov or None,
            "lat": hit and hit[0],
            "lng": hit and hit[1],
            "distance": None,
            "in_city": False,
            "remote": remote,
            "metro": hit and hit[2],
        }
    if not loc or _NON_US.search(loc):
        return None
    hit = locate(loc)
    lat = lng = st = None
    if hit:
        lat, lng, st = hit
    st = st or _state(loc)
    remote = bool(REMOTE_RE.search(raw_loc))
    nyc = haversine_miles(*REGION.nyc_center, lat, lng) if lat is not None else None
    if st in REGION.states:
        kind = "new_england"
    elif nyc is not None and nyc <= REGION.nyc_radius_miles:
        kind = "nyc_metro"
    elif st:
        kind = "remote" if remote else "us"  # "Remote, TX" is remote but limited to Texas
    elif remote and REGION.include_remote and remote_ok(loc):
        kind = "remote"  # "Remote", "Remote - US"
    elif not remote and _US_COUNTRY_RE.search(loc):
        kind = "us"  # "United States": somewhere in the US
    else:
        return None
    dist = None
    if lat is not None:
        dist = min(haversine_miles(h[1], h[2], lat, lng) for h in REGION.hubs)
    return {
        "kind": kind,
        "state": st,
        "lat": lat,
        "lng": lng,
        "distance": dist,
        "in_city": f"{city_of(loc)}|{st}" in IN_CITY,
        "remote": remote,
    }


# A bare town name we may place: letters and the punctuation town names carry, at most four words.
_PLACE_RE = re.compile(r"^[A-Za-z][A-Za-z.'\-’]*(?:[ \-][A-Za-z.'\-’]+){0,3}$")
# How many of a board's other postings must name a state before we trust it to speak for the rest.
_AGREE_MIN = 3


def _stated(loc: str) -> str | None:
    """The state a single location names, by the same reading classify_location uses."""
    hit = locate(loc)
    return (hit and hit[2]) or _state(loc)


def board_state(locations) -> str | None:
    """The one state a board's postings all name, or None if they disagree or barely say.

    Called by each board parser with every posting's location, internship or not: the postings we
    are about to throw away are most of the evidence, and after the parser returns they are gone.
    """
    states = Counter(
        st
        for loc in locations
        for part in split_locations([loc] if isinstance(loc, str) else loc)
        for st in [_stated(part)]
        if st
    )
    if len(states) != 1:
        return None
    ((state, named),) = states.items()
    return state if named >= _AGREE_MIN else None


def place_bare_cities(raw_items: list[dict], state: str | None = None) -> int:
    """Read a board's bare town names in the state the rest of that board agrees on.

    Eliot Community Human Services posts 189 jobs as "Danvers", "Lynn", "Lexington" - the town and
    nothing else. Forty-six of them do name a state, all of them Massachusetts, and the rest are
    towns within an hour of those. On its own "Lexington" is not to be trusted - geo._AMBIGUOUS
    lists it for good reason, Kentucky's being twenty times the size - so every posting on that
    board was dropped for having no readable location, the only psychology internship in the
    baseline states among them. The employer's own board is the evidence that settles it, and it
    only settles it when nothing on the board disagrees: one state, named at least _AGREE_MIN times.

    With a `state` this places one board's postings, which is how the parsers call it. Without one
    it groups by employer and reads each group's own locations, which is all a source that mixes
    employers together can offer. A posting placed this way can still be in the wrong town of the
    right state, which costs nothing we measure; a board that hires in two states never qualifies,
    which is the case worth being careful about. Returns how many locations were placed.
    """
    groups = [(state, raw_items)]
    if state is None:
        by_board = defaultdict(list)
        for raw in raw_items:
            key = (raw.get("company_name") or "").strip().lower()
            if key:
                by_board[key].append(raw)
        groups = [
            (board_state([it.get("locations") or [] for it in items]), items)
            for items in by_board.values()
        ]

    placed = 0
    for st, items in groups:
        if not st:
            continue
        for it in items:
            out = []
            for loc in it.get("locations") or []:
                fixed = _with_state(loc, st)
                placed += fixed != loc
                out.append(fixed)
            it["locations"] = out
    return placed


def _with_state(loc, state: str):
    """"Lexington" -> "Lexington, MA", leaving anything that already reads as somewhere alone."""
    if not isinstance(loc, str):
        return loc
    bare = loc.strip()
    if "," in bare or _stated(bare) or REMOTE_RE.search(bare) or _NON_US.search(bare):
        return loc
    if not _PLACE_RE.match(bare) or _US_COUNTRY_RE.search(bare):
        return loc
    return f"{bare}, {state}"


def evaluate_locations(locations) -> dict:
    locs = split_locations(locations)
    region = [(l, h) for l in locs for h in [classify_location(l)] if h]
    local = [h for _, h in region if h["kind"] in BASELINE_KINDS]
    on_site = [h for _, h in region if h["kind"] in ON_SITE_KINDS]
    pool = local or on_site
    placed = [h for h in pool if h["distance"] is not None]
    best = min(placed, key=lambda h: h["distance"]) if placed else (pool[0] if pool else None)
    stated = next((h["state"] for _, h in region if h["state"]), None)
    return {
        "in_region": bool(region),  # any US, US-remote or Canadian location
        "in_canada": any(h["kind"] == "canada" for _, h in region),
        "is_remote": any(REMOTE_RE.search(l) for l in locs),
        # has a non-remote US or Canadian location (was: US only; an in-person Toronto role scored as
        # if it were remote, below every in-person US one)
        "on_site": bool(on_site)
        or any(h["kind"] == "canada" and not h["remote"] for _, h in region),
        "within_radius": bool(local),  # has a New England / NYC-metro location
        "in_city": any(h["in_city"] for h in local),
        # "Remote" only where a location actually says so. A US location we could not pin to a state
        # ("United States", "US - UPS CORPORATE OFFICES (GACOR)") is somewhere in the US, not remote,
        # and the old fallback put on-site listings under a label that was simply untrue - visible
        # in the card's location line and in what the dashboard searches.
        "state": (best and best["state"])
        or stated
        or ("Remote" if any(h["kind"] == "remote" for _, h in region) else None),
        # The two display strings below run through geo.pretty_location, which rewrites an ATS site
        # code into "City, ST" and leaves anything it cannot read alone. Workday slugs were 4.6% of
        # the region strings in the last export and the dashboard printed them raw in its Location
        # column. The untouched original is still here, in location_raw at the bottom of this dict.
        # was: "region_locations": [l for l, _ in region],
        "region_locations": [pretty_location(l) for l, _ in region],
        # one entry per US location, so the dashboard can filter and show the right one
        # was: "regions": [{"loc": l, ...
        # was: {"loc", "kind", "state"}. A Canadian entry also names its metro (Toronto, Montreal...).
        "regions": [
            {
                "loc": pretty_location(l),
                "kind": h["kind"],
                "state": h["state"] or ("Remote" if h["kind"] == "remote" else None),
                **({"metro": h["metro"]} if h.get("metro") else {}),
            }
            for l, h in region
        ],
        "best_distance": best["distance"] if best else None,
        "lat": best["lat"] if best else None,
        "lng": best["lng"] if best else None,
        "location_raw": "; ".join(l for l in (locations or []) if isinstance(l, str)),
    }


def in_region(locations) -> bool:
    if isinstance(locations, str):
        locations = [locations]
    return evaluate_locations(locations)["in_region"]
