"""
Matching a scanned wine label to the supermarket catalogue (POST /scan, 2.4.0).

The label is what Claude read from a bottle photo:
    {"producer", "name", "wine_type", "region", "grape", "vintage", "search_terms"}
Catalogue wines are WineResponse objects (dicts with the same keys work too). The same
bottle is named very differently from chain to chain, and nobody lists the vintage:
    Consum   "Vino Tinto Crianza D.O. Rioja"                brand "MQ.CACERES"
    Masymas  "Vino Tinto Crianza D.O. Rioja"                brand "Marques de Caceres"
    Froiz    "Vino Rioja Marqués de Cáceres crianza 75 cl"  brand "Marqués de Cáceres"
    Condis   "VINO RIOJA MARQUÉS DE CÁCERES CRIANZA 75 CL"  brand "MARQUÉS DE CÁCERES"
So matching works on folded tokens. The producer must be there; then aging (crianza,
reserva...), type, region, grape, the cuvée name and the bottle format move the score.
"""

import math
import re
import unicodedata
from functools import lru_cache
from typing import Iterable, NamedTuple, Optional

# Store ids in 2.4 (contract §1). A missing `stores` means all of them.
STORES_2_4 = ("mercadona", "consum", "masymas", "condis", "froiz", "hiperber")  # Alcampo: blocked by AWS WAF, not in 2.4

WINE_TYPES = ("tinto", "blanco", "rosado", "cava", "espumoso")
SPARKLING = frozenset({"cava", "espumoso"})

MAX_MATCHES = 5
MAX_SIMILAR = 6
MATCH_THRESHOLD = 40     # producer found (50) and no hard conflict (type, aging, region)
MATCH_BEST_GAP = 25      # and not far below the best match (another cuvée, a magnum...)
SIMILAR_PRICE_RANGE = (2.0, 60.0)
SIMILAR_PER_STORE = 2

# --- vocabulary -------------------------------------------------------------------

# Dropped by normalize(): packaging, units and appellation boilerplate.
NOISE = frozenset("""
    vino vinos wine botella bot cl ml lt ltr litro litros 75 750 do doca dop doq dopca
    aop aoc igp vt vdt vdlt denominacion origen calificada calificado protegida region reg
""".split())
STOP = frozenset("de del la las el los y e en con of the and al da".split())
ROMAN = frozenset("i ii iii iv v vi vii viii ix x".split())

# Catalogue abbreviations (mostly Consum brands: "MQ.CACERES", "CAST.LIRIA", "SEÑOR.LLANOS")
# and a couple of typos seen in the live data ("Vino Tino Reserva").
ABBREVIATIONS = {
    "mq": "marques", "mqs": "marques", "marq": "marques", "mques": "marques",
    "cast": "castillo", "senor": "senorio", "faust": "faustino", "monast": "monasterio",
    "dehes": "dehesa", "fin": "finca", "hda": "hacienda", "alt": "altos", "may": "mayor",
    "gar": "garnacha", "bod": "bodegas", "bgas": "bodegas", "vda": "viuda",
    "sta": "santa", "sto": "santo", "cza": "crianza", "rva": "reserva", "duer": "duero",
    "tino": "tinto", "rose": "rosado", "rosat": "rosado",
}

# Words that name the company form, never the wine.
GENERIC = frozenset("""
    bodegas bodega bodegues celler cellers cellar cellars winery wineries vinicola vinedos
    vineyards vineyard estate estates family familia grupo group hijos herederos compania
    cia sociedad sa sl slu sat coop cooperativa sca scl hnos co ltd spain espana
""".split())
# Common first words of brands: required when the label has them, never enough alone.
WEAK = frozenset("""
    vina vinya castillo castell senorio marques marquesa conde condes condesa duque baron
    finca pago dominio mas masia casa hacienda palacio monasterio cortijo clos chateau
    domaine quinta heredad solar real gran
""".split())
# Style words: they describe the wine, they don't identify it.
DESCRIPTORS = frozenset("""
    tinto tinta blanco blanca blanc blancs negre rosado clarete cava corpinnat espumoso
    espumante frizzante aguja brut nature natural extra seco sec semi semiseco dulce
    semidulce abocado afrutado suave joven roble barrica crianza reserva gran mesa cosecha
    ecologico eco organic bio vegano sin alcohol brik estuche magnum garrafa pack lata
    box bag unidad mini
""".split())
# Marketing words: a match is a small plus, a miss is no evidence of another cuvée.
SOFT = frozenset("""
    seleccion seleccionada especial edicion limitada cuvee original clasico clasica
    tradicion premium selecta reserve meses vendimia viejas old vines single fermentado
    collection coleccion autor
""".split())

