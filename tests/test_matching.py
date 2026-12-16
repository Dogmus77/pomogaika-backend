import pytest

from matching import MAX_MATCHES, MAX_SIMILAR, SIMILAR_PRICE_RANGE, find_matches, find_similar, normalize


def ids(wines):
    return [w["id"] for w in wines]


def label(producer=None, name=None, wine_type=None, region=None, grape=None, terms=()):
    return {"producer": producer, "name": name, "wine_type": wine_type, "region": region,
            "grape": grape, "vintage": None, "search_terms": list(terms)}


# --- normalize ------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("Vino Tinto Crianza D.O. Rioja 75 cl", "tinto crianza rioja"),
    ("VINO RIOJA MARQUÉS DE CÁCERES CRIANZA 75 CL", "rioja marques caceres crianza"),
    ("Marqués de Cáceres Crianza Rioja 75cl", "marques caceres crianza rioja"),
    ("MQ.CACERES", "marques caceres"),                      # Consum abbreviations
    ("SEÑOR.LLANOS", "senorio llanos"),
    ("Vino Tinto Cza.D.O. Valdepeñas", "tinto crianza valdepenas"),
    ("V.ENTERIZO", "enterizo"),                             # an initial, not the roman V
    ("VINO TINTO FAUSTINO V RESERVA 75 CL", "tinto faustino v reserva"),
    ("Denominación de Origen Calificada Rioja 2019", "rioja"),
    ("Vino Don Simón blanco mini brik 3x187ml", "don simon blanco mini brik"),
    ("Vino Rías Baixas Paco&Lola Albariño botella", "rias baixas paco lola albarino"),
    ("", ""),
    (None, ""),
])
def test_normalize(raw, expected):
    assert normalize(raw) == expected


# --- find_matches ---------------------------------------------------------------------

MDC_CRIANZA = {"masymas_786", "consum_12324", "froiz_8045", "condis_621140"}


def test_same_wine_across_chains(catalogue):
    found = find_matches(label("Marqués de Cáceres", "Crianza", "tinto", "Rioja", "Tempranillo"), catalogue)
    # Not the reserva, the white or the rosé, and not "Vino Tinto Región Cáceres" (HABLA).
    assert set(ids(found)) == MDC_CRIANZA


@pytest.mark.parametrize("producer", ["MARQUES DE CACERES", "Cáceres, Marqués de", "Bodegas Marqués de Cáceres"])
def test_accents_case_word_order_and_company_words(catalogue, producer):
    found = find_matches(label(producer, "Crianza", "tinto", "Rioja"), catalogue)
    assert set(ids(found)) == MDC_CRIANZA


def test_aging_must_agree(catalogue):
    found = find_matches(label("Marqués de Cáceres", "Reserva", "tinto", "Rioja"), catalogue)
    assert set(ids(found)) == {"consum_12732", "froiz_15712"}


def test_type_must_agree(catalogue):
    found = find_matches(label("Marqués de Cáceres", None, "rosado", "Rioja"), catalogue)
    assert ids(found) == ["consum_12734"]


def test_campo_viejo_is_not_vina_campo_or_campo_de_gules(catalogue):
    found = ids(find_matches(label("Campo Viejo", "Crianza", "tinto", "Rioja"), catalogue))
    assert {"masymas_793", "froiz_20342", "consum_12760", "condis_621117"} <= set(found)
    assert not {"synthetic_vina_campo", "masymas_5884", "mercadona_67024"} & set(found)


def test_vina_campo_is_not_campo_viejo(catalogue):
    found = ids(find_matches(label("Viña Campo", None, "tinto", "Rioja"), catalogue))
    assert found == ["synthetic_vina_campo"]


def test_brand_found_in_the_wine_name_not_the_producer(catalogue):
    # The producer is Torres; most chains list the wine under its own name.
    found = find_matches(label("Familia Torres", "Sangre de Toro", "tinto", "Catalunya",
                               terms=["Torres", "Sangre de Toro"]), catalogue)
    assert set(ids(found)) == {"masymas_207", "consum_12750", "condis_621753", "froiz_7261"}


def test_producer_written_together(catalogue):
    found = ids(find_matches(label("Prado Rey", "Roble", "tinto", "Ribera del Duero"), catalogue))
    assert {"masymas_8281", "froiz_49760"} <= set(found)
    assert "froiz_207339" not in found          # the Valdelayegua crianza


def test_cuvee_name_decides(catalogue):
    found = find_matches(label("Juvé & Camps", "Cinta Púrpura Brut Reserva", "cava", "Corpinnat"), catalogue)
    assert ids(found) == ["condis_618005"]      # not Cinta Rosé, not Reserva de la Familia


