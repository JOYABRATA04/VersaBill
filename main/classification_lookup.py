"""Read-only online classification references, never authoritative tax rates."""
import logging
import re
import unicodedata
import requests
from django.core.cache import cache

URL = 'https://raw.githubusercontent.com/mhdstk/gst-master-data/main/data/master_hsn_sac.json'
KEY = 'versabill:online-hsn:v1'
logger = logging.getLogger(__name__)


def words(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("é", "e")
    return {term for term in re.findall(r"[^\W_]+", text)
            if len(term) > 1 and term not in {"an", "the", "of", "for", "and", "with", "in", "on", "to", "or", "item", "product"}}


# Tariff headings are search hints only. A set, fabric or tailoring service
# cannot be classified as a finished skirt from the trade name alone.
def garment_references(terms):
    if not terms & {"lehenga", "lehengas", "lehnga", "lahenga", "lengha", "ghagra", "chaniya", "skirt", "skirts"}:
        return []
    if terms & {"fabric", "material", "unstitched", "stitching", "tailoring", "rental", "rent", "set", "choli", "dupatta"}:
        return []
    headings = []
    if not terms & {"knit", "knitted", "crocheted"} or terms & {"non", "not", "woven"}:
        headings.append(("6204", "Finished women’s or girls’ skirt, not knitted or crocheted"))
    if not terms & {"woven", "non", "not"}:
        headings.append(("6104", "Finished women’s or girls’ skirt, knitted or crocheted"))
    return [dict(code=code, description=description, type="goods") for code, description in headings]


def online_candidates(query, *, service_code=''):
    rows = cache.get(KEY)
    warning = ''
    if rows is None:
        if cache.get(KEY + ':failed'):
            rows = []
            warning = 'Online catalogue temporarily unavailable.'
        else:
            try:
                with requests.get(URL, timeout=(3, 8), stream=True) as response:
                    response.raise_for_status()
                    chunks = bytearray()
                    for chunk in response.iter_content(65536):
                        chunks.extend(chunk)
                        if len(chunks) > 15_000_000:
                            raise ValueError('Catalogue exceeds size limit')
                import json
                payload = json.loads(chunks)
                if not isinstance(payload, list):
                    raise ValueError('Invalid catalogue')
                rows = [dict(code=r['code'], description=r['desc'][:500], type=r['type'])
                        for r in payload if isinstance(r, dict) and isinstance(r.get('code'), str)
                        and re.fullmatch(r'\d{4}|\d{6}|\d{8}', r['code']) and isinstance(r.get('desc'), str)
                        and r.get('type') in ('goods', 'services')]
                if not rows:
                    raise ValueError('No usable reference rows')
                cache.set(KEY, rows, 86400)
            except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
                logger.warning('Online HSN catalogue unavailable: %s', type(exc).__name__)
                cache.set(KEY + ':failed', True, 60)
                rows = []
                warning = 'Online catalogue temporarily unavailable.'
    terms = words(query)
    hints = garment_references(terms)
    prefixes = tuple(row["code"] + "5" for row in hints)
    ranked = []
    seen = set()
    if service_code == '996331':
        ranked.append((100, {'code': '996331', 'description': 'Restaurant and café food service, including takeaway and food delivery; verify supply conditions.', 'type': 'services'}))
        seen.add(service_code)
    for row in rows:
        code = row['code']
        if code in seen:
            continue
        if prefixes and (code.startswith(prefixes) or code in ("6204", "6104")):
            if code.startswith(prefixes) and row["type"] == "goods":
                ranked.append((60, row))
                seen.add(code)
            continue
        text = row['description']
        overlap = terms & words(text)
        score = 80 if query.strip() == code else 50 if query.strip().isdigit() and code.startswith(query.strip()) else 0
        if terms and len(overlap) == len(terms):
            score += 30 + (10 if query.lower() in text.lower() else 0)
        if score:
            ranked.append((score, row))
            seen.add(code)
    ranked.sort(key=lambda entry: (-entry[0], -len(entry[1]['code']), entry[1]['code']))
    return [row for _, row in ranked[:5]], warning
