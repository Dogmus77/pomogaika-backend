"""
Wine Parser PoC - Consum & Mercadona
Fetching wine data from Spanish supermarkets
"""

import http.cookiejar
import re
import threading
import time
import unicodedata
import requests
import json
from dataclasses import dataclass, asdict
from typing import Optional
from enum import Enum


class WineType(Enum):
    TINTO = "tinto"
    BLANCO = "blanco"
    ROSADO = "rosado"
    ESPUMOSO = "espumoso"
    CAVA = "cava"


class Store(Enum):
    # DIA left in 2.4: dia.es blocks automated access.
    MERCADONA = "mercadona"
    CONSUM = "consum"
    MASYMAS = "masymas"
    CONDIS = "condis"
    FROIZ = "froiz"
    HIPERBER = "hiperber"   # new in 2.4


def _wine_type_from_name(name: str) -> Optional[str]:
    """Wine type from a product name, in the same order as every parser's _extract_wine_type
    (so "Cava brut rosado" is a rosado here too); champagne counts as cava, as at Condis."""
    name_lower = name.lower()
    for word in ("tinto", "blanco", "rosado", "cava", "espumoso"):
        if word in name_lower:
            return word
    if "champagne" in name_lower or "champán" in name_lower or "champan" in name_lower:
        return WineType.CAVA.value
    return None


@dataclass
class Wine:
    """Unified wine data structure"""
    id: str
    name: str
    brand: str
    price: float
    price_per_liter: float
    store: str
    url: str
    image_url: Optional[str] = None
    ean: Optional[str] = None  # Consum only
    region: Optional[str] = None  # DO Rioja, Ribera del Duero, etc.
    wine_type: Optional[str] = None
    discount_price: Optional[float] = None
    discount_percent: Optional[int] = None


