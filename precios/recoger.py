"""
Lo Apunto · robot de precios.

Lo ejecuta GitHub Actions cada mañana (ver .github/workflows/precios.yml).
Lee los precios que cada supermercado publica en su propia web y deja un
fichero JSON por supermercado en la carpeta de salida:

    <salida>/<super>.json  -> {"s": super, "at": fecha, "p": [[id, nombre, precio, precio_ref, unidad, dia], ...]}
    <salida>/estado.json   -> cuántos productos tiene cada uno y si ha fallado algo

`id` es también el trozo final del enlace al producto en la web del súper.
`precio_ref` es el precio por kg, litro o unidad (0 si no se sabe), y `dia`
es el día (días desde 1970) en que se vio ese precio por última vez.

Si un supermercado falla o devuelve muchos menos productos que la vez
anterior, se conservan sus datos anteriores: la app nunca se queda vacía.

Uso:  python recoger.py --salida datos --anterior datos_previos [--solo mercadona,lidl]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx

CP = os.environ.get('CODIGO_POSTAL', '28001').strip() or '28001'
ALDI_REGION = os.environ.get('ALDI_REGION', 'pen').strip() or 'pen'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
HOY = int(time.time() // 86400)
MAX_DIAS_VIEJO = 7   # un producto que no se ve en 7 días se quita
MIN_PROPORCION = 0.3  # menos del 30 % de la vez anterior = algo ha ido mal

def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- utilidades

def norm(s: str) -> str:
    s = unicodedata.normalize('NFD', str(s or '').lower())
    return ''.join(c for c in s if unicodedata.category(c) != 'Mn')


def num(v) -> float:
    if v is None or v == '':
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v)
    t = t.replace('.', '').replace(',', '.') if ('.' in t and ',' in t) else t.replace(',', '.')
    m = re.search(r'\d+(?:\.\d+)?', t)
    return float(m.group(0)) if m else 0.0


UNIDADES = {
    'kg': (1, 'kg'), 'kilo': (1, 'kg'), 'kilos': (1, 'kg'), 'g': (1000, 'kg'), 'gr': (1000, 'kg'), 'grs': (1000, 'kg'),
    'l': (1, 'L'), 'lt': (1, 'L'), 'litro': (1, 'L'), 'litros': (1, 'L'), 'ml': (1000, 'L'), 'cl': (100, 'L'),
}
_RE_MULTI = re.compile(r'(\d+)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(kg|kilos?|grs?|g|litros?|lt|l|ml|cl)\b')
_RE_TAM = re.compile(r'(\d+(?:[.,]\d+)?)\s*(kg|kilos?|grs?|g|litros?|lt|l|ml|cl)\b')
_RE_UDS = re.compile(r'(\d+)(?:[.,]0+)?\s*(?:unidades|unidad|uds?|u)\b')


def tamano(texto: str):
    """'Leche entera 6 x 1 l' -> (6.0, 'L'). Sin tamaño reconocible -> (0, '')."""
    t = norm(texto)
    m = _RE_MULTI.search(t)
    if m:
        div, u = UNIDADES[m.group(3)]
        return int(m.group(1)) * float(m.group(2).replace(',', '.')) / div, u
    m = _RE_TAM.search(t)
    if m:
        div, u = UNIDADES[m.group(2)]
        return float(m.group(1).replace(',', '.')) / div, u
    m = _RE_UDS.search(t)
    if m and int(m.group(1)) > 0:
        return float(m.group(1)), 'ud'
    return 0.0, ''


def unidad(u: str) -> str:
    return escala(u)[1]


def escala(u: str):
    """'kg' -> (1, 'kg'); '100 ml' -> (0.1, 'L'): cuánto de la unidad base mide la escala del precio de referencia."""
    m = re.match(r'^\s*(\d+(?:[.,]\d+)?)?\s*([a-z_]+)', norm(u))
    if not m:
        return 1.0, ''
    n = float(m.group(1).replace(',', '.')) if m.group(1) else 1.0
    t = m.group(2)
    if t in UNIDADES:
        div, base = UNIDADES[t]
        return n / div, base
    if t in ('per_kg',):
        return n, 'kg'
    if t in ('per_litre',):
        return n, 'L'
    if t in ('ud', 'u', 'unidad', 'unidades', 'each', 'unit', 'docena'):
        return n * (12 if t == 'docena' else 1), 'ud'
    return 1.0, ''


IMG: dict[str, str] = {}  # id -> foto del producto (se guarda aparte: solo la usa el buscador)


def producto(pid, nombre, precio, ref=0.0, uni='', texto_tamano='', img=None):
    """Fila compacta. Si la web no da el precio por kg/l, se calcula con el tamaño del nombre."""
    precio = round(num(precio), 2)
    nombre = re.sub(r'\s+', ' ', str(nombre or '')).strip()
    if not pid or not nombre or precio <= 0:
        return None
    k, uni = escala(uni)
    ref = num(ref) / k if k > 0 else 0.0
    if (not ref or not uni) and re.search(r'\(\s*(kg|kilo)\s*\)|\bgranel\b.*\bkg\b|\bel kilo\b', norm(nombre + ' ' + texto_tamano)):
        ref, uni = precio, 'kg'  # se vende a granel: el precio ya es por kilo
    if not ref or not uni:
        cant, u = tamano(texto_tamano or nombre)
        if cant > 0:
            ref, uni = precio / cant, u
        else:
            ref, uni = 0.0, ''
    if isinstance(img, list):
        img = img[0] if img else None
    if isinstance(img, dict):
        img = img.get('url') or img.get('src')
    if isinstance(img, str) and img.startswith(('http', '/')):
        IMG[str(pid)] = img[:300]
    return [str(pid), nombre[:120], precio, round(ref, 2), uni, HOY]


def cliente(**kw) -> httpx.Client:
    h = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*', 'Accept-Language': 'es-ES,es;q=0.9'}
    h.update(kw.pop('headers', {}))
    return httpx.Client(headers=h, timeout=30, follow_redirects=True, http2=False, **kw)


def pedir(c: httpx.Client, metodo: str, url: str, intentos=3, pausa=0.0, **kw) -> httpx.Response:
    ultimo = None
    for i in range(intentos):
        if pausa:
            time.sleep(pausa)
        try:
            r = c.request(metodo, url, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                ultimo = RuntimeError(f'HTTP {r.status_code}')
                time.sleep(3 * (i + 1))
                continue
            r.raise_for_status()
            return r
        except (httpx.TransportError,) as e:
            ultimo = e
            time.sleep(3 * (i + 1))
    raise ultimo or RuntimeError('sin respuesta')


# Palabras que se buscan en los súper que solo permiten buscar (no listar todo el catálogo).
BASE_BUSQUEDAS = (
    'leche, yogur, queso, queso rallado, mantequilla, nata, huevos, kéfir, natillas, flan, batido, bebida vegetal, '
    'pan, pan de molde, tostadas, biscotes, croissant, magdalenas, galletas, cereales, '
    'arroz, pasta, macarrones, espaguetis, fideos, lentejas, garbanzos, alubias, harina, azúcar, sal, '
    'aceite de oliva, aceite de girasol, vinagre, tomate frito, mayonesa, ketchup, mostaza, '
    'atún, sardinas, mejillones, aceitunas, caldo, sopa, café, té, infusión, cacao, chocolate, '
    'mermelada, miel, frutos secos, patatas fritas, '
    'pollo, pechuga de pollo, carne picada, ternera, cerdo, lomo, hamburguesa, salchichas, jamón serrano, '
    'jamón cocido, pavo, chorizo, salchichón, fuet, bacon, salmón, merluza, bacalao, gambas, langostinos, '
    'manzana, plátano, naranja, mandarina, limón, pera, uva, fresa, kiwi, melón, sandía, aguacate, piña, '
    'tomate, lechuga, cebolla, ajo, patata, zanahoria, pimiento, pepino, calabacín, berenjena, brócoli, '
    'espinacas, champiñón, ensalada, '
    'pizza, helado, croquetas, guisantes, verduras congeladas, '
    'agua, zumo, refresco, cola, cerveza, vino, tónica, '
    'detergente, suavizante, lejía, friegasuelos, lavavajillas, limpiador, estropajo, bayeta, '
    'papel higiénico, papel de cocina, servilletas, bolsas de basura, papel de aluminio, film transparente, '
    'champú, gel de ducha, jabón de manos, pasta de dientes, cepillo de dientes, desodorante, compresas, '
    'maquinilla, crema hidratante, toallitas, pañales, comida para gatos, comida para perros, arena para gatos'
)


def busquedas(extra: list[str] | None = None, maximo=450) -> list[str]:
    vistos, out = set(), []
    for t in [x.strip() for x in BASE_BUSQUEDAS.split(',')] + (extra or []):
        k = norm(t)
        if k and k not in vistos:
            vistos.add(k); out.append(t)
    return out[:maximo]


def terminos_desde(productos: list[list], n=300) -> list[str]:
    """Las primeras palabras más repetidas en los nombres de un catálogo completo (p. ej. «leche entera»)."""
    vacias = {'de', 'del', 'la', 'el', 'con', 'sin', 'y', 'en', 'para', 'al', 'a', 'pack', 'hacendado', 'deliplus', 'bosque', 'verde'}
    cnt = Counter()
    for p in productos:
        pal = [w for w in re.findall(r'[a-zñ]+', norm(p[1])) if len(w) > 2 and w not in vacias]
        if pal:
            cnt[pal[0]] += 1
            if len(pal) > 1:
                cnt[pal[0] + ' ' + pal[1]] += 1
    return [t for t, c in cnt.most_common(n) if c >= 3]


# ---------------------------------------------------------------- Mercadona (catálogo completo, API pública)

def mercadona(_ctx):
    base = 'https://tienda.mercadona.es/api'
    with cliente(headers={'Referer': 'https://tienda.mercadona.es/'}) as c:
        wh = 'mad1'
        try:
            r = c.put(base + '/postal-codes/actions/change-pc/', json={'new_postal_code': CP})
            wh = r.headers.get('x-customer-wh') or wh
        except Exception as e:  # noqa: BLE001
            log('  [mercadona] no se pudo leer el almacén del código postal:', e)
        log(f'  [mercadona] almacén {wh} (CP {CP})')
        arbol = pedir(c, 'GET', f'{base}/categories/', params={'lang': 'es', 'wh': wh}).json()
        hojas = [s['id'] for top in arbol.get('results', []) for s in top.get('categories', [])]
        out = {}
        for cid in hojas:
            try:
                d = pedir(c, 'GET', f'{base}/categories/{cid}/', params={'lang': 'es', 'wh': wh}, pausa=0.3).json()
            except Exception as e:  # noqa: BLE001
                log(f'  [mercadona] categoría {cid}: {e}'); continue
            for sec in d.get('categories', []):
                for p in sec.get('products', []):
                    pi = p.get('price_instructions') or {}
                    nombre = p.get('display_name', '')
                    fmt = ' '.join(str(x) for x in (p.get('packaging'), pi.get('unit_size'), pi.get('size_format')) if x)
                    fila = producto(p.get('id'), nombre + (f' ({fmt})' if fmt else ''),
                                    pi.get('unit_price'), pi.get('reference_price') or pi.get('bulk_price'),
                                    pi.get('reference_format') or '', fmt, img=p.get('thumbnail'))
                    if fila:
                        out[fila[0]] = fila
        return list(out.values())


# ---------------------------------------------------------------- Lidl (API de búsqueda de su web; publica poca alimentación)

def lidl(_ctx):
    out, leidos = {}, 0
    with cliente() as c:
        for _ in range(200):
            d = pedir(c, 'GET', 'https://www.lidl.es/q/api/search', params={
                'q': '*', 'offset': leidos, 'fetchsize': 100, 'locale': 'es_ES', 'assortment': 'ES', 'version': '2.1.0'},
                pausa=0.3).json()
            items = d.get('items') or []
            if not items:
                break
            leidos += len(items)
            for it in items:
                data = (it.get('gridbox') or {}).get('data') or {}
                if data.get('category') not in ('Food', 'F+V'):
                    continue
                precio = (data.get('price') or {}).get('price')
                pack = ((data.get('price') or {}).get('packaging') or {}).get('text') or ''
                if precio is None:
                    for o in data.get('lidlPlus') or []:
                        precio = (o.get('price') or {}).get('price')
                        pack = pack or ((o.get('price') or {}).get('packaging') or {}).get('text') or ''
                        if precio is not None:
                            break
                nombre = data.get('fullTitle') or data.get('title') or ''
                link = data.get('canonicalUrl') or ''
                fila = producto(link or data.get('productId'), nombre + (f' ({pack})' if pack and pack.lower() != 'a granel' else ''), precio, 0, '', pack, img=data.get('image'))
                if fila:
                    out[fila[0]] = fila
            if leidos >= (d.get('numFound') or 0):
                break
    return list(out.values())


# ---------------------------------------------------------------- Aldi (índice Algolia público de aldi.es)

def aldi(_ctx):
    url = f'https://L9KNU74IO7-dsn.algolia.net/1/indexes/an_prd_es_es_{ALDI_REGION}_products2/query'
    h = {'X-Algolia-Application-Id': 'L9KNU74IO7', 'X-Algolia-API-Key': '83df5acd172c42ab174afa4583232b5d',
         'Content-Type': 'application/json', 'Origin': 'https://www.aldi.es', 'Referer': 'https://www.aldi.es/'}
    out = {}
    with cliente(headers=h) as c:
        fac = pedir(c, 'POST', url, json={'query': '', 'hitsPerPage': 0, 'facets': ['hierarchicalCategories.lvl1'],
                                          'maxValuesPerFacet': 1000}).json()
        cats = list(((fac.get('facets') or {}).get('hierarchicalCategories.lvl1') or {}).keys())
        filtros = [[f'hierarchicalCategories.lvl1:{x}'] for x in cats] or [[]]
        for f in filtros:
            for page in range(20):
                d = pedir(c, 'POST', url, json={'query': '', 'hitsPerPage': 1000, 'page': page, 'facetFilters': f}, pausa=0.2).json()
                for p in d.get('hits') or []:
                    cp = p.get('currentPrice') or {}
                    precio = cp.get('priceValue')
                    promo = ' '.join(str(v) for v in (cp.get('priceTagLabels') or {}).values())
                    if re.search(r'2\s*ª|segunda|3x2|2x1', norm(promo)) and (cp.get('strikePrice') or {}).get('strikePriceValue'):
                        precio = cp['strikePrice']['strikePriceValue']  # la oferta es para la 2.ª unidad
                    bp = (cp.get('basePrice') or [{}])[0] if cp.get('basePrice') else {}
                    nombre = (p.get('name') or '') + (f" ({p['salesUnit']})" if p.get('salesUnit') else '')
                    marca = p.get('brandName') or ''
                    fila = producto(p.get('productSlug') or p.get('objectID'), (marca + ' ' if marca and norm(marca) not in norm(nombre) else '') + nombre,
                                    precio, bp.get('basePriceValue'), bp.get('basePriceScale') or '', p.get('salesUnit') or nombre,
                                    img=next((x.get('url') for x in p.get('assets') or [] if x.get('type') == 'primary'), None))
                    if fila:
                        out[fila[0]] = fila
                if page + 1 >= (d.get('nbPages') or 1):
                    break
    return list(out.values())


# ---------------------------------------------------------------- Dia (API de su app; si la bloquean, con navegador)

DIA_H = {'User-Agent': 'okhttp/4.12.0', 'Accept': 'application/json', 'Accept-Language': 'es-ES',
         'X-Id-Application-From': '8', 'X-Mob-Platform-From': 'OneApp-Android', 'order_source': 'app',
         'x-avoid-seo-redirections': 'true', 'X-Mob-Os-Version': '14', 'X-Mob-Application-Version': '6.18.1',
         'X-Mob-Manufacturer': 'Google', 'X-App-Supports-L1-As-L2': 'true'}


def _dia_filas(d, out):
    for it in d.get('search_items') or []:
        pr = it.get('prices') or {}
        fila = producto(it.get('url') or it.get('object_id'), it.get('display_name'), pr.get('price'),
                        pr.get('price_per_unit'), pr.get('measure_unit') or '',
                        img=('https://www.dia.es' + it['image']) if str(it.get('image') or '').startswith('/') else it.get('image'))
        if fila:
            out[fila[0]] = fila


def dia(ctx):
    out = {}
    terminos = ctx['terminos']
    try:
        with httpx.Client(headers=DIA_H, timeout=30) as c:
            fallos = 0
            for i, t in enumerate(terminos):
                for page in range(3):
                    r = c.get('https://www.dia.es/api/v1/search-back/search/reduced', params={'q': t, 'page': page})
                    if r.status_code in (401, 403):
                        raise PermissionError(f'HTTP {r.status_code}')
                    if r.status_code != 200:
                        fallos += 1; break
                    d = r.json(); _dia_filas(d, out)
                    tp = ((d.get('pagination') or {}).get('total_pages')) or 1
                    if page + 1 >= tp:
                        break
                    time.sleep(0.2)
                time.sleep(0.25)
                if i == 5 and not out:
                    raise PermissionError('sin resultados')
        return list(out.values())
    except PermissionError as e:
        log(f'  [dia] la API de la app no responde ({e}); se prueba con navegador')
    asyncio.run(_navegador('https://www.dia.es/', [
        (f'/api/v1/search-back/search?q={quote(t)}', lambda d: _dia_filas(d, out)) for t in terminos]))
    return list(out.values())


# ---------------------------------------------------------------- Carrefour (API de búsqueda de su web, con navegador)

def _carrefour_filas(d, out):
    for it in (d.get('content') or {}).get('docs') or []:
        precio = it.get('active_price') or it.get('app_price') or it.get('price')
        ppu = it.get('price_per_unit_text') or it.get('price_per_unit') or ''
        m = re.search(r'(\d+(?:[.,]\d+)?)\s*€?\s*/\s*([a-zA-Z]+)', str(ppu))
        ref, u = (num(m.group(1)), m.group(2)) if m else (0, '')
        nombre = it.get('display_name') or it.get('name')
        fila = producto(it.get('url') or it.get('product_id'), nombre, precio, ref, u or it.get('measure_unit') or '', img=it.get('image_path'))
        if fila:
            out[fila[0]] = fila


def carrefour(ctx):
    out = {}

    def url(q):
        return '/search-api/query/v1/search?' + urlencode({
            'internal': 'true', 'query': q, 'instance': 'x-carrefour', 'env': 'https://www.carrefour.es',
            'scope': 'mobile', 'lang': 'es', 'session': 'empathy', 'start': 0, 'rows': 48})
    asyncio.run(_navegador('https://www.carrefour.es/', [(url(t), lambda d: _carrefour_filas(d, out)) for t in ctx['terminos']]))
    return list(out.values())


# ---------------------------------------------------------------- Alcampo (API de su tienda online; con navegador si hay muro)

def _alcampo_filas(d, out):
    for g in d.get('productGroups') or []:
        for p in g.get('decoratedProducts') or []:
            up = p.get('unitPrice') or {}
            fila = producto(p.get('retailerProductId') or p.get('productId'), p.get('name'),
                            (p.get('price') or {}).get('amount'), (up.get('price') or {}).get('amount'), up.get('unitName') or '',
                            img=p.get('images'))
            if fila:
                out[fila[0]] = fila


def _alcampo_q(t):
    return '/api/webproductpagews/v6/product-pages/search?' + urlencode({
        'q': t, 'tag': 'web', 'includeAdditionalPageInfo': 'true', 'maxProductsToDecorate': 100, 'maxPageSize': 300})


def alcampo(ctx):
    out = {}
    base = 'https://www.compraonline.alcampo.es'
    try:
        with cliente(headers={'Accept': 'text/html,application/json'}) as c:
            r = c.get(base + '/')
            tok = re.search(r'"csrf":\{"token":"([^"]+)"', r.text)
            ver = re.search(r'"assetVersion":"([^"]+)"', r.text)
            if r.status_code != 200 or not tok:
                raise PermissionError(f'portada HTTP {r.status_code}')
            h = {'Accept': 'application/json', 'Client-Route-Id': 'SEARCH', 'Ecom-Request-Source': 'web', 'X-Csrf-Token': tok.group(1)}
            if ver:
                h['Ecom-Request-Source-Version'] = ver.group(1)
            for i, t in enumerate(ctx['terminos']):
                r = c.get(base + _alcampo_q(t), headers=h)
                if r.status_code in (202, 401, 403):
                    raise PermissionError(f'HTTP {r.status_code}')
                if r.status_code == 200:
                    _alcampo_filas(r.json(), out)
                time.sleep(0.4)
        return list(out.values())
    except PermissionError as e:
        log(f'  [alcampo] acceso directo bloqueado ({e}); se prueba con navegador')
    js_hdr = """(() => { const m = document.documentElement.innerHTML.match(/"csrf":\\{"token":"([^"]+)"/);
      const v = document.documentElement.innerHTML.match(/"assetVersion":"([^"]+)"/);
      return {'Accept':'application/json','Client-Route-Id':'SEARCH','Ecom-Request-Source':'web',
        'X-Csrf-Token': m ? m[1] : '', 'Ecom-Request-Source-Version': v ? v[1] : ''}; })()"""
    asyncio.run(_navegador(base + '/', [(_alcampo_q(t), lambda d: _alcampo_filas(d, out)) for t in ctx['terminos']], js_hdr))
    return list(out.values())


# ---------------------------------------------------------------- Ahorramas (fichas de producto con datos schema.org, vía su sitemap)

_LD = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S)


def _ld_producto(html, ruta):
    for bloque in _LD.findall(html):
        try:
            d = json.loads(bloque)
        except ValueError:
            continue
        for n in (d if isinstance(d, list) else d.get('@graph', [d]) if isinstance(d, dict) else []):
            if isinstance(n, dict) and 'Product' in str(n.get('@type')):
                of = n.get('offers') or {}
                of = of[0] if isinstance(of, list) and of else of
                return producto(ruta, n.get('name'), (of or {}).get('price'), img=n.get('image'))
    return None


def ahorramas(ctx):
    base = 'https://www.ahorramas.com'
    prev = {p[0]: p[5] for p in ctx['anterior']}
    ctx['parcial'] = True  # lo no visitado hoy se conserva de días anteriores
    out = {}
    with cliente(headers={'Accept': 'text/html,application/xhtml+xml,*/*'}) as c:
        r = c.get(base + '/sitemap_0-product.xml')
        urls = re.findall(r'<loc>\s*([^<\s]+)\s*</loc>', r.text)
        if urls:
            log(f'  [ahorramas] {len(urls)} fichas en el sitemap')
            urls.sort(key=lambda u: prev.get(u.replace(base, ''), 0))
            limite = time.monotonic() + 15 * 60

            def una(u):
                if time.monotonic() > limite:
                    return None
                try:
                    rr = c.get(u)
                    return _ld_producto(rr.text, u.replace(base, '')) if rr.status_code == 200 else None
                except Exception:  # noqa: BLE001
                    return None
            with ThreadPoolExecutor(6) as ex:
                for fila in ex.map(una, urls):
                    if fila:
                        out[fila[0]] = fila
            if len(out) > 50:
                return list(out.values())
        aviso = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', r.text))[:120]
        log(f'  [ahorramas] acceso directo sin datos (HTTP {r.status_code}: {aviso}); se prueba con navegador')
    asyncio.run(_ahorramas_navegador(base, prev, out))
    if not out:
        raise RuntimeError(f'la web no deja leer precios (HTTP {r.status_code}: {aviso})')
    return list(out.values())


async def _ahorramas_navegador(base, prev, out):
    """Con un Firefox real: lee el sitemap y las fichas desde la propia web (de 8 en 8)."""
    from camoufox.async_api import AsyncCamoufox
    js_lote = """async (urls) => Promise.all(urls.map(async u => { try { const r = await fetch(u, {credentials: 'include', signal: AbortSignal.timeout(20000)});
      return r.ok ? await r.text() : ''; } catch (e) { return ''; } }))"""
    async with AsyncCamoufox(headless=True, geoip=True, locale='es-ES') as browser:
        page = await browser.new_page()
        await page.goto(base + '/', wait_until='domcontentloaded', timeout=90_000)
        await asyncio.sleep(5)
        try:
            await page.click('#onetrust-accept-btn-handler', timeout=2_500)
        except Exception:  # noqa: BLE001
            pass
        xml = (await page.evaluate(js_lote, [base + '/sitemap_0-product.xml']))[0]
        urls = re.findall(r'<loc>\s*([^<\s]+)\s*</loc>', xml)
        log(f'  [ahorramas] navegador: {len(urls)} fichas en el sitemap')
        urls.sort(key=lambda u: prev.get(u.replace(base, ''), 0))
        limite = time.monotonic() + 30 * 60
        for i in range(0, len(urls), 8):
            if time.monotonic() > limite:
                break
            lote = urls[i:i + 8]
            for u, html in zip(lote, await page.evaluate(js_lote, lote)):
                fila = _ld_producto(html, u.replace(base, '')) if html else None
                if fila:
                    out[fila[0]] = fila
            await asyncio.sleep(0.3)
        if not urls:
            # Sin sitemap: se usa el buscador de la web con las búsquedas habituales.
            log('  [ahorramas] sin sitemap; se usa el buscador')
            js_busca = """() => [...document.querySelectorAll('[data-pid]')].map(t => {
              const a = t.querySelector('a[href*=".html"]'); const n = t.querySelector('.pdp-link a, .product-name, .link, h2, h3');
              const v = t.querySelector('.sales .value[content], .price .value[content], [itemprop=price][content]');
              return a && n && v ? [a.getAttribute('href'), n.textContent.trim(), v.getAttribute('content')] : null; }).filter(Boolean)"""
            for t in busquedas()[:150]:
                try:
                    await page.goto(base + '/buscador?q=' + quote(t), wait_until='domcontentloaded', timeout=45_000)
                    await asyncio.sleep(1.5)
                    for href, nombre, precio in await page.evaluate(js_busca):
                        fila = producto(href.replace(base, ''), nombre, precio)
                        if fila:
                            out[fila[0]] = fila
                except Exception as e:  # noqa: BLE001
                    log(f'    {t}: {e}')
    log(f'  [ahorramas] {len(out)} productos')


# ---------------------------------------------------------------- navegador (para webs con protección anti-robots)

async def _navegador(portada: str, peticiones, js_cabeceras: str | None = None):
    """Abre la web con un Firefox real (camoufox) y hace las llamadas a su API desde la propia página."""
    from camoufox.async_api import AsyncCamoufox  # solo se instala en GitHub Actions
    fetch_js = """async ([url, h]) => { const r = await fetch(url, {headers: h || {Accept: 'application/json'}, credentials: 'include'});
      return {status: r.status, body: await r.text()}; }"""
    ok = fallos = 0
    async with AsyncCamoufox(headless=True, geoip=True, locale='es-ES') as browser:
        page = await browser.new_page()
        await page.goto(portada, wait_until='domcontentloaded', timeout=90_000)
        await asyncio.sleep(5)
        for sel in ('#onetrust-accept-btn-handler', 'button:has-text("Aceptar")'):
            try:
                await page.click(sel, timeout=2_500); break
            except Exception:  # noqa: BLE001
                pass
        await page.mouse.move(400, 300)
        await asyncio.sleep(2)
        cab = await page.evaluate(js_cabeceras) if js_cabeceras else None
        for ruta, tratar in peticiones:
            try:
                r = await page.evaluate(fetch_js, [ruta, cab])
                if r['status'] == 200:
                    tratar(json.loads(r['body'])); ok += 1
                else:
                    fallos += 1
                    if fallos <= 3:
                        log(f'    HTTP {r["status"]} en {ruta[:80]}')
            except Exception as e:  # noqa: BLE001
                fallos += 1
                if fallos <= 3:
                    log(f'    error en {ruta[:80]}: {e}')
            if fallos > 25 and ok == 0:
                raise RuntimeError('la web bloquea las consultas')
            await asyncio.sleep(0.6)
    log(f'    {ok} consultas bien, {fallos} mal')
    return True


# ---------------------------------------------------------------- principal

# Minutos máximos por supermercado (en total menos de lo que GitHub deja al robot)
LIMITE = {'mercadona': 15, 'lidl': 10, 'aldi': 10, 'dia': 25, 'carrefour': 25, 'alcampo': 25, 'ahorramas': 40}

SUPERS = {
    'mercadona': mercadona, 'lidl': lidl, 'aldi': aldi, 'dia': dia,
    'carrefour': carrefour, 'alcampo': alcampo, 'ahorramas': ahorramas,
}


def leer(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--salida', default='datos')
    ap.add_argument('--anterior', default='')
    ap.add_argument('--solo', default='')
    a = ap.parse_args()
    os.makedirs(a.salida, exist_ok=True)
    solo = [s for s in a.solo.split(',') if s] or list(SUPERS)
    estado_prev = leer(os.path.join(a.anterior, 'estado.json')) or {} if a.anterior else {}
    estado = {'at': datetime.now(timezone.utc).isoformat(timespec='minutes'), 'cp': CP, 's': dict(estado_prev.get('s', {}))}
    terminos = busquedas()
    for nombre in SUPERS:
        prev = (leer(os.path.join(a.anterior, nombre + '.json')) if a.anterior else None) or {}
        anterior = prev.get('p') or []
        if nombre not in solo:
            if prev:
                json.dump(prev, open(os.path.join(a.salida, nombre + '.json'), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
                fotos = leer(os.path.join(a.anterior, nombre + '.img.json'))
                if fotos:
                    json.dump(fotos, open(os.path.join(a.salida, nombre + '.img.json'), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
            continue
        log(f'== {nombre}')
        ctx = {'terminos': terminos, 'anterior': anterior, 'parcial': False}
        IMG.clear()
        t0, error, nuevos = time.monotonic(), '', []
        ex = ThreadPoolExecutor(1)
        fut = ex.submit(SUPERS[nombre], ctx)
        try:
            nuevos = fut.result(timeout=LIMITE.get(nombre, 20) * 60) or []
        except FuturesTimeout:
            error = f'tardó más de {LIMITE.get(nombre, 20)} minutos y se dejó para mañana'
            log('  ERROR', error)
        except Exception as e:  # noqa: BLE001
            error = f'{type(e).__name__}: {e}'[:300]
            log('  ERROR', error)
        ex.shutdown(wait=False)
        seg = int(time.monotonic() - t0)
        if nombre == 'mercadona' and nuevos:
            terminos = busquedas(terminos_desde(nuevos))  # busca en los demás lo que de verdad se vende
            log(f'  {len(terminos)} búsquedas para los demás supermercados')
        n_prev = len([p for p in anterior if p[5] == max((q[5] for q in anterior), default=0)])
        malo = not nuevos or (n_prev and len(nuevos) < MIN_PROPORCION * n_prev and not ctx['parcial'])
        if malo:
            filas, ok = anterior, False
            if not error:
                error = f'solo {len(nuevos)} productos (antes {n_prev}): se conservan los anteriores'
        else:
            filas, ok = {p[0]: p for p in anterior if HOY - p[5] <= MAX_DIAS_VIEJO}, True
            filas.update({p[0]: p for p in nuevos})
            filas = list(filas.values())
        if filas:
            fotos = (leer(os.path.join(a.anterior, nombre + '.img.json')) if a.anterior else None) or {}
            fotos.update(IMG if ok else {})
            ids = {p[0] for p in filas}
            json.dump({k: v for k, v in fotos.items() if k in ids}, open(os.path.join(a.salida, nombre + '.img.json'), 'w', encoding='utf-8'),
                      ensure_ascii=False, separators=(',', ':'))
            json.dump({'s': nombre, 'at': estado['at'] if ok else prev.get('at'), 'p': filas},
                      open(os.path.join(a.salida, nombre + '.json'), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
        estado['s'][nombre] = {'ok': ok, 'n': len(filas), 'hoy': len(nuevos), 'seg': seg, 'error': error,
                               'at': estado['at'] if ok else (estado_prev.get('s', {}).get(nombre, {}).get('at') or '')}
        log(f'  {"OK" if ok else "FALLO"}: {len(nuevos)} hoy, {len(filas)} guardados, {seg} s {error}')
        # Se guarda el resumen después de cada súper: si el robot se corta, lo hecho no se pierde
        json.dump(estado, open(os.path.join(a.salida, 'estado.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    json.dump(estado, open(os.path.join(a.salida, 'estado.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    buenos = sum(1 for v in estado['s'].values() if v['ok'])
    log(f'Terminado: {buenos} de {len(SUPERS)} supermercados actualizados.')
    return 0 if buenos else 1


if __name__ == '__main__':
    codigo = main()
    sys.stdout.flush()
    os._exit(codigo)  # corta cualquier búsqueda que se quedara colgada