# canonical -> aliases. Matched as whole phrases on normalize()d text (stop words gone,
# so "Ribera del Duero" is "ribera duero").
REGIONS = {
    "rioja": ["rioja", "rioja alavesa", "rioja alta", "rioja oriental"],
    "ribera duero": ["ribera duero", "duero"],
    "rueda": ["rueda"], "toro": ["toro"], "cigales": ["cigales"], "bierzo": ["bierzo"],
    "arlanza": ["arlanza"], "arribes": ["arribes"],
    "castilla leon": ["castilla leon"],
    "rias baixas": ["rias baixas"], "ribeiro": ["ribeiro"], "valdeorras": ["valdeorras"],
    "monterrei": ["monterrei"], "ribeira sacra": ["ribeira sacra"],
    "txakoli": ["txakoli", "txakolina", "chacoli"],
    "navarra": ["navarra"], "somontano": ["somontano"], "carinena": ["carinena"],
    "campo borja": ["campo borja"], "calatayud": ["calatayud"],
    "catalunya": ["catalunya", "cataluna"], "penedes": ["penedes"], "priorat": ["priorat"],
    "montsant": ["montsant"], "terra alta": ["terra alta"], "costers segre": ["costers segre"],
    "emporda": ["emporda"], "alella": ["alella"], "conca barbera": ["conca barbera"],
    "pla bages": ["pla bages"], "tarragona": ["tarragona"],
    "cava": ["cava"], "corpinnat": ["corpinnat"],
    "la mancha": ["mancha"], "valdepenas": ["valdepenas"], "manchuela": ["manchuela"],
    "almansa": ["almansa"], "ucles": ["ucles"], "mentrida": ["mentrida"],
    "ribera jucar": ["ribera jucar"], "tierra castilla": ["tierra castilla"],
    "madrid": ["madrid"],
    "jumilla": ["jumilla"], "yecla": ["yecla"], "bullas": ["bullas"],
    "valencia": ["valencia"], "utiel requena": ["utiel requena"], "alicante": ["alicante"],
    "jerez": ["jerez", "xeres", "sherry"], "manzanilla": ["manzanilla"],
    "montilla moriles": ["montilla moriles", "montilla"], "malaga": ["malaga"],
    "condado huelva": ["condado huelva"],
    "ribera guadiana": ["ribera guadiana"],
    "binissalem": ["binissalem"], "pla llevant": ["pla llevant"],
}
# A label saying "Catalunya" fits a wine from Penedès (nested). Two D.O.s under one parent,
# like Rías Baixas and Ribeiro, are different wines (siblings), but still close for /scan similar.
REGION_PARENT = {
    **dict.fromkeys(["penedes", "priorat", "montsant", "terra alta", "costers segre", "emporda",
                     "alella", "conca barbera", "pla bages", "tarragona", "cava", "corpinnat"],
                    "catalunya"),
    **dict.fromkeys(["ribera duero", "rueda", "toro", "cigales", "bierzo", "arlanza", "arribes"],
                    "castilla leon"),
    **dict.fromkeys(["rias baixas", "ribeiro", "valdeorras", "monterrei", "ribeira sacra"], "galicia"),
    **dict.fromkeys(["la mancha", "valdepenas", "manchuela", "almansa", "ucles", "mentrida",
                     "ribera jucar", "tierra castilla"], "castilla mancha"),
    **dict.fromkeys(["valencia", "utiel requena", "alicante"], "valencia"),
    **dict.fromkeys(["jumilla", "yecla", "bullas"], "murcia"),
    **dict.fromkeys(["jerez", "manzanilla", "montilla moriles", "malaga", "condado huelva"], "andalucia"),
    **dict.fromkeys(["somontano", "carinena", "campo borja", "calatayud"], "aragon"),
}