class ConsumParser:
    """
    Parser for tienda.consum.es
    Uses REST API with postal code binding
    """
    
    BASE_URL = "https://tienda.consum.es/api/rest/V1.0"
    
    def __init__(self, postal_code: str = "46001"):
        self.postal_code = postal_code
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)",
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9",
        })
    
    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        """Search wines by type or custom query"""
        query = custom_query if custom_query else f"vino {wine_type.value}"
        
        # New Consum API endpoint (changed from /catalog/product)
        url = f"{self.BASE_URL}/catalog/searcher/products"
        params = {
            "q": query,
            "limit": limit,
            "showRecommendations": "false",
            "showProducts": "true",
            "showRecipes": "false"
        }
        
        try:
            response = self.session.get(url, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()
            
            wines = []
            
            # Try different response structures
            products = []
            if isinstance(data, dict):
                # New structure: catalog is a dict with 'products' key inside
                catalog = data.get("catalog", {})
                
                if isinstance(catalog, dict):
                    products = catalog.get("products", [])
                elif isinstance(catalog, list):
                    products = catalog
                
                # Fallback to other keys
                if not products:
                    products = data.get("products", data.get("results", data.get("items", [])))
                    
            elif isinstance(data, list):
                products = data
            
            for item in products:
                wine = self._parse_product(item)
                if wine:
                    wines.append(wine)
            
            print(f"✅ Consum: {len(wines)} wines (from {len(products)} products)")
            return wines
            
        except requests.RequestException as e:
            print(f"❌ Consum API error: {e}")
            return []
        except Exception as e:
            print(f"❌ Consum parsing error: {e}")
            return []
    
    def _safe_get(self, data, key, default=None):
        """Safely get value from dict or list"""
        if isinstance(data, dict):
            return data.get(key, default)
        elif isinstance(data, list) and len(data) > 0:
            # If it's a list, try to get from first element
            if isinstance(data[0], dict):
                return data[0].get(key, default)
        return default
    
    def _parse_product(self, item: dict) -> Optional[Wine]:
        """Unified wine data structure"""
        try:
            # Handle both old and new API structures
            if isinstance(item, list):
                if len(item) == 0:
                    return None
                item = item[0] if isinstance(item[0], dict) else {"id": str(item[0])}
            
            # Base data
            product_id = str(item.get("id", ""))
            
            # productData can be dict or list
            product_data = item.get("productData", {})
            if isinstance(product_data, list):
                product_data = product_data[0] if product_data else {}
            
            name = product_data.get("name", "") if isinstance(product_data, dict) else ""
            # Name could also be a dict in some cases
            if isinstance(name, dict):
                name = name.get("name", name.get("value", str(name)))
            name = str(name) if name else ""
            
            brand_data = product_data.get("brand", "") if isinstance(product_data, dict) else ""
            
            # Brand can be string or dict with 'name' key
            if isinstance(brand_data, dict):
                brand = brand_data.get("name", brand_data.get("id", ""))
            else:
                brand = str(brand_data) if brand_data else ""
            
            # Fallback: try direct fields if productData is empty
            if not name:
                fallback_name = item.get("name", item.get("displayName", item.get("title", "")))
                if isinstance(fallback_name, dict):
                    name = fallback_name.get("name", fallback_name.get("value", ""))
                else:
                    name = str(fallback_name) if fallback_name else ""
            if not brand:
                fallback_brand = item.get("brand", item.get("manufacturer", ""))
                if isinstance(fallback_brand, dict):
                    brand = fallback_brand.get("name", fallback_brand.get("id", ""))
                else:
                    brand = str(fallback_brand) if fallback_brand else ""
            
            # EAN код
            ean = product_data.get("ean", "") if isinstance(product_data, dict) else ""
            if isinstance(ean, dict):
                ean = ean.get("value", ean.get("code", ""))
            ean = str(ean) if ean else ""
            
            if not ean:
                fallback_ean = item.get("ean", item.get("gtin", ""))
                if isinstance(fallback_ean, dict):
                    ean = fallback_ean.get("value", fallback_ean.get("code", ""))
                else:
                    ean = str(fallback_ean) if fallback_ean else ""
            
            # Prices - handle different structures
            price_data = item.get("priceData", {})
            if isinstance(price_data, list):
                price_data = price_data[0] if price_data else {}
            
            # Debug price structure (removed)
            
            
            prices = price_data.get("prices", {}) if isinstance(price_data, dict) else {}
            # The current API sends a list: {"id": "PRICE"} and, while the wine is on
            # promotion, {"id": "OFFER_PRICE"} (same platform as Masymas). Taking just
            # the first entry missed every Consum discount.
            offer_price = 0.0
            if isinstance(prices, list):
                by_id = {p.get("id"): p for p in prices if isinstance(p, dict)}
                offer_value = (by_id.get("OFFER_PRICE") or {}).get("value") or {}
                if isinstance(offer_value, dict):
                    offer_price = float(offer_value.get("centAmount", 0) or 0)
                prices = by_id.get("PRICE") or (prices[0] if prices else {})
            
            price = 0.0
            price_per_liter = 0.0
            
            if isinstance(prices, dict):
                # New structure: prices.value.centAmount
                value = prices.get("value", {})
                if isinstance(value, dict):
                    price = float(value.get("centAmount", 0) or 0)
                    price_per_liter = float(value.get("centUnitAmount", 0) or 0)
                
                # Fallback to old structure
                if price == 0:
                    price = float(prices.get("price", 0) or 0)
                if price_per_liter == 0:
                    price_per_liter = float(prices.get("pricePerUnit", 0) or 0)
            
            # Fallback price fields - check priceData directly
            if price == 0 and isinstance(price_data, dict):
                price = float(price_data.get("price", 0) or 0)
                if price == 0:
                    price = float(price_data.get("unitPrice", 0) or 0)
            
            # Fallback to item level
            if price == 0:
                price = float(item.get("price", item.get("unitPrice", 0)) or 0)
            if price_per_liter == 0:
                price_per_liter = float(item.get("pricePerUnit", item.get("referencePrice", 0)) or 0)
            
            # Skip if no valid price
            if price == 0:
                return None
            
            # Discount price: only a real reduction counts
            discount_price = None
            discount_percent = None
            if 0 < offer_price < price:
                discount_price = offer_price
                discount_percent = int(round((1 - offer_price / price) * 100))
            
            # URL and image
            slug = product_data.get("slug", "") if isinstance(product_data, dict) else ""
            if isinstance(slug, dict):
                slug = slug.get("value", slug.get("url", ""))
            slug = str(slug) if slug else ""
            
            if not slug:
                fallback_slug = item.get("slug", item.get("url", ""))
                if isinstance(fallback_slug, dict):
                    slug = fallback_slug.get("value", "")
                else:
                    slug = str(fallback_slug) if fallback_slug else ""
            
            url = f"https://tienda.consum.es/es/p/{slug}/{product_id}" if slug else f"https://tienda.consum.es/es/p/{product_id}"
            
            # Image: prefer media[] array (Consum moved images there, imageURL now 404)
            image_url = ""
            media_list = item.get("media", [])
            if isinstance(media_list, list) and media_list:
                first_media = media_list[0]
                if isinstance(first_media, dict):
                    image_url = first_media.get("url", "")
            if not image_url and isinstance(product_data, dict):
                img = product_data.get("imageURL", product_data.get("image", ""))
                if isinstance(img, dict):
                    image_url = img.get("url", img.get("src", ""))
                else:
                    image_url = str(img) if img else ""
            if not image_url:
                fallback_img = item.get("imageURL", item.get("image", item.get("thumbnail", "")))
                if isinstance(fallback_img, dict):
                    image_url = fallback_img.get("url", fallback_img.get("src", ""))
                else:
                    image_url = str(fallback_img) if fallback_img else ""
            
            # Extract region from name
            region = self._extract_region(name)
            
            return Wine(
                id=f"consum_{product_id}",
                name=name,
                brand=brand,
                price=price,
                price_per_liter=price_per_liter,
                store=Store.CONSUM.value,
                url=url,
                image_url=image_url,
                ean=ean,
                region=region,
                wine_type=self._extract_wine_type(name),
                discount_price=discount_price,
                discount_percent=discount_percent
            )
        except Exception as e:
            print(f"Error parsing Consum product: {e}")
            return None
    
    def _extract_region(self, name: str) -> Optional[str]:
        """Extract DO region from name"""
        regions = [
            "Rioja", "Ribera del Duero", "Rueda", "Rías Baixas",
            "Priorat", "Penedès", "Jumilla", "Toro", "Navarra",
            "La Mancha", "Valdepeñas", "Utiel-Requena", "Cariñena"
        ]
        name_lower = name.lower()
        for region in regions:
            if region.lower() in name_lower:
                return region
        return None
    
    def _extract_wine_type(self, name: str) -> Optional[str]:
        """Extract wine type from name"""
        name_lower = name.lower()
        if "tinto" in name_lower:
            return WineType.TINTO.value
        elif "blanco" in name_lower:
            return WineType.BLANCO.value
        elif "rosado" in name_lower:
            return WineType.ROSADO.value
        elif "cava" in name_lower:
            return WineType.CAVA.value
        elif "espumoso" in name_lower:
            return WineType.ESPUMOSO.value
        return None


class MercadonaParser:
    """
    Parser for tienda.mercadona.es
    Uses Algolia API with warehouse binding
    """
    
    ALGOLIA_APP_ID = "7UZJKL1DJ0"
    ALGOLIA_API_KEY = "9d8f2e39e90df472b4f2e559a116fe17"
    
    # Warehouses by region (from URL index products_prod_XXX_es)
    WAREHOUSES = {
        "valencia": "vlc1",
        "madrid": "mad1",
        "barcelona": "bcn1",
        "sevilla": "svq1",
        "malaga": "agp1",
    }
    
    def __init__(self, warehouse: str = "vlc1"):
        self.warehouse = warehouse
        self.index = f"products_prod_{warehouse}_es"
        self.base_url = f"https://{self.ALGOLIA_APP_ID}-dsn.algolia.net/1/indexes/{self.index}/query"
        
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "x-algolia-api-key": self.ALGOLIA_API_KEY,
            "x-algolia-application-id": self.ALGOLIA_APP_ID,
        })
    
    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        """Search wines by type or custom query"""
        query = custom_query if custom_query else f"vino {wine_type.value}"
        
        payload = {
            "query": query,
            "hitsPerPage": limit,
            "page": 0
        }
        
        try:
            response = self.session.post(self.base_url, json=payload, timeout=15)
            response.raise_for_status()
            data = response.json()
            
            wines = []
            hits = data.get("hits", [])
            for hit in hits:
                wine = self._parse_hit(hit)
                if wine:
                    wines.append(wine)
            
            print(f"✅ Mercadona: {len(wines)} wines (from {len(hits)} hits)")
            return wines
            
        except requests.RequestException as e:
            print(f"❌ Mercadona API error: {e}")
            return []
    
    def _parse_hit(self, hit: dict) -> Optional[Wine]:
        """Unified wine data structure"""
        try:
            product_id = str(hit.get("id", ""))
            name = hit.get("display_name", "")
            brand = hit.get("brand", "")
            
            # Prices
            price_info = hit.get("price_instructions", {})
            price = float(price_info.get("unit_price", 0))
            price_per_liter = float(price_info.get("reference_price", 0))
            
            # Discount
            discount_price = None
            discount_percent = None
            previous_price = price_info.get("previous_unit_price")
            if previous_price:
                discount_price = price
                price = float(previous_price)
                discount_percent = int((1 - discount_price / price) * 100)
            
            # URL
            url = hit.get("share_url", f"https://tienda.mercadona.es/product/{product_id}")
            
            # Image
            image_url = hit.get("thumbnail", "")
            
            return Wine(
                id=f"mercadona_{product_id}",
                name=name,
                brand=brand,
                price=price,
                price_per_liter=price_per_liter,
                store=Store.MERCADONA.value,
                url=url,
                image_url=image_url,
                # EAN code
                region=self._extract_region(name),
                wine_type=self._extract_wine_type(name),
                discount_price=discount_price,
                discount_percent=discount_percent
            )
        except Exception as e:
            print(f"Error parsing Mercadona hit: {e}")
            return None
    
    def _extract_region(self, name: str) -> Optional[str]:
        """Extract DO region from name"""
        regions = [
            "Rioja", "Ribera del Duero", "Rueda", "Rías Baixas",
            "Priorat", "Penedès", "Jumilla", "Toro", "Navarra",
            "La Mancha", "Valdepeñas", "Utiel-Requena", "Cariñena"
        ]
        name_lower = name.lower()
        for region in regions:
            if region.lower() in name_lower:
                return region
        return None
    
    def _extract_wine_type(self, name: str) -> Optional[str]:
        """Extract wine type from name"""
        name_lower = name.lower()
        if "tinto" in name_lower:
            return WineType.TINTO.value
        elif "blanco" in name_lower:
            return WineType.BLANCO.value
        elif "rosado" in name_lower:
            return WineType.ROSADO.value
        elif "cava" in name_lower:
            return WineType.CAVA.value
        elif "espumoso" in name_lower:
            return WineType.ESPUMOSO.value
        return None