def test_roman_numerals(catalogue):
    assert find_matches(label("Faustino", "I Gran Reserva", "tinto", "Rioja"), catalogue) == []
    found = ids(find_matches(label("Faustino", "VII", "tinto", "Rioja"), catalogue))
    assert set(found[:2]) == {"masymas_9533", "masymas_208"}
    assert "masymas_6908" not in found          # Faustino Rivero is another bodega


def test_sibling_region_is_another_wine(catalogue):
    # The catalogue tags this albariño as tinto; the white grape wins.
    found = find_matches(label("Cepas Galegas", "Albariño", "blanco", "Rías Baixas", "Albariño"), catalogue)
    assert ids(found) == ["froiz_46508"]        # not their Ribeiro or Ribeira Sacra


def test_best_first_capped_and_odd_formats_last(catalogue):
    found = ids(find_matches(label("Ramón Bilbao", "Crianza", "tinto", "Rioja"), catalogue))
    assert len(found) <= MAX_MATCHES
    assert set(found[:4]) == {"masymas_1617", "consum_13251", "froiz_44033", "condis_621354"}
    assert "consum_30640" not in found          # gift box, aging unknown


def test_only_enabled_stores(catalogue):
    found = find_matches(label("Marqués de Cáceres", "Crianza", "tinto", "Rioja"), catalogue, ["consum"])
    assert ids(found) == ["consum_12324"]


def test_unknown_or_generic_producer_matches_nothing(catalogue):
    assert find_matches(label("Vega Sicilia", "Valbuena 5º", "tinto", "Ribera del Duero"), catalogue) == []
    assert find_matches(label("Bodegas", "Crianza", "tinto", "Rioja"), catalogue) == []
    assert find_matches(label(None, None, "tinto", "Rioja"), catalogue) == []


# --- find_similar ---------------------------------------------------------------------

def _sane(wine):
    price = wine["discount_price"] or wine["price"]
    lo, hi = SIMILAR_PRICE_RANGE
    return lo <= price <= hi and "brik" not in wine["name"].lower() and "magnum" not in wine["name"].lower()


def test_similar_same_type_and_region(catalogue):
    found = find_similar(label("Vega Sicilia", "Valbuena 5º", "tinto", "Ribera del Duero", "Tinto Fino"), catalogue)
    assert 0 < len(found) <= MAX_SIMILAR
    assert all(w["wine_type"] == "tinto" and w["region"] == "Ribera del Duero" for w in found)
    assert all(_sane(w) for w in found)
    assert found[0]["id"] == "froiz_13929"      # the one that names its grape (tempranillo = tinto fino)


def test_similar_prefers_closest_aging_and_skips_odd_prices(catalogue):
    found = find_similar(label("Faustino", "I Gran Reserva", "tinto", "Rioja"), catalogue)
    assert found[0]["id"] == "froiz_4006"       # the only gran reserva
    assert all(w["wine_type"] == "tinto" and w["region"] == "Rioja" for w in found)
    assert "masymas_9533" not in ids(found)      # 1.79 EUR
    assert all(_sane(w) for w in found)


def test_similar_falls_back_to_grape(catalogue):
    found = ids(find_similar(label("Château X", None, "tinto", "Bordeaux", "Merlot"), catalogue))
    assert {"mercadona_23677", "masymas_4092"} <= set(found)


def test_similar_respects_stores_and_spreads_them(catalogue):
    found = find_similar(label("Unknown", None, "tinto", "Rioja"), catalogue, ["consum", "masymas"])
    assert len(found) == MAX_SIMILAR
    assert {w["store"] for w in found} == {"consum", "masymas"}


def test_similar_needs_something_to_compare(catalogue):
    assert find_similar(label("Unknown", None, None, None), catalogue) == []


def test_every_store_before_a_second_listing_from_one_store(catalogue):
    found = find_matches(label("C.V.N.E.", "Cune Crianza", "tinto", "Rioja", terms=["Cune"]), catalogue)
    # Consum lists Cune Crianza twice; the five slots go to five chains.
    assert len(found) == MAX_MATCHES
    assert {w["store"] for w in found} == {"consum", "masymas", "mercadona", "froiz", "condis"}


def test_numeric_brand(catalogue):
    found = ids(find_matches(label("Condado de Oriza", "409", "tinto", "Ribera del Duero", terms=["409"]), catalogue))
    assert set(found) == {"consum_28155", "masymas_8683", "condis_621828"}


@pytest.mark.parametrize("raw, expected", [
    ("VINO CON.ORIZA TINTO 409 75 CL", "oriza tinto 409"),
    ("Vino Magnum 1,5 L", "magnum"),
    ("Media botella 37,5 cl", "media"),
])
def test_normalize_volumes(raw, expected):
    assert normalize(raw) == expected