GRAPES = {
    "tempranillo": ["tempranillo", "tinta toro", "tinto fino", "tinta fina", "tinta pais",
                    "cencibel", "ull llebre"],
    "garnacha": ["garnacha", "garnatxa", "grenache"],
    "garnacha blanca": ["garnacha blanca", "garnatxa blanca"],
    "monastrell": ["monastrell", "mourvedre"], "bobal": ["bobal"], "mencia": ["mencia"],
    "graciano": ["graciano"], "mazuelo": ["mazuelo", "samso"],
    "cabernet sauvignon": ["cabernet sauvignon", "cabernet"], "cabernet franc": ["cabernet franc"],
    "merlot": ["merlot"], "syrah": ["syrah", "shiraz"], "pinot noir": ["pinot noir"],
    "petit verdot": ["petit verdot"], "prieto picudo": ["prieto picudo"],
    "tintilla": ["tintilla"], "trepat": ["trepat"],
    "verdejo": ["verdejo"], "albarino": ["albarino", "alvarinho"], "godello": ["godello"],
    "viura": ["viura", "macabeo", "macabeu"], "xarello": ["xarel lo", "xarello"],
    "parellada": ["parellada"], "chardonnay": ["chardonnay"],
    "sauvignon blanc": ["sauvignon blanc", "sauvignon"], "airen": ["airen"],
    "moscatel": ["moscatel", "muscat", "moscato"], "malvasia": ["malvasia"],
    "treixadura": ["treixadura"], "hondarrabi zuri": ["hondarrabi zuri"],
    "palomino": ["palomino"], "pedro ximenez": ["pedro ximenez"],
    "riesling": ["riesling"], "gewurztraminer": ["gewurztraminer"], "loureiro": ["loureiro"],
}
WHITE_GRAPES = frozenset({"verdejo", "albarino", "godello", "viura", "xarello", "parellada",
                          "chardonnay", "sauvignon blanc", "airen", "moscatel", "malvasia",
                          "treixadura", "hondarrabi zuri", "riesling", "gewurztraminer",
                          "loureiro", "garnacha blanca"})

AGING_ORDER = ("gran reserva", "reserva", "crianza", "roble", "joven")   # detection order
AGING_RANK = {"joven": 0, "roble": 1, "crianza": 2, "reserva": 3, "gran reserva": 4}
STYLE_PHRASES = (  # sparkling sweetness, most specific first
    ("brut nature", "brut nature"), ("brut natural", "brut nature"), ("extra brut", "extra brut"),
    ("brut", "brut"), ("extra seco", "extra seco"), ("extra dry", "extra seco"),
    ("semi seco", "semiseco"), ("semiseco", "semiseco"), ("semi", "semiseco"),
    ("seco", "seco"), ("dry", "seco"), ("dulce", "dulce"),
)
TYPE_WORDS = {
    "tinto": "tinto", "negre": "tinto",
    "blanco": "blanco", "blanc": "blanco",
    "rosado": "rosado", "clarete": "rosado",
    "cava": "cava", "corpinnat": "cava",
    "espumoso": "espumoso", "espumante": "espumoso", "frizzante": "espumoso",
    "prosecco": "espumoso", "champagne": "espumoso", "brut": "espumoso",
}

# --- normalization ----------------------------------------------------------------