# Masymas categories that hold wine: "Vino tinto de mesa", "D.O. Rioja", "Otras D.O.",
# "Cava brut", "Otros espumosos", "Vinos finos y dulces"...
_MASYMAS_WINE_CATEGORY = re.compile(r"vino|cava|espumos|champ[aá]n|champagne|d\.\s?o\b|denominaci|generos|jerez|lambrusco", re.IGNORECASE)

# Hiperber files wine under bare "Tinto", "Blanco", "Rosado", plus "Cava y champagne" and
# "Otros espumosos". Its search also returns "Queso Cava" ("Al corte"), cava glasses
# ("Bazar"), "Sangrías", "Tintos de verano", and "Otros derivados de base vino" (vermouth,
# moscatel, PX, alcohol-free tinto de verano); none of those match. "Bodega" is a promo tag
# that comes with every discounted bottle and says nothing about the product.
_HIPERBER_WINE_CATEGORY = re.compile(r"^(?:tinto|blanco|rosado)$|cava|champ[aá]n|champagne|espumos", re.IGNORECASE)


def _wine_type_from_categories(cat_names: list) -> Optional[str]:
    """Wine type from store category names ("Tinto", "Vino tinto de mesa", "Cava brut",
    "Otros espumosos"), first category that says one."""
    for cat in cat_names:
        c = cat.lower()
        if "cava" in c or "champ" in c:
            return WineType.CAVA.value
        if "espumos" in c:
            return WineType.ESPUMOSO.value
        for word in ("rosado", "blanco", "tinto"):
            if word in c:
                return word
    return None


