"""Read-only online classification references, never authoritative tax rates."""
import logging
import re
import requests
from django.core.cache import cache

URL = 'https://raw.githubusercontent.com/mhdstk/gst-master-data/main/data/master_hsn_sac.json'
KEY = 'versabill:online-hsn:v1'
logger = logging.getLogger(__name__)


def words(text):
    return set(re.findall(r'[a-z0-9]+', text.lower())) - {'a', 'an', 'the', 'of', 'for', 'and', 'with', 'in'}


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
                cache.set(KEY, rows, 86400)
            except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
                logger.warning('Online HSN catalogue unavailable: %s', type(exc).__name__)
                cache.set(KEY + ':failed', True, 60)
                rows = []
                warning = 'Online catalogue temporarily unavailable.'
    terms = words(query)
    ranked = []
    seen = set()
    if service_code == '996331':
        ranked.append((100, {'code': '996331', 'description': 'Restaurant and café food service, including takeaway and food delivery; verify supply conditions.', 'type': 'services'}))
        seen.add(service_code)
    for row in rows:
        code = row['code']
        if code in seen:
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