# "75 cl", "750ml", "1,5 l" (folded to "1 5 l"), "3x187ml"; but "TINTO 409 75 CL" keeps the 409.
_VOLUME = re.compile(r"\b(?:\d+ ?x ?)?(?:\d{1,2} \d{1,2}|\d+) ?(?:cl|ml|l|lt|ltr|litros?)\b")
_YEAR = re.compile(r"\b(?:19|20)\d\d\b")
_ODD_FORMAT = re.compile(  # on _fold()ed names: "brik 1 l", "3x187ml", "1 5 l", "Magnum"
    r"\b(?:brik|estuche|magnum|garrafa|bag|box|pack|lata|mini|\d+ ?x ?\d+(?: ?(?:ml|cl|l))?|"
    r"187 ?ml|25 ?cl|37 5 ?cl|1 5 ?l|3 ?l|5 ?l|1 ?l)\b")


def _fold(text: Optional[str]) -> str:
    """Accents off, lowercase, anything but letters and digits becomes a space."""
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " y ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_INITIAL = re.compile(r"\b[^\W\d_]\.\s?(?=[^\W\d_])")   # "V.ENTERIZO", "J. DE JUANES", "D.O."


def normalize(text: Optional[str]) -> str:
    """Folded text without noise: no accents or punctuation, lowercase, catalogue
    abbreviations expanded, and no volumes, years, appellation boilerplate, stop words
    or stray letters. "Vino Tinto Crianza D.O. Rioja 75 cl" -> "tinto crianza rioja"."""
    # Initials go before folding, so Consum's "V.ENTERIZO" (Viña) doesn't leave a "v"
    # that reads like the roman numeral of "Faustino V".
    s = _YEAR.sub(" ", _VOLUME.sub(" ", _fold(_INITIAL.sub(" ", text or ""))))
    out = []
    for t in s.split():
        t = ABBREVIATIONS.get(t, t)
        if t in NOISE or t in STOP:
            continue
        if len(t) == 1 and not t.isdigit() and t not in ROMAN:
            continue
        out.append(t)
    return " ".join(out)


def _stem(t: str) -> str:
    # Plural-insensitive: "Segura Viudas" vs "SEGURA VIUDA", "Señorío de los Llanos".
    return t[:-1] if len(t) > 4 and t.endswith("s") and not t.endswith("ss") else t


def _phrases(table: dict) -> list[tuple[str, str]]:
    pairs = [(normalize(alias), canon) for canon, aliases in table.items() for alias in aliases]
    return sorted(pairs, key=lambda p: -len(p[0]))   # longest first: "garnacha blanca" before "garnacha"


_REGION_PHRASES = _phrases(REGIONS)
_GRAPE_PHRASES = _phrases(GRAPES)


def _find(text: str, phrases: list[tuple[str, str]]) -> tuple[set, str]:
    """Canonical names of the phrases found in normalized `text`, and the text without them."""
    found, padded = set(), f" {text} "
    for phrase, canon in phrases:
        if f" {phrase} " in padded:
            found.add(canon)
            padded = padded.replace(f" {phrase} ", " ")
    return found, " ".join(padded.split())


def _aging(text: str) -> Optional[str]:
    padded = f" {text} ".replace(" barrica ", " roble ")
    return next((a for a in AGING_ORDER if f" {a} " in padded), None)


def _style(text: str) -> Optional[str]:
    padded = f" {text} "
    return next((canon for phrase, canon in STYLE_PHRASES if f" {phrase} " in padded), None)


def _types(text: str, field: Optional[str], grapes: set) -> frozenset:
    found = {field} if field in WINE_TYPES else set()
    words = text.split()
    found |= {TYPE_WORDS[w] for w in words if w in TYPE_WORDS}
    # A white grape and no colour word: "Vino D.O. Rías Baixas Cepas Galegas Albariño" is
    # tagged tinto in the live catalogue.
    if grapes & WHITE_GRAPES and not {"tinto", "rosado"} & set(words):
        found.add("blanco")
    return frozenset(found)


def _tokens(text: str) -> frozenset:
    return frozenset(_stem(t) for t in text.split())


def _with_joins(text: str) -> frozenset:
    """Tokens plus adjacent pairs written together: "Prado Rey" also gives "pradorey"."""
    toks = [_stem(t) for t in text.split()]
    return frozenset(toks) | {a + b for a, b in zip(toks, toks[1:])}