class MasymasParser:
    """
    Parser for tienda.masymas.com
    Regional chain: Valencia, Alicante, Murcia
    Uses Aktios Digital Services platform with REST API.
    HiperberParser (same platform) reuses all of this through the class attributes below.

    API endpoint: /api/rest/V1.0/catalog/searcher/products
    No auth required — public search API.

    Product structure:
      catalog.products[].id, .ean, .productData.name, .productData.brand.name,
      .productData.imageURL, .productData.url,
      .priceData.prices[{id:"PRICE", value:{centAmount, centUnitAmount}}]
      .priceData.prices[{id:"OFFER_PRICE", ...}]  (if discounted)
      .offers[] (promotion details)
      .categories[].name  (e.g. "D.O. Rioja", "Vino tinto de mesa")
    """

    STORE = Store.MASYMAS
    LABEL = "Masymas"
    BASE_URL = "https://tienda.masymas.com"
    SEARCH_PATH = "/api/rest/V1.0/catalog/searcher/products"
    WINE_CATEGORY = _MASYMAS_WINE_CATEGORY
    TYPE_QUERIES: dict = {}   # per-type search text when "vino <type>" finds too little

    def __init__(self, postal_code: str = "46001"):
        self.postal_code = postal_code
        self.api_url = f"{self.BASE_URL}{self.SEARCH_PATH}"
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Accept-Language": "es-ES,es;q=0.9",
            "Referer": f"{self.BASE_URL}/es",
            "Origin": self.BASE_URL,
        })

    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        """Search wines by type via the Aktios REST API"""
        label = self.LABEL
        query = custom_query or self.TYPE_QUERIES.get(wine_type) or f"vino {wine_type.value}"

        params = {
            "q": query,
            "limit": min(limit, 40),  # API max is 40 per request
            "showRecommendations": "false",
            "showProducts": "true",
            "showRecipes": "false",
        }

        try:
            response = self.session.get(self.api_url, params=params, timeout=15)
            print(f"🔍 {label}: status={response.status_code}, url={response.url}")
            response.raise_for_status()
            data = response.json()

            wines = []
            catalog = data.get("catalog", {})

            if not isinstance(catalog, dict):
                print(f"⚠️ {label}: unexpected catalog type: {type(catalog)}, keys: {list(data.keys()) if isinstance(data, dict) else 'not dict'}")
                return []

            products = catalog.get("products", [])
            total_count = catalog.get("totalCount", 0)
            print(f"🔍 {label}: totalCount={total_count}, products in response={len(products)}")

            for item in products:
                wine = self._parse_product(item, wine_type)
                if wine:
                    wines.append(wine)
                else:
                    # Debug: why was product skipped?
                    pid = item.get("id", "?")
                    pname = item.get("productData", {}).get("name", "?") if isinstance(item.get("productData"), dict) else "?"
                    pd = item.get("priceData", {})
                    prices = pd.get("prices", []) if isinstance(pd, dict) else []
                    price_val = 0
                    for p in prices:
                        if isinstance(p, dict) and p.get("id") == "PRICE":
                            v = p.get("value", {})
                            price_val = v.get("centAmount", 0) if isinstance(v, dict) else 0
                    print(f"⚠️ {label}: skipped product id={pid} name='{pname}' price={price_val}")

            print(f"✅ {label}: {len(wines)} wines (from {len(products)} products)")
            return wines

        except requests.RequestException as e:
            print(f"❌ {label} API error: {e}")
            return []
        except Exception as e:
            print(f"❌ {label} parsing error: {e}")
            return []

    def _parse_product(self, item: dict, search_type: WineType) -> Optional[Wine]:
        """Parse an Aktios API product into a Wine object"""
        try:
            product_id = str(item.get("id", ""))
            ean = str(item.get("ean", "")) or None
            
            product_data = item.get("productData", {})
            if not isinstance(product_data, dict):
                return None
            
            name = str(product_data.get("name", ""))
            if not name:
                return None
            
            # Brand
            brand_data = product_data.get("brand", {})
            brand = brand_data.get("name", "") if isinstance(brand_data, dict) else str(brand_data)
            
            # Prices
            price_data = item.get("priceData", {})
            prices = price_data.get("prices", []) if isinstance(price_data, dict) else []
            
            price = 0.0
            price_per_liter = 0.0
            offer_price = 0.0
            discount_price = None
            discount_percent = None

            for p in prices:
                if not isinstance(p, dict):
                    continue
                pid = p.get("id", "")
                value = p.get("value", {})
                if not isinstance(value, dict):
                    continue

                if pid == "PRICE":
                    price = float(value.get("centAmount", 0) or 0)
                    price_per_liter = float(value.get("centUnitAmount", 0) or 0)
                elif pid == "OFFER_PRICE":
                    offer_price = float(value.get("centAmount", 0) or 0)

            if price == 0:
                return None

            # Discount: only an offer price below the regular one. An OFFER_PRICE equal to
            # PRICE used to come through as a "discount" with no percent.
            if 0 < offer_price < price:
                discount_price = offer_price
                discount_percent = int((1 - offer_price / price) * 100)

            # URL and image
            product_url = product_data.get("url", "")
            if not product_url:
                product_url = f"{self.BASE_URL}/es/p/{product_id}"

            image_url = product_data.get("imageURL", "")

            # Aktios full-text search matches any word of the query: "vino ecologico" also
            # brings organic eggs, oat drinks, baby food and beef, which then landed in the
            # catalogue as red wine. Trust the product's category; keep products without one.
            categories = item.get("categories", [])
            cat_names = [c.get("name", "") for c in categories if isinstance(c, dict)]
            wine_cats = [c for c in cat_names if self.WINE_CATEGORY.search(c)]
            if cat_names and not wine_cats:
                return None

            # Region from categories
            region = None
            for cat in categories:
                cat_name = cat.get("name", "") if isinstance(cat, dict) else ""
                if "D.O." in cat_name or "D.o." in cat_name:
                    # Extract DO name: "D.O. Rioja" -> "Rioja"
                    region = cat_name.replace("D.O. ", "").replace("D.o. ", "").strip()
                    break
            
            # Fallback: extract region from name
            if not region:
                region = self._extract_region(name)
            
            # Wine type from the name, then the wine category, then the search. The search
            # type alone is a guess: premium queries ("albariño rias baixas") run as "tinto".
            wine_type = (self._extract_wine_type(name)
                         or _wine_type_from_categories(wine_cats)
                         or search_type.value)

            return Wine(
                id=f"{self.STORE.value}_{product_id}",
                name=name,
                brand=brand,
                price=price,
                price_per_liter=price_per_liter,
                store=self.STORE.value,
                url=product_url,
                image_url=image_url or None,
                ean=ean,
                region=region,
                wine_type=wine_type,
                discount_price=discount_price,
                discount_percent=discount_percent,
            )
        except Exception as e:
            print(f"Error parsing {self.LABEL} product: {e}")
            return None
    
    def _extract_region(self, name: str) -> Optional[str]:
        """Extract DO region from wine name"""
        regions = [
            "Rioja", "Ribera del Duero", "Rueda", "Rías Baixas",
            "Priorat", "Penedès", "Jumilla", "Toro", "Navarra",
            "La Mancha", "Valdepeñas", "Utiel-Requena", "Cariñena",
            "Somontano", "Campo de Borja", "Bierzo", "Yecla",
            "Valdeorras", "Alicante", "Valencia",
        ]
        name_lower = name.lower()
        for region in regions:
            if region.lower() in name_lower:
                return region
        return None
    
    def _extract_wine_type(self, name: str) -> Optional[str]:
        """Extract wine type from name"""
        name_lower = name.lower()
        if "tinto" in name_lower:
            return WineType.TINTO.value
        elif "blanco" in name_lower:
            return WineType.BLANCO.value
        elif "rosado" in name_lower:
            return WineType.ROSADO.value
        elif "cava" in name_lower:
            return WineType.CAVA.value
        elif "espumoso" in name_lower:
            return WineType.ESPUMOSO.value
        return None


class HiperberParser(MasymasParser):
    """
    Parser for tienda.hiperber.com
    Regional chain: Alicante, Murcia, Valencia
    Same Aktios platform and JSON as Masymas (PRICE / OFFER_PRICE, dated offers[], EAN,
    images, categories); only the domain, store id and wine categories differ.
    """

    STORE = Store.HIPERBER
    LABEL = "Hiperber"
    BASE_URL = "https://tienda.hiperber.com"
    WINE_CATEGORY = _HIPERBER_WINE_CATEGORY
    # "vino cava" finds 1 product at Hiperber, "cava" finds the cava shelf
    TYPE_QUERIES = {WineType.CAVA: "cava"}


# Alcampo categoryPath: ["Bebidas", "Vino Tinto", "Vinos D.O. Ca. Rioja", "Vino Crianza"], or a
# promo path for wines in the leaflet: ["Folletos y Promociones", "Los brindis que nos gustan",
# "Vinos tintos"], ["Campañas", "Producto Local La Rioja", "Bodega y Bebidas"].
_ALCAMPO_WINE_SEGMENT = re.compile(r"vino|cava|champ[aá]n|champagne|espumos", re.IGNORECASE)
_ALCAMPO_NOT_WINE_LEAF = re.compile(r"sidra|sangr[ií]a|licor|cervez|vermut|vermouth", re.IGNORECASE)
_ALCAMPO_WINE_NAME = re.compile(r"\b(?:vino|vinho|cava|champagne|champ[aá]n|espumoso|frizzante|lambrusco)\b", re.IGNORECASE)
# Gift boxes are priced per box of 2-3 bottles (+ glasses); cooking wine is not for the table.
_ALCAMPO_SKIP_NAME = re.compile(r"\bes(?:c)?tuche|\blotes?\b|para cocinar", re.IGNORECASE)
_VOLUME = re.compile(r"(?:(\d+)\s*x\s*)?(\d+(?:[.,]\d+)?)\s*(ml|cl|l)\b", re.IGNORECASE)
_REGIONS = [
    "Rioja", "Ribera del Duero", "Rueda", "Rías Baixas", "Ribeiro", "Valdeorras",
    "Bierzo", "Priorat", "Penedès", "Jumilla", "Toro", "Navarra", "La Mancha",
    "Valdepeñas", "Utiel-Requena", "Cariñena", "Somontano", "Campo de Borja",
    "Yecla", "Cigales", "Alicante", "Valencia",
]


def _fold(text: str) -> str:
    """Lowercase without accents: "Rias Baixas" must find "Rías Baixas"."""
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")


def _region_from_text(text: str) -> Optional[str]:
    folded = _fold(text)
    for region in _REGIONS:
        if _fold(region) in folded:
            return region
    return None