def _distinctive(tokens: Iterable[str]) -> set:
    """Tokens that say which wine it is, not how it's made or packed. Numbers count from
    three digits ("904", "409"), so "10 meses" doesn't."""
    return {t for t in tokens
            if (len(t) >= 3 if t.isdigit() else t not in _SKIP_DISTINCTIVE)}


def _required(alias: str) -> Optional[frozenset]:
    """Tokens a wine must contain to carry this producer/brand alias, or None when the
    alias can't identify anything ("Bodegas", "Viña", "Rioja", "Crianza 2019")."""
    norm = normalize(alias)
    norm = _find(norm, _REGION_PHRASES)[1]
    norm = _find(norm, _GRAPE_PHRASES)[1]
    req = frozenset(_stem(t) for t in norm.split()
                    if t not in GENERIC and t not in DESCRIPTORS and t not in SOFT
                    and t not in ROMAN and (not t.isdigit() or len(t) >= 3))   # brand "409"
    # One strong word ("Muga", "BO"), or two weak ones together ("Marqués de la Viña").
    if not any(t not in _WEAK_STEMS and len(t) >= 2 for t in req) and len(req) < 2:
        return None
    return req


_WEAK_STEMS = frozenset(_stem(t) for t in WEAK)
_REGION_TOKENS = frozenset(_stem(t) for p, _ in _REGION_PHRASES for t in p.split())
_GRAPE_TOKENS = frozenset(_stem(t) for p, _ in _GRAPE_PHRASES for t in p.split())
_SKIP_DISTINCTIVE = (frozenset(_stem(t) for t in GENERIC | DESCRIPTORS | SOFT | STOP | NOISE)
                     | _WEAK_STEMS | _REGION_TOKENS | _GRAPE_TOKENS)


def _regions_of(*texts: Optional[str]) -> frozenset:
    """Known regions named in any of the texts (catalogue region field, product name)."""
    return frozenset(r for text in texts for r in _find(normalize(text), _REGION_PHRASES)[0])


def _label_regions(region: Optional[str]) -> frozenset:
    norm = normalize(region)
    if not norm:
        return frozenset()
    hits = _find(norm, _REGION_PHRASES)[0]
    return frozenset(hits) if hits else frozenset({norm})   # foreign: "bordeaux", "douro"


def _region_relation(label: frozenset, wine: frozenset) -> Optional[str]:
    """same | nested (Catalunya vs Penedès) | sibling (Rías Baixas vs Ribeiro) | conflict,
    or None when either side has no region."""
    if not label or not wine:
        return None
    if label & wine:
        return "same"
    parent = lambda r: REGION_PARENT.get(r, r)
    if {parent(r) for r in wine} & label or {parent(r) for r in label} & wine:
        return "nested"
    return "sibling" if {parent(r) for r in label} & {parent(r) for r in wine} else "conflict"


def _types_compatible(label_type: Optional[str], wine_types: frozenset) -> Optional[bool]:
    if label_type not in WINE_TYPES or not wine_types:
        return None
    if label_type in wine_types:
        return True
    return label_type in SPARKLING and bool(wine_types & SPARKLING)


def _get(wine, key):
    return wine.get(key) if isinstance(wine, dict) else getattr(wine, key, None)


def _pay_price(wine) -> float:
    return _get(wine, "discount_price") or _get(wine, "price") or 0.0


def _in_stores(wines: Iterable, stores: Optional[Iterable[str]]) -> list:
    allowed = set(stores) if stores else set(STORES_2_4)
    return [w for w in wines if _get(w, "store") in allowed and _pay_price(w) > 0]


# --- profiles -----------------------------------------------------------------------

class _Wine(NamedTuple):
    tokens: frozenset        # stemmed tokens of name + brand, plus joined pairs
    distinctive: frozenset
    brand_required: Optional[frozenset]
    aging: Optional[str]
    style: Optional[str]
    types: frozenset
    regions: frozenset
    grapes: frozenset
    odd_format: bool