def _litres(text: str) -> Optional[float]:
    """Bottle volume from "botella de 75 cl.", "brik 1 l.", "3 x 200 ml.", "750ml"."""
    found = None
    for m in _VOLUME.finditer(text or ""):
        found = m   # the last one: "Vino ... 75 cl" names the size at the end
    if not found:
        return None
    count = int(found.group(1) or 1)
    amount = float(found.group(2).replace(",", "."))
    litres = amount / {"ml": 1000, "cl": 100, "l": 1}[found.group(3).lower()]
    return count * litres if 0 < count * litres <= 10 else None


class AlcampoBlocked(Exception):
    pass


# The site sits behind AWS WAF. After a block or challenge, leave it alone for a while: the
# catalogue keeps the last Alcampo wines for STORE_CARRYOVER_SECONDS in main.py anyway.
_ALCAMPO_COOLDOWN_SECONDS = 2 * 3600
_alcampo_blocked_until = 0.0


class AlcampoParser:
    """
    Parser for www.compraonline.alcampo.es (Alcampo online, all Spain)
    Ocado-platform JSON search, public, no login:
      GET /api/webproductpagews/v6/product-pages/search?q=..&tag=web&maxPageSize=N&maxProductsToDecorate=N
    Products are productGroups[].decoratedProducts[]: retailerProductId, name, brand,
      price.amount        what the shopper pays now
      promoPrice.amount   only on a straight price cut; price is then the regular price
      unitPrice           {price.amount, unitName: EACH | PER_LITRE | PER_100ML}
      promotions[]        texts: "2x1 (19/11/26_31/12/26)", "Producto en Folleto (...)",
                          "Club Alcampo 25% dto acumulado en tu tarjeta" -- none of these is a
                          lower shelf price, so they are not discounts here
      images[], categoryPath[], available
    One page holds up to 300 products, so each query is one request (no nextPageToken
    paging): 4 types + 10 premium queries = 14 requests per refresh, one at a time,
    capped at MAX_REQUESTS.

    Bot protection: the site is behind AWS WAF. This client sends no cookies, no tokens and no
    browser disguise. A 403/405/429, a WAF challenge, or a non-JSON answer stops Alcampo for
    the rest of the refresh and for _ALCAMPO_COOLDOWN_SECONDS, and is logged.
    """

    SITE_URL = "https://www.compraonline.alcampo.es"
    API_URL = SITE_URL + "/api/webproductpagews/v6/product-pages/search"
    MAX_PAGE_SIZE = 300
    MAX_REQUESTS = 15
    TYPE_QUERIES = {WineType.CAVA: "cava"}   # "vino cava" finds 4 products, "cava" the shelf

    def __init__(self, postal_code: str = "46001"):
        self.postal_code = postal_code   # prices are the site's default (visitor) prices
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self.session.cookies.set_policy(http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        self.requests_made = 0
        self._blocked = False
        self._lock = threading.Lock()

    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        query = custom_query or self.TYPE_QUERIES.get(wine_type) or f"vino {wine_type.value}"
        size = max(1, min(limit, self.MAX_PAGE_SIZE))
        try:
            data = self._get(query, size)
        except AlcampoBlocked:
            return []
        except requests.RequestException as e:
            print(f"❌ Alcampo API error: {e}")
            return []
        except ValueError as e:
            print(f"❌ Alcampo: bad JSON for '{query}': {e}")
            return []
        if data is None:
            return []

        products, seen = [], set()
        for group in data.get("productGroups") or []:
            for p in group.get("decoratedProducts") or []:
                pid = p.get("retailerProductId") if isinstance(p, dict) else None
                if pid and pid not in seen:
                    seen.add(pid)
                    products.append(p)
        wines = [w for w in (self._parse_product(p, wine_type) for p in products) if w]
        print(f"✅ Alcampo: {len(wines)} wines (from {len(products)} products) for '{query}'")
        return wines

    def _get(self, query: str, size: int) -> Optional[dict]:
        """One search request, or None when out of budget / cooling down; raises
        AlcampoBlocked on a block or challenge."""
        global _alcampo_blocked_until
        with self._lock:   # one request at a time
            if self._blocked or time.time() < _alcampo_blocked_until:
                raise AlcampoBlocked()
            if self.requests_made >= self.MAX_REQUESTS:
                print(f"⚠️ Alcampo: request budget ({self.MAX_REQUESTS}) spent, skipping '{query}'")
                return None
            self.requests_made += 1
            response = self.session.get(self.API_URL, timeout=20, params={
                "q": query, "tag": "web", "maxPageSize": size, "maxProductsToDecorate": size,
            })
            waf = response.headers.get("x-amzn-waf-action")
            content_type = response.headers.get("content-type", "")
            if response.status_code in (403, 405, 429) or waf or "json" not in content_type:
                self._blocked = True
                _alcampo_blocked_until = time.time() + _ALCAMPO_COOLDOWN_SECONDS
                print(f"⛔ Alcampo blocked us (HTTP {response.status_code}, waf={waf}, "
                      f"type={content_type}); no Alcampo requests for {_ALCAMPO_COOLDOWN_SECONDS // 3600} h")
                raise AlcampoBlocked()
            response.raise_for_status()
            return response.json()

    def _parse_product(self, p: dict, search_type: WineType) -> Optional[Wine]:
        try:
            product_id = str(p.get("retailerProductId") or "")
            name = " ".join(str(p.get("name") or "").split())
            if not product_id or not name or p.get("available") is False:
                return None

            # Wine only. The category path names the shelf, or a leaflet/campaign whose
            # last segment is "Bodega" / "Bodega y Bebidas": then the name has to say wine.
            path = [str(c) for c in (p.get("categoryPath") or [])]
            wine_path = any(_ALCAMPO_WINE_SEGMENT.search(c) for c in path)
            if not wine_path and not (any("bodega" in c.lower() for c in path) and _ALCAMPO_WINE_NAME.search(name)):
                return None
            if path and _ALCAMPO_NOT_WINE_LEAF.search(path[-1]) and not _ALCAMPO_WINE_SEGMENT.search(path[-1]):
                return None   # "Sidras", "Sangrías"
            if _ALCAMPO_SKIP_NAME.search(name):
                return None

            price = float((p.get("price") or {}).get("amount") or 0)
            if price <= 0:
                return None
            promo = float((p.get("promoPrice") or {}).get("amount") or 0)
            discount_price = discount_percent = None
            if 0 < promo < price:
                discount_price = promo
                discount_percent = int((1 - promo / price) * 100)

            unit = p.get("unitPrice") or {}
            unit_amount = float((unit.get("price") or {}).get("amount") or 0)
            unit_name = unit.get("unitName")
            if unit_name == "PER_LITRE" and unit_amount > 0:
                price_per_liter = unit_amount
            elif unit_name == "PER_100ML" and unit_amount > 0:
                price_per_liter = unit_amount * 10
            else:
                litres = _litres(p.get("packSizeDescription") or "") or _litres(name) or 0.75
                price_per_liter = price / litres
            price_per_liter = round(price_per_liter, 2)

            images = p.get("images") or []
            image_url = (images[0].get("src") if images and isinstance(images[0], dict) else None) \
                or (p.get("image") or {}).get("src") or None

            region = _region_from_text(name)
            if not region:
                for seg in path:   # "Vinos D.O. Ca. Rioja", "D.O. Valdepeñas"; not "Rueda y otras D.O.s ..."
                    if re.match(r"(?:vinos\s+)?d\.\s?o\.(?:\s?ca\.)?\s", seg, re.IGNORECASE):
                        region = _region_from_text(seg)
                        if region:
                            break

            return Wine(
                id=f"alcampo_{product_id}",
                name=name,
                brand=str(p.get("brand") or ""),
                price=price,
                price_per_liter=price_per_liter,
                store="alcampo",  # not a Store member: Alcampo is off (AWS WAF blocks non-browser clients)
                url=f"{self.SITE_URL}/products/{product_id}",   # 301 to the slug URL
                image_url=image_url,
                ean=None,
                region=region,
                wine_type=_wine_type_from_name(name) or search_type.value,
                discount_price=discount_price,
                discount_percent=discount_percent,
            )
        except Exception as e:
            print(f"Error parsing Alcampo product: {e}")
            return None


class CondisParser:
    """
    Parser for compraonline.condis.es
    Regional chain: Cataluña (Barcelona area)

    Uses Empathy.co search API — public, no auth required.
    Endpoint: https://api.staging.empathy.co/search/v1/query/condis/search
    Store ID: 718

    Product data includes: name, brand, price (regular + discounted),
    category hierarchy with variety (D.O.), images via CDN.
    Has product_type field for reliable wine filtering.
    """

    EMPATHY_URL = "https://api.staging.empathy.co/search/v1/query/condis/search"
    CDN_URL = "https://cdn.condis.es/fit-in/496x436/es/products"
    STORE_ID = "718"
    SITE_URL = "https://compraonline.condis.es"

    def __init__(self, postal_code: str = "46001"):
        self.postal_code = postal_code
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        })

    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        """Search wines via Empathy.co API"""
        query = custom_query if custom_query else f"vino {wine_type.value}"

        params = {
            "query": query,
            "lang": "es",
            "store": self.STORE_ID,
            "start": 0,
            "rows": min(limit, 24),
        }

        try:
            response = self.session.get(self.EMPATHY_URL, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            wines = []
            catalog = data.get("catalog", {})
            docs = catalog.get("content", [])

            for doc in docs:
                wine = self._parse_doc(doc, wine_type)
                if wine:
                    wines.append(wine)

            print(f"\u2705 Condis: {len(wines)} wines (from {len(docs)} docs)")
            return wines

        except requests.RequestException as e:
            print(f"\u274C Condis API error: {e}")
            return []
        except Exception as e:
            print(f"\u274C Condis parsing error: {e}")
            return []

    def _parse_doc(self, doc: dict, search_type: WineType) -> Optional[Wine]:
        """Parse Empathy.co search result into Wine object"""
        try:
            product_id = str(doc.get("id", doc.get("externalId", "")))
            name = doc.get("description", "")
            if not name:
                return None

            brand = doc.get("brand", "")

            # Price
            price_data = doc.get("price", {})
            if isinstance(price_data, dict):
                price = float(price_data.get("regular", 0) or 0)
                current = float(price_data.get("current", 0) or 0)
                discounted = float(price_data.get("discounted", 0) or 0)
            else:
                price = float(price_data or 0)
                current = price
                discounted = 0

            if price == 0 and current > 0:
                price = current
            if price == 0:
                return None

            # Discount
            discount_price = None
            discount_percent = None
            if discounted > 0 and discounted < price:
                discount_price = discounted
                discount_percent = int((1 - discounted / price) * 100)
            elif current > 0 and current < price:
                discount_price = current
                discount_percent = int((1 - current / price) * 100)

            # Price per liter from pum field: "9,53€/Litro"
            price_per_liter = 0.0
            pum = doc.get("pum", "")
            if pum:
                import re
                pum_match = re.search(r'([\d,]+)', pum)
                if pum_match:
                    price_per_liter = float(pum_match.group(1).replace(",", "."))

            # Image — always use CDN (site requires auth, returns 307)
            image_url = f"{self.CDN_URL}/{product_id}.jpg"

            # URL
            url_path = doc.get("url", "")
            if url_path and url_path.startswith("/"):
                product_url = f"{self.SITE_URL}{url_path}"
            elif url_path:
                product_url = url_path
            else:
                product_url = f"{self.SITE_URL}/p/{product_id}"

            # Region from variety field: "Tintos d.o. catalanas", "Blancos otras d.o."
            region = None
            variety = doc.get("variety", "")
            if variety:
                region = self._extract_region_from_variety(variety)
            if not region:
                region = self._extract_region(name)

            # Wine type
            wine_type = self._extract_wine_type(name)
            if not wine_type:
                # Try from family/category
                family = doc.get("family", "")
                if "tinto" in family.lower():
                    wine_type = WineType.TINTO.value
                elif "blanco" in family.lower():
                    wine_type = WineType.BLANCO.value
                elif "rosado" in family.lower():
                    wine_type = WineType.ROSADO.value
                elif "cava" in family.lower() or "champan" in family.lower():
                    wine_type = WineType.CAVA.value
                else:
                    wine_type = search_type.value

            return Wine(
                id=f"condis_{product_id}",
                name=name,
                brand=brand,
                price=price,
                price_per_liter=price_per_liter,
                store=Store.CONDIS.value,
                url=product_url,
                image_url=image_url,
                ean=None,
                region=region,
                wine_type=wine_type,
                discount_price=discount_price,
                discount_percent=discount_percent,
            )
        except Exception as e:
            print(f"Error parsing Condis doc: {e}")
            return None

    def _extract_region_from_variety(self, variety: str) -> Optional[str]:
        """Extract D.O. region from Condis variety field"""
        variety_lower = variety.lower()
        region_map = {
            "rioja": "Rioja",
            "ribera": "Ribera del Duero",
            "rueda": "Rueda",
            "rias baixas": "R\u00EDas Baixas",
            "priorat": "Priorat",
            "pened\u00E8s": "Pened\u00E8s",
            "penedes": "Pened\u00E8s",
            "catalanas": "Cataluña",
            "jumilla": "Jumilla",
            "toro": "Toro",
            "navarra": "Navarra",
            "somontano": "Somontano",
            "campo de borja": "Campo de Borja",
        }
        for key, region in region_map.items():
            if key in variety_lower:
                return region
        return None

    def _extract_region(self, name: str) -> Optional[str]:
        """Extract DO region from wine name"""
        regions = [
            "Rioja", "Ribera del Duero", "Rueda", "R\u00EDas Baixas",
            "Priorat", "Pened\u00E8s", "Jumilla", "Toro", "Navarra",
            "La Mancha", "Valdepe\u00F1as", "Utiel-Requena", "Cari\u00F1ena",
            "Somontano", "Campo de Borja", "Bierzo", "Yecla",
        ]
        name_lower = name.lower()
        for region in regions:
            if region.lower() in name_lower:
                return region
        return None

    def _extract_wine_type(self, name: str) -> Optional[str]:
        """Extract wine type from name"""
        name_lower = name.lower()
        if "tinto" in name_lower:
            return WineType.TINTO.value
        elif "blanco" in name_lower:
            return WineType.BLANCO.value
        elif "rosado" in name_lower:
            return WineType.ROSADO.value
        elif "cava" in name_lower:
            return WineType.CAVA.value
        elif "espumoso" in name_lower:
            return WineType.ESPUMOSO.value
        return None


class FroizParser:
    """
    Parser for supermercado.froiz.com
    Uses public REST API at servicios.froiz.com — clean JSON, no auth required.
    """

    API_URL = "https://servicios.froiz.com/api/v1/products"  # /api/products answers 404 since ~Dec 2026
    IMAGE_CDN = "https://froiz.com/cdn-cgi/imagedelivery/laxGYDNZyT04iZVpzPzryw"
    SITE_URL = "https://supermercado.froiz.com"

    def __init__(self, postal_code: str = "36005"):
        self.postal_code = postal_code
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        })

    def search_wines(self, wine_type: WineType = WineType.TINTO, limit: int = 50, custom_query: str = None) -> list[Wine]:
        """Search wines via Froiz REST API"""
        query = custom_query if custom_query else f"vino {wine_type.value}"

        params = {
            "postalCode": self.postal_code,
            "term": query,
            "page": 1,
            "size": min(limit, 40),
        }

        try:
            response = self.session.get(self.API_URL, params=params, timeout=15)
            response.raise_for_status()
            data = response.json()

            products = data.get("products", [])
            wines = []
            for product in products:
                wine = self._parse_product(product, wine_type)
                if wine:
                    wines.append(wine)

            print(f"\u2705 Froiz: {len(wines)} wines (from {len(products)} products)")
            return wines

        except requests.RequestException as e:
            print(f"\u274C Froiz API error: {e}")
            return []
        except Exception as e:
            print(f"\u274C Froiz parsing error: {e}")
            return []

    def _parse_product(self, product: dict, search_type: WineType) -> Optional[Wine]:
        """Parse Froiz API product into Wine object"""
        try:
            product_id = str(product.get("id", ""))
            name = product.get("name", "")
            if not name:
                return None

            # Skip non-wine products
            name_lower = name.lower()
            exclude_words = [
                "vinagre", "sangr\u00EDa", "mosto", "refresco", "zumo",
                "cafe", "capsula", "nespresso", "pimienta", "pimiento", "especias",
                "jamon", "queso", "aceite", "sal ", "azucar",
            ]
            if any(w in name_lower for w in exclude_words):
                return None

            brand = product.get("brand_name") or ""  # the v1 API sends null for some wines

            # Price
            base_price_str = product.get("base_price", "0")
            order_price_str = product.get("order_price", "0")
            base_price = float(base_price_str) if base_price_str else 0
            order_price = float(order_price_str) if order_price_str else 0

            price = base_price if base_price > 0 else order_price
            if price == 0:
                return None

            # Discount
            discount_price = None
            discount_percent = None
            if order_price > 0 and base_price > 0 and order_price < base_price:
                discount_price = order_price
                discount_percent = int((1 - order_price / base_price) * 100)

            # Price per liter from the bottle size the API gives (e.g. "0.750", "1.000"
            # for a brik); 75 cl only when it's missing
            try:
                ratio = float(product.get("measurement_unit_ratio") or 0)
            except (TypeError, ValueError):
                ratio = 0
            price_per_liter = round(price / (ratio if 0 < ratio <= 5 else 0.75), 2)

            # Image
            image_id = product.get("image_id", "")
            image_url = f"{self.IMAGE_CDN}/{image_id}/desktop" if image_id else None

            # URL
            slug = product.get("slug", "")
            url = f"{self.SITE_URL}/product/{slug}" if slug else f"{self.SITE_URL}"

            # Region from family_name (e.g. "D.o. rioja")
            family = product.get("family_name", "")
            region = self._extract_region_from_family(family)
            if not region:
                region = self._extract_region(name)

            # Wine type
            wine_type_val = self._extract_wine_type(name)
            if not wine_type_val:
                wine_type_val = search_type.value

            return Wine(
                id=f"froiz_{product_id}",
                name=name,
                brand=brand,
                price=price,
                price_per_liter=price_per_liter,
                store=Store.FROIZ.value,
                url=url,
                image_url=image_url,
                region=region,
                wine_type=wine_type_val,
                discount_price=discount_price,
                discount_percent=discount_percent,
            )
        except Exception as e:
            print(f"\u274C Froiz parse error: {e}")
            return None

    def _extract_region_from_family(self, family: str) -> Optional[str]:
        """Extract D.O. region from Froiz family_name field"""
        if not family:
            return None
        family_lower = family.lower()
        region_map = {
            "rioja": "Rioja",
            "ribera del duero": "Ribera del Duero",
            "rias baixas": "R\u00EDas Baixas",
            "ribeiro": "Ribeiro",
            "rueda": "Rueda",
            "valdeorras": "Valdeorras",
            "bierzo": "Bierzo",
            "la mancha": "La Mancha",
            "somontano": "Somontano",
            "jumilla": "Jumilla",
            "toro": "Toro",
            "cigales": "Cigales",
            "navarra": "Navarra",
            "valdepe\u00F1as": "Valdepe\u00F1as",
            "priorat": "Priorat",
            "pened\u00E8s": "Pened\u00E8s",
        }
        for key, region in region_map.items():
            if key in family_lower:
                return region
        return None

    def _extract_region(self, name: str) -> Optional[str]:
        """Extract DO region from wine name"""
        regions = [
            "Rioja", "Ribera del Duero", "Rueda", "R\u00EDas Baixas",
            "Ribeiro", "Valdeorras", "Bierzo", "Priorat", "Pened\u00E8s",
            "Jumilla", "Toro", "Navarra", "La Mancha", "Valdepe\u00F1as",
            "Somontano", "Campo de Borja", "Yecla", "Cigales",
        ]
        name_lower = name.lower()
        for region in regions:
            if region.lower() in name_lower:
                return region
        return None

    def _extract_wine_type(self, name: str) -> Optional[str]:
        """Extract wine type from name"""
        name_lower = name.lower()
        if "tinto" in name_lower:
            return WineType.TINTO.value
        elif "blanco" in name_lower:
            return WineType.BLANCO.value
        elif "rosado" in name_lower:
            return WineType.ROSADO.value
        elif "cava" in name_lower:
            return WineType.CAVA.value
        elif "espumoso" in name_lower:
            return WineType.ESPUMOSO.value
        return None