@lru_cache(maxsize=16384)
def _wine_profile(name: str, brand: str, region: str, wine_type: str) -> _Wine:
    if _fold(brand) in ("sin marca", ""):
        brand = ""
    text = normalize(f"{name} {brand}")
    grapes = frozenset(_find(text, _GRAPE_PHRASES)[0])
    return _Wine(
        tokens=_with_joins(text),
        distinctive=frozenset(_distinctive(_tokens(text))),
        brand_required=_required(brand) if brand else None,
        aging=_aging(text),
        style=_style(text),
        types=_types(text, wine_type, grapes),
        regions=_regions_of(region, name),
        grapes=grapes,
        odd_format=bool(_ODD_FORMAT.search(_fold(name))),
    )


def _profile(wine) -> _Wine:
    return _wine_profile(_get(wine, "name") or "", _get(wine, "brand") or "",
                         _get(wine, "region") or "", _get(wine, "wine_type") or "")


class _Label(NamedTuple):
    aliases: list            # required-token sets, any one of them identifies the producer
    tokens: frozenset        # everything the label says, stemmed, plus joined pairs
    name_tokens: frozenset   # distinctive tokens of the wine's own name (cuvée)
    aging: Optional[str]
    style: Optional[str]
    wine_type: Optional[str]
    regions: frozenset
    grapes: frozenset
    rose: bool


def _label_profile(label: dict) -> _Label:
    producer = label.get("producer") or ""
    name = label.get("name") or ""
    terms = [t for t in (label.get("search_terms") or []) if isinstance(t, str)]
    aliases = [r for r in (_required(a) for a in [producer, name, *terms] if a) if r]
    all_text = normalize(" ".join([producer, name, *terms]))
    producer_tokens = _tokens(normalize(producer))
    name_norm = normalize(name)
    grape_text = normalize(label.get("grape"))
    grapes = _find(grape_text, _GRAPE_PHRASES)[0] if grape_text else set()
    if grape_text and not grapes:
        grapes = {grape_text}
    wine_type = label.get("wine_type")
    return _Label(
        aliases=aliases,
        tokens=_with_joins(all_text),
        name_tokens=frozenset(_distinctive(_tokens(name_norm)) - producer_tokens),
        aging=_aging(name_norm) or _aging(all_text),
        style=_style(all_text),
        wine_type=wine_type if wine_type in WINE_TYPES else None,
        regions=_label_regions(label.get("region")),
        grapes=frozenset(grapes | _find(name_norm, _GRAPE_PHRASES)[0]),
        rose=wine_type == "rosado" or "rosado" in all_text.split(),
    )


def _producer_matches(lab: _Label, w: _Wine) -> bool:
    if any(req <= w.tokens for req in lab.aliases):
        return True
    # The catalogue brand is in what the label says: "SANGRE TORO" for producer
    # "Torres", name "Sangre de Toro"; "V.ENTERIZO" for "Viña Enterizo".
    return w.brand_required is not None and w.brand_required <= lab.tokens


def _score(lab: _Label, w: _Wine) -> Optional[int]:
    if not _producer_matches(lab, w):
        return None
    score = 50

    if lab.name_tokens:
        hit = lab.name_tokens & w.tokens
        score += round(20 * len(hit) / len(lab.name_tokens)) if hit else -30

    if lab.aging and w.aging:
        score += 20 if lab.aging == w.aging else -40
    elif lab.aging or w.aging:
        score -= 10

    if lab.wine_type in SPARKLING and w.types & SPARKLING:
        if lab.style and w.style:
            score += 10 if lab.style == w.style else -20
        if lab.rose != ("rosado" in w.types):     # a rosé cava is another wine
            score -= 40

    compatible = _types_compatible(lab.wine_type, w.types)
    if compatible is not None:
        score += 10 if compatible else -40

    relation = _region_relation(lab.regions, w.regions)
    score += {"same": 10, "nested": 0, "sibling": -25, "conflict": -25, None: 0}[relation]

    if lab.grapes and w.grapes:
        score += 5 if lab.grapes & w.grapes else -15

    if w.odd_format:
        score -= 15

    unexplained = w.distinctive - lab.tokens
    score -= min(4 * len(unexplained), 12)
    return score