def _run_parallel(fn, items: list, max_workers: int, timeout: float, label: str) -> list:
    """Run fn(*item) for every item in a thread pool; return the results that
    finished within `timeout` seconds.

    One store that hangs must not cost us the stores that answered. as_completed()
    raises TimeoutError from the iterator itself, and a `with` pool would then still
    wait for the hung threads on exit, so the pool is shut down without waiting and
    whatever finished in time is kept.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout

    results = []
    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures = {pool.submit(fn, *item): item for item in items}
        try:
            for future in as_completed(futures, timeout=timeout):
                try:
                    results.append(future.result())
                except Exception as e:
                    print(f"\u26A0\uFE0F {label} {_describe(futures[future])}: {e}")
        except FuturesTimeout:
            pending = [_describe(futures[f]) for f in futures if not f.done()]
            print(f"\u26A0\uFE0F {label}: {len(pending)} task(s) still running after {timeout}s, "
                  f"keeping {len(results)} finished: {pending}")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def _describe(item: tuple) -> str:
    return "/".join(x.__class__.__name__ if hasattr(x, "search_wines") else str(getattr(x, "value", x)) for x in item)


class WineAggregator:
    """
    Wine aggregator from all stores.
    Uses ThreadPoolExecutor for parallel fetching.
    """

    def __init__(self, postal_code: str = "46001"):
        self.postal_code = postal_code
        self.consum = ConsumParser(postal_code)
        self.mercadona = MercadonaParser()  # TODO: postal_code -> warehouse mapping
        self.masymas = MasymasParser(postal_code)
        self.condis = CondisParser(postal_code)
        self.froiz = FroizParser(postal_code)
        self.hiperber = HiperberParser(postal_code)
        # AlcampoParser is kept but not registered: Alcampo's search API sits behind AWS WAF,
        # which blocks clients that don't present themselves as a browser, and we don't
        # disguise the server (decided 2026-12-16). Re-add it here only with real access.
        self._parsers = [self.consum, self.mercadona, self.masymas, self.condis, self.froiz,
                         self.hiperber]
    
    def search_all(self, wine_type: WineType = WineType.TINTO, limit_per_store: int = 20) -> list[Wine]:
        """Search wines across all stores IN PARALLEL"""
        all_wines = []
        
        def fetch_store(parser):
            try:
                return parser.search_wines(wine_type, limit_per_store)
            except Exception as e:
                store_name = parser.__class__.__name__
                print(f"⚠️ {store_name} error: {e}")
                return []
        
        # Fetch all stores simultaneously
        for wines in _run_parallel(fetch_store, [(p,) for p in self._parsers], len(self._parsers), 20, "search_all"):
            all_wines.extend(wines)

        return all_wines
    
    def search_all_types(self, wine_types: list[WineType] = None, limit_per_store: int = 30) -> list[Wine]:
        """Search ALL wine types across all stores in parallel (one batch)"""
        if wine_types is None:
            wine_types = [WineType.TINTO, WineType.BLANCO, WineType.ROSADO, WineType.CAVA]
        
        all_wines = []
        
        # Create tasks: 4 stores × 4 types = 16 tasks, all in parallel
        def fetch_task(parser, wt):
            try:
                return parser.search_wines(wt, limit_per_store)
            except Exception as e:
                print(f"⚠️ {parser.__class__.__name__}/{wt.value} error: {e}")
                return []
        
        tasks = []
        for parser in self._parsers:
            for wt in wine_types:
                tasks.append((parser, wt))
        
        # Run all tasks in parallel (max 8 workers to not overwhelm)
        for wines in _run_parallel(fetch_task, tasks, 8, 30, "search_all_types"):
            all_wines.extend(wines)
        
        print(f"✅ Aggregator: {len(all_wines)} total wines from {len(tasks)} tasks")
        return all_wines
    
    def search_premium(self, limit_per_query: int = 20) -> list[Wine]:
        """Search for premium wines using targeted queries across all stores.
        Supermarket default search returns cheap wines first — these queries
        specifically target Reserva, Gran Reserva, premium regions, etc.
        """
        premium_queries = [
            "vino reserva",
            "vino gran reserva",
            "vino crianza rioja",
            "vino ribera del duero",
            "vino priorat",
            "albariño rias baixas",
            "cava reserva",
            "vino ecologico",
            "vino toro",
            "vino somontano",
        ]
        
        all_wines = []
        seen_ids = set()
        
        def fetch_premium(parser, q):
            try:
                return parser.search_wines(custom_query=q, limit=limit_per_query)
            except Exception as e:
                print(f"⚠️ Premium {parser.__class__.__name__}/{q}: {e}")
                return []
        
        tasks = []
        for parser in self._parsers:
            for q in premium_queries:
                tasks.append((parser, q))
        
        # Run all premium queries in parallel
        for wines in _run_parallel(fetch_premium, tasks, 8, 30, "search_premium"):
            for w in wines:
                if w.id not in seen_ids:
                    seen_ids.add(w.id)
                    all_wines.append(w)
        
        print(f"✅ Premium search: {len(all_wines)} unique wines from {len(tasks)} queries")
        return all_wines
    
    def get_recommendations(
        self, 
        wine_type: WineType,
        max_price: float = 15.0,
        prefer_discount: bool = True
    ) -> list[Wine]:
        """
        Get recommendations with filtering
        """
        wines = self.search_all(wine_type, limit_per_store=50)
        
        # Filter by price
        filtered = [w for w in wines if w.price <= max_price]
        
        # Sort
        if prefer_discount:
            # Discounts first, then by price
            filtered.sort(key=lambda w: (
                0 if w.discount_price else 1,
                w.price
            ))
        else:
            filtered.sort(key=lambda w: w.price)
        
        return filtered


def main():
    """Demo of parsers"""
    print("🍷 Wine Parser PoC\n")
    
    aggregator = WineAggregator(postal_code="46001")
    
    # Search red wines under 10€
    print("Searching for red wines under 10€...\n")
    wines = aggregator.get_recommendations(
        wine_type=WineType.TINTO,
        max_price=10.0,
        prefer_discount=True
    )
    
    print(f"\n📊 Found {len(wines)} wines:\n")
    
    for i, wine in enumerate(wines[:10], 1):
        discount_info = ""
        if wine.discount_price:
            discount_info = f" (🏷️ {wine.discount_price}€, -{wine.discount_percent}%)"
        
        region_info = f" [{wine.region}]" if wine.region else ""
        ean_info = f" EAN:{wine.ean}" if wine.ean else ""
        
        print(f"{i}. {wine.name}")
        print(f"   💰 {wine.price}€{discount_info} | {wine.price_per_liter}€/L")
        print(f"   🏪 {wine.store.upper()}{region_info}{ean_info}")
        print(f"   🔗 {wine.url}\n")


if __name__ == "__main__":
    main()