# --- public -------------------------------------------------------------------------

def find_matches(label: dict, wines: Iterable, stores: Optional[Iterable[str]] = None) -> list:
    """The scanned wine itself in the enabled stores, best first, at most MAX_MATCHES.
    Empty when no catalogue wine carries the label's producer without a conflict."""
    lab = _label_profile(label)
    if not lab.aliases:
        return []
    scored = []
    for wine in _in_stores(wines, stores):
        s = _score(lab, _profile(wine))
        if s is not None and s >= MATCH_THRESHOLD:
            scored.append((s, wine))
    if not scored:
        return []
    best = max(s for s, _ in scored)
    keep = [(s, w) for s, w in scored if s >= best - MATCH_BEST_GAP]
    keep.sort(key=lambda sw: (-sw[0], _pay_price(sw[1])))
    # Every store that has it before a second listing from the same store (Consum has
    # two Cune Crianza rows), then back in best-first order.
    chosen, ids, stores_seen = [], set(), set()
    for first_per_store in (True, False):
        for s, w in keep:
            if len(chosen) >= MAX_MATCHES or _get(w, "id") in ids:
                continue
            if first_per_store and _get(w, "store") in stores_seen:
                continue
            chosen.append((s, w))
            ids.add(_get(w, "id"))
            stores_seen.add(_get(w, "store"))
    chosen.sort(key=lambda sw: (-sw[0], _pay_price(sw[1])))
    return [w for _, w in chosen]


def find_similar(label: dict, wines: Iterable, stores: Optional[Iterable[str]] = None) -> list:
    """Up to MAX_SIMILAR wines of the label's type from the same region (then a region
    it contains or sits in, then a neighbouring D.O., then the same grape), in ordinary
    bottles at ordinary prices. For when find_matches() comes back empty."""
    lab = _label_profile(label)
    if not lab.wine_type and not lab.regions:
        return []    # nothing to be similar to
    lo, hi = SIMILAR_PRICE_RANGE
    tiers: list[list] = [[], [], [], []]     # same region, nested, sibling, same grape
    for wine in _in_stores(wines, stores):
        w = _profile(wine)
        if w.odd_format or not lo <= _pay_price(wine) <= hi or not w.types:
            continue
        if lab.wine_type and not _types_compatible(lab.wine_type, w.types):
            continue
        relation = _region_relation(lab.regions, w.regions)
        if relation in ("same", "nested", "sibling"):
            tiers[("same", "nested", "sibling").index(relation)].append((wine, w))
        elif lab.grapes and lab.grapes & w.grapes:
            tiers[3].append((wine, w))

    out, taken, per_store = [], set(), {}
    for tier in tiers:
        if len(out) >= MAX_SIMILAR or not tier:
            continue
        prices = sorted(_pay_price(wine) for wine, _ in tier)
        median = prices[len(prices) // 2]

        def rank(item):
            # Closest aging first (a gran reserva -> reserva before joven; unknown in the
            # middle), then the same grape, then the price nearest the tier's median.
            wine, w = item
            aging_gap = (abs(AGING_RANK[lab.aging] - AGING_RANK[w.aging]) if w.aging else 2) \
                if lab.aging else 0
            same_grape = bool(lab.grapes & w.grapes)
            return (aging_gap, not same_grape, abs(math.log(_pay_price(wine) / median)),
                    _pay_price(wine))

        ranked = sorted(tier, key=rank)
        # At most SIMILAR_PER_STORE per store, unless the other stores have nothing left.
        for capped in (True, False):
            for wine, _ in ranked:
                if len(out) >= MAX_SIMILAR:
                    break
                store, wine_id = _get(wine, "store"), _get(wine, "id")
                if wine_id in taken or (capped and per_store.get(store, 0) >= SIMILAR_PER_STORE):
                    continue
                out.append(wine)
                taken.add(wine_id)
                per_store[store] = per_store.get(store, 0) + 1
    return out
