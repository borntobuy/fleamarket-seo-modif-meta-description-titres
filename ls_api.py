# -*- coding: utf-8 -*-
"""
Listing Studio - API complementaire (Blueprint Flask).

Routes :
  POST /ls/reserve          -> reserve N (sku + suffixe de titre jjmmaa+compteur)
  GET  /ls/registry_stats   -> etat du registre
  GET  /ls/ebay_profiles    -> profils d'expedition / paiement / retour eBay
  POST /ls/ebay_create      -> AddItem eBay (USD, site US, vend depuis la France)

Stockage durable : fichier JSON dans le depot GitHub, sur la branche `ls-data`
(branche separee pour ne PAS declencher de redeploiement Render a chaque ecriture).
Variables d'environnement Render requises :
  GITHUB_TOKEN     token GitHub (contents: read/write sur le depot)
  EBAY_USER_TOKEN  (optionnel) token eBay ; sinon repris de l'outil SEO via le navigateur
Optionnelles : GITHUB_REPO, LS_DATA_BRANCH, LS_DATA_PATH
"""
import base64
import json
import os
import random
import re
import sys
import threading
import time
import traceback
import xml.etree.ElementTree as ET
from datetime import datetime
from xml.sax.saxutils import escape as xml_escape

import requests
from flask import Blueprint, jsonify, request, has_request_context

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo('Europe/Paris')
except Exception:  # pragma: no cover
    _TZ = None

ls_bp = Blueprint('ls_api', __name__)


@ls_bp.after_app_request
def _shopify_more_scopes(resp):
    """Ajoute les droits « inventaire » Shopify (stock par variante) a la demande de connexion OAuth."""
    try:
        if request.path == '/shopify/auth_url' and resp.status_code == 200:
            body = resp.get_data(as_text=True)
            if 'write_inventory' not in body and 'write_content' in body:
                sep = '%2C' if '%2C' in body else ','
                resp.set_data(body.replace('write_content', 'write_content' + sep + 'read_inventory' + sep + 'write_inventory'
                                           + sep + 'read_locations', 1))
    except Exception:
        pass
    return resp


@ls_bp.after_app_request
def _etsy_more_scopes(resp):
    """Ajoute l'autorisation de lecture des commandes Etsy (transactions_r) a la connexion OAuth."""
    try:
        if request.path == '/etsy/auth_url' and resp.status_code == 200:
            body = resp.get_data(as_text=True)
            if 'transactions_r' not in body and 'listings_r%20listings_w' in body:
                resp.set_data(body.replace('listings_r%20listings_w', 'listings_r%20listings_w%20transactions_r'))
    except Exception:
        pass
    return resp

GH_REPO = os.environ.get('GITHUB_REPO', 'borntobuy/fleamarket-seo-modif-meta-description-titres')
GH_BRANCH = os.environ.get('LS_DATA_BRANCH', 'ls-data')
GH_PATH = os.environ.get('LS_DATA_PATH', 'ls_registry.json')
GH_API = 'https://api.github.com'

# Alphabet sans caracteres ambigus (pas de 0 O 1 I L)
SKU_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'
SKU_LEN = 8

_lock = threading.Lock()


# --------------------------------------------------------------------------
# Stockage GitHub
# --------------------------------------------------------------------------
class StoreError(Exception):
    pass


def _gh_headers():
    tok = os.environ.get('GITHUB_TOKEN', '').strip()
    if not tok:
        raise StoreError("GITHUB_TOKEN manquant sur Render (necessaire pour stocker SKU et compteur)")
    return {
        'Authorization': 'Bearer ' + tok,
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
    }


def _ensure_branch(h):
    r = requests.get('%s/repos/%s/git/ref/heads/%s' % (GH_API, GH_REPO, GH_BRANCH), headers=h, timeout=20)
    if r.status_code == 200:
        return
    base = requests.get('%s/repos/%s/git/ref/heads/main' % (GH_API, GH_REPO), headers=h, timeout=20)
    if base.status_code != 200:
        raise StoreError('Branche main introuvable (%s)' % base.status_code)
    sha = base.json()['object']['sha']
    c = requests.post('%s/repos/%s/git/refs' % (GH_API, GH_REPO), headers=h,
                      json={'ref': 'refs/heads/' + GH_BRANCH, 'sha': sha}, timeout=20)
    if c.status_code not in (200, 201, 422):
        raise StoreError('Creation branche %s impossible (%s)' % (GH_BRANCH, c.status_code))


def _load(path=None):
    """Retourne (data, sha). sha=None si le fichier n'existe pas encore."""
    h = _gh_headers()
    r = requests.get('%s/repos/%s/contents/%s' % (GH_API, GH_REPO, path or GH_PATH),
                     headers=h, params={'ref': GH_BRANCH}, timeout=20)
    if r.status_code == 404:
        _ensure_branch(h)
        return ({'skus': {}, 'counters': {}} if not path else {}), None
    if r.status_code != 200:
        raise StoreError('Lecture registre impossible (%s)' % r.status_code)
    j = r.json()
    raw = base64.b64decode(j['content']).decode('utf-8')
    data = json.loads(raw) if raw.strip() else {}
    if not path:
        data.setdefault('skus', {})
        data.setdefault('counters', {})
    return data, j['sha']


def _save(data, sha, message, path=None):
    h = _gh_headers()
    body = {
        'message': message,
        'content': base64.b64encode(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).decode('ascii'),
        'branch': GH_BRANCH,
    }
    if sha:
        body['sha'] = sha
    r = requests.put('%s/repos/%s/contents/%s' % (GH_API, GH_REPO, path or GH_PATH), headers=h, json=body, timeout=40)
    if r.status_code in (200, 201):
        return True
    if r.status_code in (409, 422):
        return False  # conflit de version -> l'appelant relit et recommence
    raise StoreError('Ecriture registre impossible (%s)' % r.status_code)


def _today_key():
    now = datetime.now(_TZ) if _TZ else datetime.utcnow()
    return now.strftime('%d%m%y'), now.isoformat(timespec='seconds')


def _new_sku(existing):
    for _ in range(200):
        sku = 'FMF-' + ''.join(random.SystemRandom().choice(SKU_ALPHABET) for _ in range(SKU_LEN))
        if sku not in existing:
            return sku
    raise StoreError('Impossible de generer un SKU unique')


@ls_bp.route('/ls/reserve', methods=['POST'])
def ls_reserve():
    """Reserve N SKU + N suffixes de titre (jjmmaa + numero du jour)."""
    count = max(1, min(int((request.json or {}).get('count', 1)), 50))
    try:
        with _lock:
            for _attempt in range(6):
                data, sha = _load()
                day, iso = _today_key()
                n = int(data['counters'].get(day, 0))
                out = []
                for _ in range(count):
                    n += 1
                    sku = _new_sku(data['skus'])
                    suffix = '%s%d' % (day, n)
                    data['skus'][sku] = {'at': iso, 'suffix': suffix}
                    out.append({'sku': sku, 'suffix': suffix, 'n': n})
                data['counters'][day] = n
                if _save(data, sha, 'ls: reserve %d (%s)' % (count, day)):
                    return jsonify({'items': out})
            return jsonify({'error': 'Conflit de version du registre, reessayer'}), 409
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'registre: %s' % e}), 500


@ls_bp.route('/ls/registry_stats')
def ls_registry_stats():
    try:
        data, _ = _load()
        day, _iso = _today_key()
        return jsonify({'total_skus': len(data['skus']), 'today': day,
                        'today_count': data['counters'].get(day, 0)})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500


# --------------------------------------------------------------------------
# eBay
# --------------------------------------------------------------------------
EBAY_URL = 'https://api.ebay.com/ws/api.dll'
EBAY_NS = '{urn:ebay:apis:eBLBaseComponents}'


def _creds():
    h = request.headers if has_request_context() else {}  # synchro en tache de fond : pas de requete -> variables d'environnement
    return {
        'token': (h.get('X-LS-EBAY-TOKEN') or os.environ.get('EBAY_USER_TOKEN', '')).strip(),
        'app': (h.get('X-LS-EBAY-APP') or os.environ.get('EBAY_APP_ID', '')).strip(),
        'cert': (h.get('X-LS-EBAY-CERT') or os.environ.get('EBAY_CERT_ID', '')).strip(),
    }


def _ebay_call(call_name, inner_xml):
    c = _creds()
    if not c['token']:
        raise StoreError("Token eBay manquant : clique sur le bouton Réglages en haut de la page et saisis-le une seule fois.")
    xml = ('<?xml version="1.0" encoding="utf-8"?>'
           '<%sRequest xmlns="urn:ebay:apis:eBLBaseComponents">'
           '<RequesterCredentials><eBayAuthToken>%s</eBayAuthToken></RequesterCredentials>'
           '%s</%sRequest>') % (call_name, c['token'], inner_xml, call_name)
    headers = {
        'X-EBAY-API-SITEID': '0',
        'X-EBAY-API-COMPATIBILITY-LEVEL': '1193',
        'X-EBAY-API-CALL-NAME': call_name,
        'Content-Type': 'text/xml',
    }
    if c['app']:
        headers['X-EBAY-API-APP-NAME'] = c['app']
        headers['X-EBAY-API-DEV-NAME'] = ''
    if c['cert']:
        headers['X-EBAY-API-CERT-NAME'] = c['cert']
    resp = None
    attempts = 3 if call_name.startswith('Get') else 1  # lectures seulement : on peut reessayer sans risque
    for n in range(attempts):
        try:
            resp = requests.post(EBAY_URL, headers=headers, data=xml.encode('utf-8'), timeout=75)
            break
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
            if n == attempts - 1:
                raise
            time.sleep(2)
    body = (resp.text or '').strip()
    if not body.startswith('<'):
        raise StoreError('eBay %s : réponse vide ou illisible (HTTP %s) %s' % (call_name, resp.status_code, body[:120]))
    return ET.fromstring(resp.content)


# ---- API REST eBay (Taxonomy) : categories et caracteristiques --------------
_oauth_cache = {}


def _app_token():
    c = _creds()
    if not (c['app'] and c['cert']):
        raise StoreError("Identifiants eBay manquants : clique sur le bouton Réglages en haut de la page, saisis App ID, Cert ID et token eBay une seule fois, puis Enregistrer.")
    cached = _oauth_cache.get(c['app'])
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    basic = base64.b64encode(('%s:%s' % (c['app'], c['cert'])).encode()).decode()
    r = requests.post('https://api.ebay.com/identity/v1/oauth2/token',
                      headers={'Content-Type': 'application/x-www-form-urlencoded', 'Authorization': 'Basic ' + basic},
                      data={'grant_type': 'client_credentials', 'scope': 'https://api.ebay.com/oauth/api_scope'},
                      timeout=20)
    if r.status_code != 200:
        raise StoreError('OAuth eBay refusé (%s) : %s' % (r.status_code, r.text[:150]))
    j = r.json()
    _oauth_cache[c['app']] = (j['access_token'], time.time() + int(j.get('expires_in', 7200)))
    return j['access_token']


def _rest_get(url, params=None):
    r = requests.get(url, headers={'Authorization': 'Bearer ' + _app_token(), 'Accept': 'application/json',
                                   'Accept-Language': 'en-US', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'},
                     params=params, timeout=25)
    if r.status_code != 200:
        raise StoreError('eBay REST %s : %s' % (r.status_code, r.text[:200]))
    return r.json()


TAXO = 'https://api.ebay.com/commerce/taxonomy/v1/category_tree/0/'


def _taxo_suggest(q):
    j = _rest_get(TAXO + 'get_category_suggestions', {'q': q})
    out = []
    for cs in j.get('categorySuggestions', []):
        cat = cs.get('category') or {}
        anc = sorted(cs.get('categoryTreeNodeAncestors') or [], key=lambda a: a.get('categoryTreeNodeLevel', 0))
        names = [a.get('categoryName', '') for a in anc] + [cat.get('categoryName', '')]
        if cat.get('categoryId'):
            out.append({'id': str(cat['categoryId']), 'name': cat.get('categoryName', ''),
                        'path': ' > '.join(n for n in names if n), 'percent': ''})
    return out


def _t(node, path):
    el = node.find(path)
    return el.text if el is not None and el.text else ''


def _errors(root):
    errs = []
    for e in root.findall('.//%sErrors' % EBAY_NS):
        sev = _t(e, EBAY_NS + 'SeverityCode')
        msg = _t(e, EBAY_NS + 'LongMessage') or _t(e, EBAY_NS + 'ShortMessage')
        errs.append((sev, msg))
    return errs


@ls_bp.route('/ls/ebay_profiles')
def ls_ebay_profiles():
    try:
        root = _ebay_call('GetUserPreferences',
                          '<ShowSellerProfilePreferences>true</ShowSellerProfilePreferences>')
        out = {'shipping': [], 'payment': [], 'return': []}
        for p in root.iter(EBAY_NS + 'SupportedSellerProfile'):
            ptype = _t(p, EBAY_NS + 'ProfileType').upper()
            item = {
                'id': _t(p, EBAY_NS + 'ProfileID'),
                'name': _t(p, EBAY_NS + 'ProfileName'),
                'summary': _t(p, EBAY_NS + 'ShortSummary'),
            }
            if ptype == 'SHIPPING':
                out['shipping'].append(item)
            elif ptype == 'PAYMENT':
                out['payment'].append(item)
            elif 'RETURN' in ptype:
                out['return'].append(item)
        if not any(out.values()):
            errs = _errors(root)
            if errs:
                return jsonify({'error': errs[0][1]}), 502
        return jsonify(out)
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@ls_bp.route('/ls/ebay_categories')
def ls_ebay_categories():
    """Categories feuilles suggerees par eBay (Taxonomy API, site US) pour un titre."""
    q = (request.args.get('q') or '').strip()[:350]
    if not q:
        return jsonify({'categories': []})
    try:
        return jsonify({'categories': _taxo_suggest(q)[:8]})
    except StoreError as e:
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500


_aspect_cache = {}


@ls_bp.route('/ls/ebay_aspects')
def ls_ebay_aspects():
    """Caracteristiques (requises/recommandees, valeurs autorisees) + etats valides d'une categorie."""
    cid = (request.args.get('category_id') or '').strip()
    if not cid.isdigit():
        return jsonify({'error': 'category_id invalide'}), 400
    if cid in _aspect_cache:
        return jsonify(_aspect_cache[cid])
    try:
        j = _rest_get(TAXO + 'get_item_aspects_for_category', {'category_id': cid})
        aspects = []
        for a in j.get('aspects', []):
            con = a.get('aspectConstraint') or {}
            usage = 'Required' if con.get('aspectRequired') else ('Recommended' if con.get('aspectUsage') == 'RECOMMENDED' else 'Optional')
            multi = con.get('itemToAspectCardinality') == 'MULTI'
            aspects.append({
                'name': a.get('localizedAspectName', ''),
                'usage': usage,
                'mode': 'SelectionOnly' if con.get('aspectMode') == 'SELECTION_ONLY' else 'FreeText',
                'max': 30 if multi else 1,
                'values': [v.get('localizedValue') for v in (a.get('aspectValues') or []) if v.get('localizedValue')][:40],
            })
        order = {'Required': 0, 'Recommended': 1, 'Optional': 2}
        aspects = [a for a in aspects if a['name']]
        aspects.sort(key=lambda a: order.get(a['usage'], 2))

        conditions = []
        try:
            m = _rest_get('https://api.ebay.com/sell/metadata/v1/marketplace/EBAY_US/get_item_condition_policies',
                          {'filter': 'categoryIds:{%s}' % cid})
            for pol in m.get('itemConditionPolicies', []):
                for c in pol.get('itemConditions', []):
                    conditions.append({'id': str(c.get('conditionId')), 'name': c.get('conditionDescription', '')})
        except Exception as e:
            print('[ls/ebay_aspects] conditions indisponibles:', e, file=sys.stderr)

        res = {'category_id': cid, 'aspects': aspects, 'conditions': conditions}
        if aspects:
            _aspect_cache[cid] = res
        return jsonify(res)
    except StoreError as e:
        return jsonify({'error': str(e)}), 502
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _suggest_category(title):
    sug = _taxo_suggest(title[:350])
    return sug[0]['id'] if sug else None


def _cdata(s):
    return '<![CDATA[' + (s or '').replace(']]>', ']]]]><![CDATA[>') + ']]>'


@ls_bp.route('/ls/ebay_create', methods=['POST'])
def ls_ebay_create():
    d = request.json or {}
    title = str(d.get('title', ''))[:80]
    description = str(d.get('description', ''))
    try:
        price = float(d.get('price') or 0)
    except Exception:
        price = 0
    if not title or price <= 0:
        return jsonify({'error': 'titre ou prix manquant'}), 400

    ship_id = str(d.get('shipping_profile_id') or '')
    pay_id = str(d.get('payment_profile_id') or '')
    ret_id = str(d.get('return_profile_id') or '')
    if not (ship_id and pay_id and ret_id):
        return jsonify({'error': "Choisis un profil d'expedition eBay (les profils paiement/retour sont pris automatiquement)"}), 400

    try:
        category_id = str(d.get('category_id') or '') or _suggest_category(title)
        if not category_id:
            return jsonify({'error': 'Categorie eBay introuvable pour ce titre'}), 502

        if os.environ.get('EBAY_CREATE_ENGINE', 'inventory').strip().lower() != 'trading':
            try:
                return jsonify(_ebay_create_inventory(d, title, description, price, ship_id, pay_id, ret_id, category_id))
            except _InvFail as e:
                print('[ls/ebay_create] API Inventory KO, repli Trading : %s' % e, file=sys.stderr)

        specifics = ''
        for k, v in (d.get('item_specifics') or {}).items():
            vals = [x for x in (v if isinstance(v, list) else [v]) if str(x or '').strip()]
            if k and vals:
                specifics += '<NameValueList><Name>%s</Name>%s</NameValueList>' % (
                    xml_escape(str(k)[:65]),
                    ''.join('<Value>%s</Value>' % xml_escape(str(x).strip()[:65]) for x in vals[:30]))
        specifics_xml = '<ItemSpecifics>%s</ItemSpecifics>' % specifics if specifics else ''

        pics = ''.join('<PictureURL>%s</PictureURL>' % xml_escape(u) for u in (d.get('image_urls') or [])[:24])
        pics_xml = '<PictureDetails>%s</PictureDetails>' % pics if pics else ''
        sku = str(d.get('sku') or '')
        sku_xml = '<SKU>%s</SKU>' % xml_escape(sku) if sku else ''

        item = (
            '<Item>'
            '<Title>%s</Title>'
            '<Description>%s</Description>'
            '<PrimaryCategory><CategoryID>%s</CategoryID></PrimaryCategory>'
            '<StartPrice currencyID="USD">%.2f</StartPrice>'
            '%s'
            '<Country>FR</Country><Currency>USD</Currency><Location>France</Location>'
            '<ListingDuration>GTC</ListingDuration><ListingType>FixedPriceItem</ListingType>'
            '<Quantity>1</Quantity>'
            '%s%s%s'
            '<SellerProfiles>'
            '<SellerShippingProfile><ShippingProfileID>%s</ShippingProfileID></SellerShippingProfile>'
            '<SellerPaymentProfile><PaymentProfileID>%s</PaymentProfileID></SellerPaymentProfile>'
            '<SellerReturnProfile><ReturnProfileID>%s</ReturnProfileID></SellerReturnProfile>'
            '</SellerProfiles>'
            '</Item>'
        ) % (xml_escape(title), _cdata(description), xml_escape(category_id), price,
             ('<ConditionID>%s</ConditionID>' % xml_escape(str(d['condition_id']))) if d.get('condition_id') else '',
             sku_xml, specifics_xml, pics_xml,
             xml_escape(ship_id), xml_escape(pay_id), xml_escape(ret_id))

        root = _ebay_call('AddFixedPriceItem', item)
        ack = _t(root, EBAY_NS + 'Ack')
        item_id = _t(root, EBAY_NS + 'ItemID')
        errs = _errors(root)
        print('[ls/ebay_create] ack=%s item=%s errs=%s' % (ack, item_id, errs[:3]), file=sys.stderr)
        if ack in ('Success', 'Warning') and item_id:
            res = {'success': True, 'item_id': item_id, 'ack': ack, 'category_id': category_id}
            warns = [m for s, m in errs if s == 'Warning']
            if warns:
                res['warnings'] = warns[:3]
            return jsonify(res)
        hard = [m for s, m in errs if s == 'Error'] or [m for s, m in errs]
        return jsonify({'error': hard[0] if hard else 'Erreur eBay', 'all': hard[:5]}), 502
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# --------------------------------------------------------------------------
# Connexions Etsy / Shopify qui survivent aux redemarrages de Render :
# le navigateur garde les jetons et les redonne au serveur.
# --------------------------------------------------------------------------
def _app_mod():
    m = sys.modules.get('app') or sys.modules.get('__main__')
    if not m or not hasattr(m, 'etsy_token_store') or not hasattr(m, '_save_token'):
        raise StoreError('module principal introuvable')
    return m


@ls_bp.route('/ls/restore', methods=['POST'])
def ls_restore():
    d = request.json or {}
    out = {}
    try:
        m = _app_mod()
        e = d.get('etsy')
        if e and e.get('access_token') and e.get('api_key'):
            cur = m.etsy_token_store.get('current')
            if d.get('force') or not cur or float(e.get('expires_at', 0)) > float(cur.get('expires_at', 0)):
                m.etsy_token_store['current'] = e
                m._save_token('etsy', e)
                out['etsy'] = 'restored'
            else:
                out['etsy'] = 'kept'
        sh = d.get('shopify')
        if sh and isinstance(sh, str) and not m.shopify_token_store.get('current'):
            m.shopify_token_store['current'] = sh
            m._save_token('shopify', sh)
            out['shopify'] = 'restored'
        return jsonify(out)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# --------------------------------------------------------------------------
# Connexions via variables d'environnement Render (plus aucune reconnexion) :
#   SHOPIFY_ACCESS_TOKEN                       -> Shopify
#   ETSY_API_KEY, ETSY_SHARED_SECRET, ETSY_REFRESH_TOKEN -> Etsy
#   EBAY_APP_ID, EBAY_CERT_ID, EBAY_USER_TOKEN -> eBay (deja gere par _creds)
# --------------------------------------------------------------------------
_env_lock = threading.Lock()
_env_state = {'etsy_try': 0.0}


def _env_bootstrap():
    try:
        m = _app_mod()
    except Exception:
        return
    sh = os.environ.get('SHOPIFY_ACCESS_TOKEN', '').strip()
    if sh and m.shopify_token_store.get('current') != sh:
        m.shopify_token_store['current'] = sh
    key = os.environ.get('ETSY_API_KEY', '').strip()
    rt = os.environ.get('ETSY_REFRESH_TOKEN', '').strip()
    if not (key and rt):
        return
    cur = m.etsy_token_store.get('current')
    if cur and cur.get('api_key') == key and float(cur.get('expires_at', 0)) > time.time() + 120:
        return
    if time.time() - _env_state['etsy_try'] < 30:
        return
    with _env_lock:
        _env_state['etsy_try'] = time.time()
        secret = os.environ.get('ETSY_SHARED_SECRET', '').strip()
        # reprend le dernier refresh_token renouvele s'il existe (meme cle)
        use_rt = rt
        if cur and cur.get('api_key') == key and cur.get('refresh_token'):
            use_rt = cur['refresh_token']
        for cand in ([use_rt, rt] if use_rt != rt else [rt]):
            try:
                r = requests.post('https://api.etsy.com/v3/public/oauth/token',
                                  data={'grant_type': 'refresh_token', 'client_id': key, 'refresh_token': cand},
                                  headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=15)
                j = r.json()
            except Exception:
                continue
            if 'access_token' in j:
                data = {'access_token': j['access_token'],
                        'refresh_token': j.get('refresh_token', cand),
                        'expires_at': time.time() + int(j.get('expires_in', 3600)) - 60,
                        'api_key': key, 'secret': secret}
                m.etsy_token_store['current'] = data
                try:
                    m._save_token('etsy', data)
                except Exception:
                    pass
                return


@ls_bp.before_app_request
def _ls_env_before():
    _env_bootstrap()


@ls_bp.after_app_request
def _ls_callback_inject(resp):
    """Les fenetres OAuth perdent souvent window.opener (politique COOP de Shopify/Etsy).
    La page de retour est sur notre domaine : elle ecrit donc elle-meme les jetons dans le
    localStorage du navigateur, et la page Listing Studio les voit via l'evenement 'storage'."""
    try:
        if request.path not in ('/shopify/callback', '/etsy/callback') or resp.status_code != 200:
            return resp
        if 'html' not in (resp.mimetype or ''):
            return resp
        m = _app_mod()
        if request.path == '/shopify/callback':
            tok = m.shopify_token_store.get('current')
            if not tok:
                return resp
            js = "localStorage.setItem('ls_token_shopify'," + json.dumps(tok) + ");"
        else:
            cur = m.etsy_token_store.get('current')
            if not cur:
                return resp
            js = "localStorage.setItem('ls_tokens_etsy'," + json.dumps(json.dumps(cur)) + ");"
        js = js.replace('</', '<\\/')
        body = resp.get_data(as_text=True)
        resp.set_data(body + '<script>try{' + js + '}catch(e){}</script>')
    except Exception:
        pass
    return resp


@ls_bp.route('/ls/env_status', methods=['GET'])
def ls_env_status():
    _env_bootstrap()
    e = os.environ.get
    return jsonify({
        'ebay': bool(e('EBAY_APP_ID') and e('EBAY_CERT_ID') and e('EBAY_USER_TOKEN')),
        'etsy': bool(e('ETSY_API_KEY') and e('ETSY_SHARED_SECRET') and e('ETSY_REFRESH_TOKEN')),
        'shopify': bool(e('SHOPIFY_ACCESS_TOKEN')),
        'github': bool(e('GITHUB_TOKEN')),
    })


@ls_bp.route('/ls/etsy_refresh', methods=['POST'])
def ls_etsy_refresh():
    d = request.json or {}
    if not d.get('api_key') or not d.get('refresh_token'):
        return jsonify({'error': 'api_key ou refresh_token manquant'}), 400
    try:
        r = requests.post('https://api.etsy.com/v3/public/oauth/token',
                          data={'grant_type': 'refresh_token', 'client_id': d['api_key'],
                                'refresh_token': d['refresh_token']},
                          headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=15)
        j = r.json()
        if 'access_token' not in j:
            return jsonify({'error': 'Refresh Etsy refusé : %s' % str(j)[:150]}), 400
        return jsonify({'access_token': j['access_token'],
                        'refresh_token': j.get('refresh_token', d['refresh_token']),
                        'expires_at': time.time() + int(j.get('expires_in', 3600)) - 60,
                        'api_key': d['api_key'], 'secret': d.get('secret', '')})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# --------------------------------------------------------------------------
# STOCK : liste unifiee + synchronisation des ventes (controle toutes les heures)
#   GET  /ls/stock_sync?dry=1   -> vue en direct (n'ecrit rien, n'agit pas)
#   GET|POST /ls/stock_sync     -> synchronisation reelle (cron GitHub Actions)
#   GET  /ls/stock              -> derniere liste enregistree + dernier controle
# Regle : un article actif qui disparait d'une plateforme (vendu / termine) est
# desactive sur les autres. Premier passage = simple etat des lieux, sans action.
# --------------------------------------------------------------------------
PLATS = ('ebay', 'etsy', 'shopify')
STOCK_PATH = os.environ.get('LS_STOCK_PATH', 'ls_stock.json')
MAX_AUTO = 40            # au-dela, on n'agit pas (protection contre une panne d'API)


def _shopify_states(ids):
    """id produit -> {'sold_out': bool} pour les produits Shopify publies ; absent = brouillon/archive/supprime."""
    out = {}
    try:
        shop, h = _shopify_ctx()
        ids = [str(i) for i in ids if i]
        for i in range(0, len(ids), 100):
            r = requests.get('https://%s/admin/api/2024-01/products.json' % shop, headers=h,
                             params={'ids': ','.join(ids[i:i + 100]), 'limit': 250, 'fields': 'id,status,published_at,variants'}, timeout=40)
            if r.status_code != 200:
                continue
            for p in r.json().get('products', []):
                vs = p.get('variants') or []
                buyable = any((v.get('inventory_management') or '') == '' or v.get('inventory_policy') == 'continue'
                              or int(v.get('inventory_quantity') or 0) > 0 for v in vs) if vs else True
                if p.get('status') == 'active' and p.get('published_at') and not buyable:
                    out[str(p['id'])] = {'sold_out': True}
    except Exception:
        pass
    return out
_sync_lock = threading.Lock()


def _norm_title(t):
    t = re.sub(r'\s+', ' ', str(t or '').lower()).strip()
    t = re.sub(r'\s*\b\d{6,8}$', '', t)  # retire la reference jjmmaa+n
    return t[:40]


def _ebay_page(page):
    """Une page d'annonces eBay actives et achetables -> (items, nb_pages)."""
    out = []
    root = _ebay_call('GetMyeBaySelling',
                      '<ActiveList><Include>true</Include><Pagination><EntriesPerPage>100</EntriesPerPage>'
                      '<PageNumber>%d</PageNumber></Pagination></ActiveList>' % page)
    errs = [e for e in _errors(root) if e[0] == 'Error']
    if errs:
        raise StoreError('eBay : ' + errs[0][1][:150])
    for it in root.findall('.//%sActiveList/%sItemArray/%sItem' % (EBAY_NS, EBAY_NS, EBAY_NS)):
        qa = _t(it, EBAY_NS + 'QuantityAvailable')
        if qa == '':
            q, s = _t(it, EBAY_NS + 'Quantity'), _t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold')
            qa = str(max(int(q or 1) - int(s or 0), 0)) if q else ''
        qty = int(qa) if qa != '' else None
        if qty is not None and qty <= 0:
            continue  # plus achetable
        out.append({
            'id': _t(it, EBAY_NS + 'ItemID'),
            'title': _t(it, EBAY_NS + 'Title'),
            'sku': _t(it, EBAY_NS + 'SKU').strip(),
            'price': _t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'CurrentPrice'),
            'url': _t(it, EBAY_NS + 'ListingDetails/' + EBAY_NS + 'ViewItemURL'),
            'img': _t(it, EBAY_NS + 'PictureDetails/' + EBAY_NS + 'GalleryURL'),
            'qty': qty,
        })
    total = int(_t(root, './/%sActiveList/%sPaginationResult/%sTotalNumberOfPages' % (EBAY_NS, EBAY_NS, EBAY_NS)) or 1)
    return out, total


def _ebay_active():
    out, page = [], 1
    while True:
        items, total = _ebay_page(page)
        out += items
        if page >= total or page >= 30:
            break
        page += 1
    return out


def _etsy_ctx():
    m = _app_mod()
    _env_bootstrap()
    cur = m.etsy_token_store.get('current')
    if not cur:
        raise StoreError('Etsy non connecte')
    if float(cur.get('expires_at', 0)) < time.time() + 60 and cur.get('refresh_token'):
        r = requests.post('https://api.etsy.com/v3/public/oauth/token',
                          data={'grant_type': 'refresh_token', 'client_id': cur['api_key'],
                                'refresh_token': cur['refresh_token']},
                          headers={'Content-Type': 'application/x-www-form-urlencoded'}, timeout=15)
        j = r.json()
        if 'access_token' not in j:
            raise StoreError('Etsy : jeton expire, reconnecte Etsy (%s)' % str(j)[:100])
        cur = dict(cur, access_token=j['access_token'], refresh_token=j.get('refresh_token', cur['refresh_token']),
                   expires_at=time.time() + int(j.get('expires_in', 3600)) - 60)
        m.etsy_token_store['current'] = cur
        try:
            m._save_token('etsy', cur)
        except Exception:
            pass
    key = cur['api_key'] + (':' + cur['secret'] if cur.get('secret') else '')
    return {'Authorization': 'Bearer ' + cur['access_token'], 'x-api-key': key}


def _etsy_get(path, params=None):
    r = requests.get('https://openapi.etsy.com/v3' + path, headers=_etsy_ctx(), params=params, timeout=30)
    if r.status_code != 200:
        raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:150]))
    return r.json()


_etsy_shop_cache = {}


def _etsy_shop():
    if not _etsy_shop_cache.get('id'):
        shop = _etsy_get('/application/users/me').get('shop_id')
        if not shop:
            raise StoreError('Boutique Etsy introuvable')
        _etsy_shop_cache['id'] = shop
    return _etsy_shop_cache['id']


_ETSY_RC_SKUS = {}   # receipt_id -> [(listing_id, sku)] de la derniere lecture


def _etsy_paid_receipts():
    """Commandes Etsy payees recentes (4 jours) -> ([receipt_id], [(receipt_id, [listing_id])])."""
    shop = _etsy_shop()
    data = _etsy_get('/application/shops/%s/receipts' % shop,
                     {'limit': 100, 'was_paid': 'true', 'min_created': int(time.time()) - 4 * 86400})
    ids, lst = [], []
    for r in data.get('results', []):
        rid = str(r.get('receipt_id'))
        ids.append(rid)
        lst.append((rid, [str(t.get('listing_id')) for t in (r.get('transactions') or []) if t.get('listing_id')]))
    for r in data.get('results', []):
        _ETSY_RC_SKUS[str(r.get('receipt_id'))] = [(str(t.get('listing_id')), str(t.get('sku') or '')) for t in (r.get('transactions') or []) if t.get('listing_id')]
    return ids, lst


def _etsy_stock_left(ref):
    inv = _etsy_get('/application/listings/%s/inventory' % ref['id'])
    prods = inv.get('products', [])
    qty = 0
    for p in prods:
        for o in p.get('offerings', []):
            if o.get('is_enabled', True):
                qty += int(o.get('quantity') or 0)
    return len(prods), qty


def _etsy_page(offset):
    """Une page (100) d'annonces Etsy actives et achetables -> (items, count_total)."""
    shop = _etsy_shop()
    j = _etsy_get('/application/shops/%s/listings' % shop, {'state': 'active', 'limit': 100, 'offset': offset, 'includes': 'Images'})
    out = []
    for it in j.get('results', []):
        qty = it.get('quantity')
        if qty is not None and int(qty) <= 0:
            continue
        pr = it.get('price') or {}
        price = ''
        if pr.get('amount') is not None:
            price = '%.2f' % (pr['amount'] / (pr.get('divisor') or 100))
        skus = it.get('skus') or []
        out.append({'id': str(it.get('listing_id')), 'title': it.get('title', ''),
                    'sku': (skus[0] if skus else '').strip(), 'price': price, 'url': it.get('url', ''),
                    'shop': shop, 'qty': qty,
                    'img': ((it.get('images') or [{}])[0].get('url_75x75') or '')})
    return out, int(j.get('count', 0))


def _etsy_active():
    out, offset = [], 0
    while True:
        items, count = _etsy_page(offset)
        out += items
        offset += 100
        if offset >= count or offset > 5000:
            break
    return out


def _shopify_ctx():
    m = _app_mod()
    _env_bootstrap()
    tok = m.shopify_token_store.get('current')
    if not tok:
        raise StoreError('Shopify non connecte')
    return m.SHOPIFY_SHOP, {'X-Shopify-Access-Token': tok, 'Content-Type': 'application/json'}


def _shopify_count():
    shop, h = _shopify_ctx()
    r = requests.get('https://%s/admin/api/2024-01/products/count.json' % shop, headers=h,
                     params={'status': 'active', 'published_status': 'published'}, timeout=30)
    return int(r.json().get('count', 0)) if r.status_code == 200 else 0


def _shopify_page(cursor=None):
    """Une page (250) de produits Shopify actifs, publies et achetables -> (items, curseur_suivant)."""
    shop, h = _shopify_ctx()
    url = 'https://%s/admin/api/2024-01/products.json' % shop
    fields = 'id,title,handle,variants,image'
    if cursor:
        params = {'limit': 250, 'page_info': cursor, 'fields': fields}
    else:
        params = {'status': 'active', 'published_status': 'published', 'limit': 250, 'fields': fields}
    r = requests.get(url, headers=h, params=params, timeout=40)
    if r.status_code != 200:
        raise StoreError('Shopify %s : %s' % (r.status_code, r.text[:150]))
    out = []
    for p in r.json().get('products', []):
        vs = p.get('variants') or []
        qty, buyable = 0, False
        for v in vs:
            tracked = (v.get('inventory_management') or '') != ''
            q = int(v.get('inventory_quantity') or 0)
            if not tracked or v.get('inventory_policy') == 'continue':
                buyable = True
            elif q > 0:
                buyable = True
            qty += max(q, 0)
        if vs and not buyable:
            continue  # brouillon impossible ici (filtre), mais stock a 0 = plus achetable
        sku = next((v.get('sku') for v in vs if v.get('sku')), '') or ''
        out.append({'id': str(p['id']), 'title': p.get('title', ''), 'sku': sku.strip(),
                    'price': (vs[0].get('price') if vs else '') or '',
                    'url': 'https://%s/products/%s' % (shop, p.get('handle', '')),
                    'img': ((p.get('image') or {}).get('src') or ''), 'qty': qty})
    nxt = (r.links or {}).get('next', {}).get('url') or ''
    token = ''
    if nxt:
        from urllib.parse import urlparse, parse_qs
        token = (parse_qs(urlparse(nxt).query).get('page_info') or [''])[0]
    return out, token


def _shopify_active():
    out, cur = [], None
    for _ in range(40):
        items, cur = _shopify_page(cur)
        out += items
        if not cur:
            break
    return out


@ls_bp.route('/ls/stock_part')
def ls_stock_part():
    """Une page d'une plateforme (le navigateur boucle et affiche le pourcentage d'avancement)."""
    plat = request.args.get('plat', '')
    try:
        if plat == 'ebay':
            page = int(request.args.get('page', 1))
            items, total = _ebay_page(page)
            return jsonify({'items': items, 'pages': total})
        if plat == 'etsy':
            offset = int(request.args.get('offset', 0))
            items, count = _etsy_page(offset)
            return jsonify({'items': items, 'pages': max(1, -(-count // 100)), 'next': offset + 100 if offset + 100 < count else None})
        if plat == 'shopify':
            cur = request.args.get('cursor') or None
            items, nxt = _shopify_page(cur)
            out = {'items': items, 'next': nxt or None}
            if not cur:
                out['pages'] = max(1, -(-_shopify_count() // 250))
            return jsonify(out)
        return jsonify({'error': 'plateforme inconnue'}), 400
    except Exception as e:
        return jsonify({'error': str(e)[:200]}), 500


def _refresh_one(plat, ref):
    """Etat courant d'UNE annonce : {'active': achetable?, 'price', 'qty', 'url'} ou {'error'}."""
    try:
        if plat == 'ebay':
            root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(ref['id']))
            it = root.find('.//%sItem' % EBAY_NS)
            if it is None:
                return {'active': False}
            st = _t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'ListingStatus')
            vs = it.findall('.//%sVariations/%sVariation' % (EBAY_NS, EBAY_NS))
            if vs:
                qty = sum(max(int(_t(v, EBAY_NS + 'Quantity') or 0) - int(_t(v, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0), 0) for v in vs)
            else:
                qty = max(int(_t(it, EBAY_NS + 'Quantity') or 0) - int(_t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0), 0)
            return {'active': st == 'Active' and qty > 0, 'qty': qty,
                    'price': _t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'CurrentPrice') or _t(it, EBAY_NS + 'StartPrice'),
                    'url': _t(it, EBAY_NS + 'ListingDetails/' + EBAY_NS + 'ViewItemURL')}
        if plat == 'etsy':
            j = _etsy_get('/application/listings/%s' % ref['id'])
            pr = j.get('price') or {}
            qty = j.get('quantity')
            return {'active': j.get('state') == 'active' and (qty is None or int(qty) > 0), 'qty': qty,
                    'price': ('%.2f' % (pr['amount'] / (pr.get('divisor') or 100))) if pr.get('amount') is not None else '',
                    'url': j.get('url', '')}
        if plat == 'shopify':
            shop, h = _shopify_ctx()
            r = requests.get('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']), headers=h, timeout=30)
            if r.status_code == 404:
                return {'active': False}
            if r.status_code != 200:
                return {'error': 'Shopify %s' % r.status_code}
            p = r.json().get('product', {})
            vs = p.get('variants') or []
            buyable = any((v.get('inventory_management') or '') == '' or v.get('inventory_policy') == 'continue'
                          or int(v.get('inventory_quantity') or 0) > 0 for v in vs) if vs else True
            return {'active': p.get('status') == 'active' and bool(p.get('published_at')) and buyable,
                    'qty': sum(max(int(v.get('inventory_quantity') or 0), 0) for v in vs),
                    'price': (vs[0].get('price') if vs else '') or '',
                    'url': 'https://%s/products/%s' % (shop, p.get('handle', ''))}
    except Exception as e:
        return {'error': str(e)[:120]}
    return {'error': 'plateforme inconnue'}


@ls_bp.route('/ls/stock_refresh', methods=['POST'])
def ls_stock_refresh():
    """Relit seulement les annonces demandees (pas tout le catalogue)."""
    items = ((request.json or {}).get('items') or [])[:150]
    from concurrent.futures import ThreadPoolExecutor
    jobs = []
    for i, it in enumerate(items):
        for p, ref in (it.get('refs') or {}).items():
            if p in PLATS and ref and ref.get('id'):
                jobs.append((i, p, ref))
    out = [dict() for _ in items]
    # les appels eBay lisent les identifiants dans la requete : on les resout avant de passer aux threads
    creds = _creds()
    from flask import current_app
    app = current_app._get_current_object()
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [(i, p, ex.submit(_refresh_one_ctx, app, creds, p, ref)) for i, p, ref in jobs]
        for i, p, f in futs:
            out[i][p] = f.result()
    return jsonify({'items': out})


def _refresh_one_ctx(app, creds, plat, ref):
    """Execute _refresh_one dans un thread : on recree un contexte de requete portant les identifiants eBay."""
    with app.test_request_context(headers={'X-LS-EBAY-TOKEN': creds['token'], 'X-LS-EBAY-APP': creds['app'],
                                           'X-LS-EBAY-CERT': creds['cert']}):
        return _refresh_one(plat, ref)


@ls_bp.route('/ls/stock_merge', methods=['POST'])
def ls_stock_merge():
    cur = (request.json or {}).get('current') or {}
    merged = _merge({p: cur.get(p) or [] for p in PLATS})
    return jsonify({'items': _view(merged)})


def _deactivate(plat, ref):
    """Desactive un article sur une plateforme. Retourne un texte de resultat."""
    if plat == 'etsy':
        h = _etsy_ctx()
        h['Content-Type'] = 'application/json'
        r = requests.patch('https://openapi.etsy.com/v3/application/shops/%s/listings/%s' % (ref['shop'], ref['id']),
                           headers=h, json={'state': 'inactive'}, timeout=30)
        if r.status_code not in (200, 201):
            raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:120]))
        return 'Etsy -> inactif'
    if plat == 'shopify':
        shop, h = _shopify_ctx()
        r = requests.put('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']), headers=h,
                         json={'product': {'id': int(ref['id']), 'status': 'draft'}}, timeout=30)
        if r.status_code != 200:
            raise StoreError('Shopify %s : %s' % (r.status_code, r.text[:120]))
        return 'Shopify -> brouillon'
    if plat == 'ebay':
        root = _ebay_call('EndFixedPriceItem',
                          '<ItemID>%s</ItemID><EndingReason>NotAvailable</EndingReason>' % xml_escape(ref['id']))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs and 'inventory-based' in errs[0][1].lower():
            return _ebay_inv_end(ref['id'])
        if errs:
            raise StoreError('eBay : ' + errs[0][1][:120])
        return 'eBay -> termine'
    raise StoreError('plateforme inconnue')


def _stock_left(plat, ref):
    """(nb_variantes, quantite_dispo_totale) d'une annonce, ou None si illisible."""
    try:
        if plat == 'ebay':
            root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(ref['id']))
            it = root.find('.//%sItem' % EBAY_NS)
            if it is None:
                return None
            vs = it.findall('.//%sVariations/%sVariation' % (EBAY_NS, EBAY_NS))
            if vs:
                tot = 0
                for v in vs:
                    q = int(_t(v, EBAY_NS + 'Quantity') or 0)
                    s = int(_t(v, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0)
                    tot += max(q - s, 0)
                return len(vs), tot
            q = int(_t(it, EBAY_NS + 'Quantity') or 0)
            s = int(_t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0)
            return 1, max(q - s, 0)
        if plat == 'etsy':
            j = _etsy_get('/application/listings/%s/inventory' % ref['id'])
            ps = j.get('products') or []
            tot = 0
            for p in ps:
                for o in p.get('offerings') or []:
                    if o.get('is_enabled', True) and not o.get('is_deleted'):
                        tot += int(o.get('quantity') or 0)
            return max(len(ps), 1), tot
        if plat == 'shopify':
            shop, h = _shopify_ctx()
            r = requests.get('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']), headers=h,
                             params={'fields': 'variants'}, timeout=30)
            if r.status_code != 200:
                return None
            vs = r.json().get('product', {}).get('variants') or []
            return len(vs), sum(max(int(v.get('inventory_quantity') or 0), 0) for v in vs)
    except Exception:
        return None
    return None


def _merge(current):
    """current = {plat: [items]} -> liste d'articles fusionnes par SKU (sinon titre)."""
    merged = []
    by_sku, by_t = {}, {}
    for plat in PLATS:
        for it in current.get(plat, []):
            tk = _norm_title(it['title'])
            ent = (by_sku.get(it['sku']) if it['sku'] else None) or by_t.get(tk)
            if ent is None or plat in ent['p']:
                ent = {'sku': it['sku'], 'tkey': tk, 'title': it['title'], 'price': it['price'], 'p': {}, 'img': ''}
                merged.append(ent)
            ent['p'][plat] = {k: it[k] for k in ('id', 'url', 'shop') if k in it}
            if it.get('img') and (plat == 'ebay' or not ent['img']):
                ent['img'] = it['img']
            ent.setdefault('price_by', {})[plat] = it['price']
            ent.setdefault('qty_by', {})[plat] = it.get('qty')
            if it['sku'] and not ent['sku']:
                ent['sku'] = it['sku']
            if it['sku']:
                by_sku[it['sku']] = ent
            by_t[tk] = ent
            if plat == 'ebay':
                ent['title'] = it['title']
                ent['price'] = it['price'] or ent['price']
    return merged


def _fetch_all():
    current, errors = {}, {}
    for plat, fn in (('ebay', _ebay_active), ('etsy', _etsy_active), ('shopify', _shopify_active)):
        try:
            current[plat] = fn()
        except Exception as e:  # une plateforme en panne ne bloque pas les autres
            errors[plat] = str(e)[:200]
    return current, errors


def _view(merged, status_by_key=None):
    rows = []
    for e in merged:
        rows.append({'sku': e['sku'], 'title': e['title'], 'price': e['price'], 'img': e.get('img', ''),
                     'price_by': e.get('price_by', {}), 'qty_by': e.get('qty_by', {}),
                     'platforms': {p: e['p'][p].get('url', '') or True for p in e['p']},
                     'refs': {p: {k: e['p'][p][k] for k in ('id', 'shop') if k in e['p'][p]} for p in e['p']}})
    return rows


@ls_bp.route('/ls/stock')
def ls_stock():
    try:
        st, _ = _load(STOCK_PATH)
        items = list((st.get('items') or {}).values())
        return jsonify({'items': items, 'last': st.get('last'), 'errors': st.get('errors', {}),
                        'log': (st.get('log') or [])[-30:]})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500


def _price_align(it, e, ok_plats, out):
    """Un prix modifie directement sur une plateforme est repercute sur les autres (annonces simples uniquement)."""
    try:
        cur = {}
        for p, v in (e.get('price_by') or {}).items():
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f > 0 and p in ok_plats and (e['p'].get(p) or {}).get('id'):
                cur[p] = f
        prev = it.get('pb') or {}
        if len(cur) >= 2 and prev and len(out) < 15:
            changed = [p for p in cur if p in prev and abs(cur[p] - prev[p]) > 0.005]
            targets = {round(cur[p], 2) for p in changed}
            if len(targets) == 1:
                target = targets.pop()
                todo = [q for q in cur if abs(cur[q] - target) > 0.005]
                if todo:
                    multi = False
                    failed = False
                    for q in cur:  # annonces a variantes : prix par variante, on ne touche a rien
                        sl = _stock_left(q, e['p'][q])
                        if sl is None or sl[0] > 1:
                            multi = True
                    if not multi:
                        for q in todo:
                            try:
                                res = _set_price(q, e['p'][q], target)
                                cur[q] = target
                                out.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': [],
                                            'did': 'prix repercute : %s (modifie sur %s)' % (res, '+'.join(changed))})
                            except Exception as ex:
                                failed = True
                                out.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': [],
                                            'error': 'prix %s : %s' % (q, str(ex)[:100])})
                        if failed:
                            return  # on garde l'ancien prix de reference : nouvel essai a la prochaine synchro
        if cur:
            it['pb'] = {p: round(v, 2) for p, v in cur.items()}
    except Exception:
        pass


def _ebay_sold_skus(days=10):
    """SKU vendus sur eBay ces derniers jours (liste des ventes), meme si l'annonce n'a jamais ete vue active."""
    out, page, total = set(), 1, 1
    while page <= total and page <= 5:
        root = _ebay_call('GetMyeBaySelling',
                          '<SoldList><Include>true</Include><DurationInDays>%d</DurationInDays><Pagination>'
                          '<EntriesPerPage>200</EntriesPerPage><PageNumber>%d</PageNumber></Pagination></SoldList>' % (days, page))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            raise StoreError('eBay : ' + errs[0][1][:120])
        for tr in root.findall('.//%sSoldList//%sTransaction' % (EBAY_NS, EBAY_NS)):
            it = tr.find(EBAY_NS + 'Item')
            if it is None:
                continue
            sku = (_t(it, EBAY_NS + 'SKU') or _t(tr, EBAY_NS + 'Variation/' + EBAY_NS + 'SKU')).strip()
            if sku:
                out.add(sku)
        total = int(_t(root, './/%sSoldList/%sPaginationResult/%sTotalNumberOfPages' % (EBAY_NS, EBAY_NS, EBAY_NS)) or 1)
        page += 1
    return out


def _shopify_sold_skus(days=10):
    """SKU des commandes Shopify payees ces derniers jours (non annulees)."""
    shop, h = _shopify_ctx()
    since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - days * 86400))
    r = requests.get('https://%s/admin/api/2024-01/orders.json' % shop, headers=h, timeout=40,
                     params={'status': 'any', 'financial_status': 'paid', 'created_at_min': since,
                             'limit': 250, 'fields': 'line_items,cancelled_at'})
    if r.status_code != 200:
        raise StoreError('Shopify commandes %s' % r.status_code)
    out = set()
    for o in r.json().get('orders', []):
        if o.get('cancelled_at'):
            continue
        for li in o.get('line_items') or []:
            s = (li.get('sku') or '').strip()
            if s:
                out.add(s)
    return out


_sync_state = {'running': False, 'started': None, 'finished': None, 'code': None, 'result': None, 'error': None,
               'phase': None}
_sync_state_lock = threading.Lock()
_BOOT = time.time()


def _rss_mb():
    try:
        with open('/proc/self/status') as f:
            for ln in f:
                if ln.startswith('VmRSS'):
                    return round(int(ln.split()[1]) / 1024)
    except Exception:
        pass
    return None


def _ph(name):
    _sync_state['phase'] = '%s @%ss %sMB' % (name, round(time.time() - (_sync_state.get('started') or time.time())), _rss_mb())


def _sync_worker(run_id):
    """Execute la vraie synchro hors requete HTTP (evite le delai du serveur) et garde le resultat / l'erreur."""
    try:
        res, code = _stock_sync_core(False)
        res = json.loads(json.dumps(res, default=str))
        _sync_state.update(code=code, result=res, error=(res.get('error') if code != 200 else None))
    except BaseException as e:
        _sync_state.update(code=500, result=None,
                           error='%s: %s | %s' % (type(e).__name__, e, traceback.format_exc()[-900:]))
    finally:
        _sync_state['finished'] = time.time()
        _sync_state['running'] = False


@ls_bp.route('/ls/stock_sync', methods=['GET', 'POST'])
def ls_stock_sync():
    key = os.environ.get('STOCK_CRON_KEY', '').strip()
    dry = request.args.get('dry') == '1'
    if key and not dry and request.args.get('key') != key:
        return jsonify({'error': 'cle invalide'}), 403
    if dry or request.args.get('wait') == '1':  # mode synchrone (vue a blanc, diagnostic)
        res, code = _stock_sync_core(dry)
        return jsonify(res), code
    with _sync_state_lock:
        if _sync_state['running']:
            return jsonify({'started': _sync_state['started'], 'already_running': True}), 202
        run_id = time.time()
        _sync_state.update(running=True, started=run_id, finished=None, code=None, result=None, error=None)
        threading.Thread(target=_sync_worker, args=(run_id,), daemon=True).start()
    return jsonify({'started': run_id}), 202


@ls_bp.route('/ls/stock_sync_status')
def ls_stock_sync_status():
    return jsonify(dict(_sync_state, now=time.time(), boot=_BOOT, rss_mb=_rss_mb()))


def _stock_sync_core(dry):
    """Corps de la synchro -> (dict, code HTTP)."""
    if not _sync_lock.acquire(blocking=False):
        return {'error': 'synchronisation deja en cours'}, 409
    t0 = time.time()
    tm = {}
    try:
        current, errors = _fetch_all()
        merged = _merge(current)
        tm['fetch'] = round(time.time() - t0)
        _ph('fetched')
        if dry:
            return {'dry': True, 'items': _view(merged), 'errors': errors,
                    'counts': {p: len(current.get(p, [])) for p in PLATS}}, 200

        st, sha = _load(STOCK_PATH)
        _ph('stock charge')
        items = st.get('items') or {}
        now = _today_key()[1]
        ok_plats = [p for p in PLATS if p in current]
        # garde-fou : une plateforme qui renvoie 0 alors qu'on en connaissait beaucoup = panne probable
        for p in list(ok_plats):
            known = sum(1 for i in items.values() if i.get('status') == 'active' and (i['p'].get(p) or {}).get('active'))
            if known >= 5 and not current[p]:
                errors[p] = 'liste vide alors que %d articles etaient connus : ignore' % known
                ok_plats.remove(p)

        idx_sku = {i['sku']: k for k, i in items.items() if i.get('sku')}
        idx_t = {i['tkey']: k for k, i in items.items() if i.get('tkey')}
        seen_keys = set()
        price_actions = []
        for e in merged:
            k = idx_sku.get(e['sku']) if e['sku'] else None
            k = k or idx_t.get(e['tkey'])
            if not k:
                k = e['sku'] or ('t:' + e['tkey'])
                items[k] = {'key': k, 'sku': e['sku'], 'tkey': e['tkey'], 'first': now, 'p': {}, 'status': 'active'}
            it = items[k]
            seen_keys.add(k)
            it.update({'title': e['title'], 'price': e['price']})
            if e.get('img'):
                it['img'] = e['img']
            if e['sku'] and not it.get('sku'):
                it['sku'] = e['sku']
            for p, ref in e['p'].items():
                if it['status'] == 'sold' and not (it['p'].get(p) or {}).get('active'):
                    it['status'] = 'active'  # remis en vente
                it['p'][p] = dict(ref, active=True)
            _price_align(it, e, ok_plats, price_actions)

        _ph('fusion')
        first_run = not st.get('last')
        actions, blocked, newly_sold = list(price_actions), [], []
        cands = []
        etsy_sale_keys = set()
        new_sale_ids, new_sale_skus = set(), {}
        try:
            rc_ids, rc_listings = _etsy_paid_receipts()
            seen_rc = st.get('etsy_rc')
            if seen_rc is not None:  # premier passage : on memorise sans agir
                for rid, lids in rc_listings:
                    if rid not in seen_rc:
                        new_sale_ids |= set(lids)
                        for _lid, _sku in _ETSY_RC_SKUS.get(rid, []):
                            if _sku:
                                new_sale_skus[_sku] = _lid
            _reg = {i.get('sku') for i in items.values() if i.get('sku')}
            # une commande dont le SKU n'est pas encore au registre reste « non vue » : elle sera rapprochee au passage suivant
            _ok = rc_ids if seen_rc is None else [r for r in rc_ids if all((s in _reg) for _l, s in _ETSY_RC_SKUS.get(r, []) if s)]
            st['etsy_rc'] = sorted(set(seen_rc or []) | set(_ok))[-400:]
        except Exception:
            pass  # autorisation « transactions_r » absente ou Etsy injoignable : on retombe sur la detection classique
        _ph('recus etsy')
        for k, it in items.items():
            if it.get('status') != 'active' or not it.get('sku'):
                continue  # sans SKU : rapprochement par titre trop risque, jamais d'action auto
            gone = [p for p in ok_plats if (it['p'].get(p) or {}).get('active') and
                    p not in next((m['p'] for m in merged if (m['sku'] and m['sku'] == it.get('sku')) or m['tkey'] == it.get('tkey')), {})]
            # Vente Etsy confirmee par une commande payee alors que l'annonce reste active (stock non decremente)
            er = it['p'].get('etsy') or {}
            if 'etsy' not in gone and er.get('active') and str(er.get('id')) in new_sale_ids:
                try:
                    sl = _etsy_stock_left(er)
                    if not (sl and sl[1] > 0 and (sl[0] > 1 or sl[1] > 1)):  # pas de variante/quantite restante
                        _deactivate('etsy', er)
                        etsy_sale_keys.add(k)
                        gone = list(gone) + ['etsy']
                except Exception:
                    pass
            # Vente Etsy sur une annonce jamais vue active au registre (article enregistre apres la vente) : rapprochement par SKU
            if 'etsy' not in gone and not er.get('active') and it.get('sku') in new_sale_skus and any((it['p'].get(p) or {}).get('active') for p in ok_plats if p != 'etsy'):
                it['p'].setdefault('etsy', {'id': str(new_sale_skus[it['sku']]), 'shop': None})
                it['p']['etsy']['active'] = True
                etsy_sale_keys.add(k)
                gone = list(gone) + ['etsy']
            if gone:
                cands.append((k, it, gone))
        # Une annonce Shopify absente de la liste « achetable » n'est PAS forcement vendue : brouillon, archivee,
        # supprimee... On ne propage que si le produit est publie et reellement epuise.
        _ph('candidats %d' % len(cands))
        sids = [it['p']['shopify']['id'] for k, it, g in cands if 'shopify' in g and it['p'].get('shopify', {}).get('id')]
        sstates = _shopify_states(sids) if sids else {}
        _ph('etats shopify')
        mass_shop = sum(1 for s in sstates.values() if s.get('sold_out')) > 15  # rattrapage massif = artefact de filtre, pas des ventes
        # Idem Etsy : « inactive / brouillon / expiree » (desactivee a la main ou par Etsy) n'est pas une vente.
        for k, it, gone in cands:
            if 'etsy' in gone and k not in etsy_sale_keys:
                try:
                    e_state = _etsy_get('/application/listings/%s' % it['p']['etsy']['id']).get('state')
                except Exception:
                    e_state = None
                if e_state != 'sold_out':
                    it['p']['etsy']['active'] = False
                    gone = [p for p in gone if p != 'etsy']
                    if not gone:
                        continue
                    # (la liste `gone` locale est reprise ci-dessous)
            if 'shopify' in gone:
                s = sstates.get(str(it['p']['shopify'].get('id')))
                if mass_shop or not (s and s.get('sold_out')):  # brouillon / archive / supprime / etat inconnu : retrait manuel
                    it['p']['shopify']['active'] = False
                    gone = [p for p in gone if p != 'shopify']
                    if not gone:
                        continue
            for p in gone:
                it['p'][p]['active'] = False
            newly_sold.append((k, gone))

        # Ventes confirmees par les commandes recentes (eBay / Shopify) alors que l'annonce a ete vendue AVANT
        # d'avoir ete vue active par la synchro (jamais enregistree sur cette plateforme) : on propage quand meme.
        _ph('candidats verifies %d' % len(newly_sold))
        if not first_run:
            sold_by = {}
            for plat_s, fn in (('ebay', _ebay_sold_skus), ('shopify', _shopify_sold_skus)):
                if plat_s in ok_plats:
                    try:
                        for sk in fn(30):
                            sold_by.setdefault(sk, set()).add(plat_s)
                    except Exception:
                        pass  # liste des ventes indisponible : la detection classique continue
            ns_keys = {k for k, _g in newly_sold}
            for k, it in items.items():
                if it.get('status') != 'active' or not it.get('sku') or it['sku'] not in sold_by or k in ns_keys:
                    continue
                cur_p = next((m['p'] for m in merged if m['sku'] == it['sku']), None)
                if cur_p is None:
                    continue  # plus en ligne nulle part
                extra = sorted(p for p in sold_by[it['sku']] if p not in cur_p)
                if not extra:
                    continue
                for p in extra:
                    it['p'].setdefault(p, {})['active'] = False
                newly_sold.append((k, extra))

        _ph('ventes commandes, a traiter %d' % len(newly_sold))
        if len(newly_sold) > MAX_AUTO and not first_run:
            blocked = [{'key': k, 'title': items[k].get('title'), 'gone_on': g} for k, g in newly_sold]
            for k, g in newly_sold:  # on annule le marquage pour reessayer a la prochaine fois
                for p in g:
                    items[k]['p'][p]['active'] = True
            newly_sold = []
        for k, gone in newly_sold:
            items[k]['pending'] = sorted(set(items[k].get('pending') or []) | set(gone))
        for k, it in items.items():
            gone = it.get('pending')
            if not gone or it.get('status') != 'active':
                continue
            failed = False
            # annonce a variantes / quantite > 1 : on ne desactive que si plus aucun stock
            keep = False
            for q in PLATS:
                ref = it['p'].get(q) or {}
                if q in ok_plats and ref.get('active') and q not in gone:
                    sl = _stock_left(q, ref)
                    if sl is None:
                        keep = True  # doute : on ne touche a rien
                    elif sl[1] > 0 and (sl[0] > 1 or sl[1] > 1):
                        keep = True
            if keep:
                it.pop('pending', None)
                for q in gone:
                    if (it['p'].get(q) or {}).get('active') is False:
                        it['p'][q]['active'] = False
                actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': gone,
                                'did': 'ignore : stock restant sur une variante'})
                continue
            for q in PLATS:
                ref = it['p'].get(q) or {}
                if q in ok_plats and ref.get('active') and q not in gone:
                    try:
                        res = _deactivate(q, ref)
                        ref['active'] = False
                        actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': gone, 'did': res})
                    except Exception as ex:
                        failed = True
                        actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': gone,
                                        'error': '%s : %s' % (q, str(ex)[:120])})
                elif ref.get('active') and q not in gone:
                    failed = True  # plateforme injoignable ce coup-ci : on reessaie plus tard
            if not failed:
                it.pop('pending', None)
                it['status'] = 'sold'
                it['sold_on'] = gone
                it['sold_at'] = now
                it['sold_ts'] = time.time()

        # allegement : pas d'URL stockee, on oublie les vendus de plus de 90 jours
        for it in items.values():
            it.pop('tkey', None) if it.get('sku') else None
            for ref in it['p'].values():
                ref.pop('url', None)
        cutoff = time.time() - 90 * 86400
        for k in [k for k, i in items.items() if i.get('status') == 'sold' and i.get('sold_ts', 0) and i['sold_ts'] < cutoff]:
            del items[k]
        st['items'] = items
        st['last'] = now
        st['errors'] = errors
        log = st.get('log') or []
        for a in actions:
            log.append(dict(a, at=now))
        st['log'] = log[-200:]
        tm['actions'] = round(time.time() - t0)
        _ph('sauvegarde')
        saved = False
        for _ in range(5):
            if _save(st, sha, 'ls: stock sync %s' % now, STOCK_PATH):
                saved = True
                break
            _fresh, sha = _load(STOCK_PATH)
        tm['total'] = round(time.time() - t0)
        return {'ok': saved, 'first_run': first_run, 'checked': {p: len(current.get(p, [])) for p in PLATS},
                'actions': actions, 'blocked': blocked, 'errors': errors, 'timings': tm}, 200
    except StoreError as e:
        return {'error': str(e), 'timings': tm}, 500
    except Exception as e:
        return {'error': 'stock: %s | %s' % (e, traceback.format_exc()[-700:]), 'timings': tm}, 500
    finally:
        _sync_lock.release()


# --------------------------------------------------------------------------
# STOCK : actions groupees (desactiver, prix), lecture d'une annonce source,
# proxy d'images pour l'export vers une autre plateforme
# --------------------------------------------------------------------------
def _set_price(plat, ref, price):
    price = round(float(price), 2)
    if price <= 0:
        raise StoreError('prix invalide')
    if plat == 'ebay':
        root = _ebay_call('ReviseInventoryStatus',
                          '<InventoryStatus><ItemID>%s</ItemID><StartPrice>%.2f</StartPrice></InventoryStatus>'
                          % (xml_escape(ref['id']), price))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            raise StoreError('eBay : ' + errs[0][1][:120])
        return 'eBay %.2f' % price
    if plat == 'shopify':
        shop, h = _shopify_ctx()
        r = requests.get('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']),
                         headers=h, params={'fields': 'id,variants'}, timeout=30)
        if r.status_code != 200:
            raise StoreError('Shopify %s : %s' % (r.status_code, r.text[:100]))
        for v in r.json().get('product', {}).get('variants', []):
            u = requests.put('https://%s/admin/api/2024-01/variants/%s.json' % (shop, v['id']), headers=h,
                             json={'variant': {'id': v['id'], 'price': '%.2f' % price}}, timeout=30)
            if u.status_code != 200:
                raise StoreError('Shopify %s : %s' % (u.status_code, u.text[:100]))
        return 'Shopify %.2f' % price
    if plat == 'etsy':
        h = _etsy_ctx()
        r = requests.get('https://openapi.etsy.com/v3/application/listings/%s/inventory' % ref['id'], headers=h, timeout=30)
        if r.status_code != 200:
            raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:100]))
        inv = r.json()
        products = []
        for pr in inv.get('products', []):
            offs = []
            for o in pr.get('offerings', []):
                off = {'quantity': o.get('quantity', 1), 'is_enabled': o.get('is_enabled', True), 'price': price}
                if o.get('readiness_state_id'):  # exige par Etsy sur chaque offre
                    off['readiness_state_id'] = o['readiness_state_id']
                offs.append(off)
            products.append({'sku': pr.get('sku', ''),
                             'property_values': [{'property_id': pv.get('property_id'), 'property_name': pv.get('property_name'),
                                                  'scale_id': pv.get('scale_id'), 'value_ids': pv.get('value_ids', []),
                                                  'values': pv.get('values', [])} for pv in pr.get('property_values', [])],
                             'offerings': offs})
        body = {'products': products,
                'price_on_property': inv.get('price_on_property') or [],
                'quantity_on_property': inv.get('quantity_on_property') or [],
                'sku_on_property': inv.get('sku_on_property') or [],
                'readiness_state_on_property': inv.get('readiness_state_on_property') or []}
        h2 = dict(h)
        h2['Content-Type'] = 'application/json'
        u = requests.put('https://openapi.etsy.com/v3/application/listings/%s/inventory' % ref['id'],
                         headers=h2, json=body, timeout=30)
        if u.status_code not in (200, 201):
            raise StoreError('Etsy %s : %s' % (u.status_code, u.text[:200]))
        return 'Etsy %.2f' % price
    raise StoreError('plateforme inconnue')


@ls_bp.route('/ls/stock_action', methods=['POST'])
def ls_stock_action():
    """{action: 'deactivate'|'price', platforms: [...], items: [{title, refs:{plat:{id,shop}}, price}]}"""
    d = request.json or {}
    action = d.get('action')
    plats = [p for p in (d.get('platforms') or []) if p in PLATS]
    items = d.get('items') or []
    if action not in ('deactivate', 'price') or not plats or not items:
        return jsonify({'error': 'parametres invalides'}), 400
    if len(items) > 200:
        return jsonify({'error': 'maximum 200 articles a la fois'}), 400
    results = []
    for it in items:
        for p in plats:
            ref = (it.get('refs') or {}).get(p)
            if not ref:
                continue
            row = {'title': it.get('title', ''), 'platform': p}
            try:
                if action == 'deactivate':
                    row['ok'] = _deactivate(p, ref)
                else:
                    row['ok'] = _set_price(p, ref, it.get('price'))
            except Exception as e:
                row['error'] = str(e)[:150]
            results.append(row)
    return jsonify({'results': results})


@ls_bp.route('/ls/sku_used', methods=['POST'])
def ls_sku_used():
    """True si ce SKU appartient a un article deja vendu/desactive (relisting -> il faut un nouveau SKU)."""
    sku = str((request.json or {}).get('sku') or '').strip()
    if not sku:
        return jsonify({'used': False})
    try:
        st, _ = _load(STOCK_PATH)
        for it in (st.get('items') or {}).values():
            if it.get('sku') == sku and (it.get('status') == 'sold' or it.get('sold_at')):
                return jsonify({'used': True})
        return jsonify({'used': False})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500


@ls_bp.route('/ls/ebay_set_sku', methods=['POST'])
def ls_ebay_set_sku():
    j = request.json or {}
    item_id, sku = str(j.get('item_id') or '').strip(), str(j.get('sku') or '').strip()
    if not item_id or not sku:
        return jsonify({'error': 'parametres manquants'}), 400
    try:
        root = _ebay_call('ReviseFixedPriceItem',
                          '<Item><ItemID>%s</ItemID><SKU>%s</SKU></Item>' % (xml_escape(item_id), xml_escape(sku)))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            return jsonify({'error': 'eBay : ' + errs[0][1][:150]}), 400
        return jsonify({'ok': True})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'eBay : %s' % e}), 500


@ls_bp.route('/ls/ebay_relist', methods=['POST'])
def ls_ebay_relist():
    """Remet en ligne une annonce eBay terminee, avec un nouveau SKU -> nouvel ItemID."""
    j = request.json or {}
    item_id, sku = str(j.get('item_id') or '').strip(), str(j.get('sku') or '').strip()
    if not item_id or not sku:
        return jsonify({'error': 'parametres manquants'}), 400
    try:
        root = _ebay_call('RelistFixedPriceItem',
                          '<Item><ItemID>%s</ItemID><SKU>%s</SKU></Item>' % (xml_escape(item_id), xml_escape(sku)))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            return jsonify({'error': 'eBay : ' + errs[0][1][:200]}), 400
        n = root.find('.//%sItemID' % EBAY_NS)
        return jsonify({'ok': True, 'item_id': n.text if n is not None else None})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'eBay : %s' % e}), 500


@ls_bp.route('/ls/ebay_desc_replace', methods=['POST'])
def ls_ebay_desc_replace():
    """Remplace un texte dans la description d'une annonce eBay (GetItem puis ReviseFixedPriceItem)."""
    j = request.json or {}
    item_id, old, new = str(j.get('item_id') or '').strip(), j.get('old') or '', j.get('new') or ''
    if not item_id or not old:
        return jsonify({'error': 'parametres manquants'}), 400
    try:
        root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(item_id))
        d = root.find('.//%sItem/%sDescription' % (EBAY_NS, EBAY_NS))
        desc = (d.text or '') if d is not None else ''
        if old not in desc:
            return jsonify({'error': 'texte introuvable', 'found': False, 'len': len(desc)}), 404
        desc = desc.replace(old, new)
        root = _ebay_call('ReviseFixedPriceItem',
                          '<Item><ItemID>%s</ItemID><Description><![CDATA[%s]]></Description></Item>' % (xml_escape(item_id), desc.replace(']]>', ']]]]><![CDATA[>')))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            return jsonify({'error': 'eBay : ' + errs[0][1][:150]}), 400
        return jsonify({'ok': True})
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'eBay : %s' % e}), 500


# --------------------------------------------------------------------------
# RAPPORT : annonces non actives (vendues / brouillons / inactives) + stockage du rapport
# --------------------------------------------------------------------------
@ls_bp.route('/ls/report_part')
def ls_report_part():
    """Annonces NON actives, page par page : etsy (state=sold_out|inactive|draft|expired),
    shopify (status=draft|archived), ebay (SoldList 60 jours)."""
    plat, kind = request.args.get('plat', ''), request.args.get('kind', '')
    try:
        if plat == 'etsy':
            if kind not in ('sold_out', 'inactive', 'draft', 'expired'):
                return jsonify({'error': 'etat inconnu'}), 400
            offset = int(request.args.get('offset', 0))
            shop = _etsy_shop()
            j = _etsy_get('/application/shops/%s/listings' % shop, {'state': kind, 'limit': 100, 'offset': offset})
            items = [{'id': str(it.get('listing_id')), 'title': it.get('title', ''),
                      'sku': ((it.get('skus') or [''])[0] or '').strip(), 'st': kind,
                      'ts': it.get('state_timestamp') or it.get('last_modified_timestamp')} for it in j.get('results', [])]
            count = int(j.get('count', 0))
            return jsonify({'items': items, 'count': count, 'next': offset + 100 if offset + 100 < count else None})
        if plat == 'shopify':
            if kind not in ('draft', 'archived'):
                return jsonify({'error': 'etat inconnu'}), 400
            shop, h = _shopify_ctx()
            cur = request.args.get('cursor') or None
            fields = 'id,title,variants,status,updated_at'
            params = {'limit': 250, 'page_info': cur, 'fields': fields} if cur else {'status': kind, 'limit': 250, 'fields': fields}
            r = requests.get('https://%s/admin/api/2024-01/products.json' % shop, headers=h, params=params, timeout=40)
            if r.status_code != 200:
                return jsonify({'error': 'Shopify %s' % r.status_code}), 500
            items = []
            for p in r.json().get('products', []):
                vs = p.get('variants') or []
                items.append({'id': str(p['id']), 'title': p.get('title', ''),
                              'sku': next((v.get('sku') for v in vs if v.get('sku')), '') or '', 'st': kind,
                              'ts': p.get('updated_at')})
            nxt = (r.links or {}).get('next', {}).get('url') or ''
            token = ''
            if nxt:
                from urllib.parse import urlparse, parse_qs
                token = (parse_qs(urlparse(nxt).query).get('page_info') or [''])[0]
            return jsonify({'items': items, 'next': token or None})
        if plat == 'ebay':
            page = int(request.args.get('page', 1))
            root = _ebay_call('GetMyeBaySelling',
                              '<SoldList><Include>true</Include><DurationInDays>60</DurationInDays><Pagination>'
                              '<EntriesPerPage>200</EntriesPerPage><PageNumber>%d</PageNumber></Pagination></SoldList>' % page)
            errs = [e for e in _errors(root) if e[0] == 'Error']
            if errs:
                return jsonify({'error': 'eBay : ' + errs[0][1][:150]}), 500
            items = []
            for tr in root.findall('.//%sSoldList//%sTransaction' % (EBAY_NS, EBAY_NS)):
                it = tr.find(EBAY_NS + 'Item')
                if it is None:
                    continue
                items.append({'id': _t(it, EBAY_NS + 'ItemID'), 'title': _t(it, EBAY_NS + 'Title'),
                              'sku': (_t(it, EBAY_NS + 'SKU') or _t(tr, EBAY_NS + 'Variation/' + EBAY_NS + 'SKU')).strip(),
                              'st': 'sold', 'ts': _t(tr, EBAY_NS + 'CreatedDate')})
            total = int(_t(root, './/%sSoldList/%sPaginationResult/%sTotalNumberOfPages' % (EBAY_NS, EBAY_NS, EBAY_NS)) or 1)
            return jsonify({'items': items, 'pages': total})
        return jsonify({'error': 'plateforme inconnue'}), 400
    except Exception as e:
        return jsonify({'error': str(e)[:200]}), 500


@ls_bp.route('/ls/report_save', methods=['POST'])
def ls_report_save():
    """Enregistre une partie du rapport dans la branche de donnees (lue ensuite par Claude)."""
    j = request.json or {}
    name = re.sub(r'[^a-z0-9_]', '', str(j.get('name') or 'part'))[:30]
    path = 'ls_report_%s.json' % name
    try:
        for _ in range(4):
            _old, sha = _load(path)
            if _save(j.get('data'), sha, 'ls: report %s' % name, path):
                return jsonify({'ok': True, 'path': path})
        return jsonify({'error': 'conflit'}), 409
    except StoreError as e:
        return jsonify({'error': str(e)}), 500


@ls_bp.route('/ls/stock_source', methods=['POST'])
def ls_stock_source():
    """Lit une annonce existante (eBay > Shopify > Etsy) : titre, description, prix, photos, tags."""
    refs = (request.json or {}).get('refs') or {}
    out = {}
    try:
        if refs.get('ebay'):
            root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(refs['ebay']['id']))
            it = root.find('.//%sItem' % EBAY_NS)
            if it is not None:
                vr = _ebay_variants(it)
                out['ebay'] = {
                    'title': _t(it, EBAY_NS + 'Title'), 'description': _t(it, EBAY_NS + 'Description'),
                    'price': _t(it, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'CurrentPrice') or _t(it, EBAY_NS + 'StartPrice'),
                    'sku': _t(it, EBAY_NS + 'SKU') or _t(it, EBAY_NS + 'Variations/' + EBAY_NS + 'Variation/' + EBAY_NS + 'SKU'),
                    'images': [e.text for e in it.findall('.//%sPictureDetails/%sPictureURL' % (EBAY_NS, EBAY_NS)) if e.text],
                    'variants': vr,
                }
                if vr:  # annonce a variantes : le prix de reference est le plus bas
                    out['ebay']['price'] = '%.2f' % min(r['price'] for r in vr['rows'] if r['price'] > 0) if any(r['price'] > 0 for r in vr['rows']) else out['ebay']['price']
    except Exception as e:
        out['ebay_error'] = str(e)[:120]
    try:
        if refs.get('shopify'):
            shop, h = _shopify_ctx()
            r = requests.get('https://%s/admin/api/2024-01/products/%s.json' % (shop, refs['shopify']['id']), headers=h, timeout=30)
            if r.status_code == 200:
                pr = r.json().get('product', {})
                vs = pr.get('variants') or [{}]
                out['shopify'] = {'title': pr.get('title', ''), 'description': pr.get('body_html', ''),
                                  'price': vs[0].get('price', ''), 'sku': vs[0].get('sku', ''),
                                  'images': [i.get('src') for i in pr.get('images', []) if i.get('src')],
                                  'tags': [t.strip() for t in (pr.get('tags') or '').split(',') if t.strip()],
                                  'variants': _shopify_variants(pr)}
    except Exception as e:
        out['shopify_error'] = str(e)[:120]
    try:
        if refs.get('etsy'):
            j = _etsy_get('/application/listings/%s' % refs['etsy']['id'], {'includes': 'Images'})
            pr = j.get('price') or {}
            out['etsy'] = {'title': j.get('title', ''), 'description': j.get('description', ''),
                           'price': ('%.2f' % (pr['amount'] / (pr.get('divisor') or 100))) if pr.get('amount') is not None else '',
                           'sku': (j.get('skus') or [''])[0],
                           'images': [i.get('url_fullxfull') for i in j.get('images', []) if i.get('url_fullxfull')],
                           'tags': j.get('tags') or [], 'materials': j.get('materials') or [],
                           'variants': _etsy_variants(refs['etsy']['id'])}
    except Exception as e:
        out['etsy_error'] = str(e)[:120]
    return jsonify(out)


# --------------------------------------------------------------------------
# VARIANTES (choix du numero, de la taille, de la couleur...) : lecture sur l'annonce source,
# application sur Etsy / Shopify. Format commun :
#   {'options': ['Number'], 'rows': [{'vals': ['3'], 'price': 45.0, 'qty': 1}, ...]}
# --------------------------------------------------------------------------
def _clean_variants(names, rows):
    names = [(str(n).strip()[:1].upper() + str(n).strip()[1:]) if str(n).strip().islower() else str(n).strip()
             for n in names if str(n).strip()]
    rows = [r for r in rows if r.get('qty', 0) > 0 and len(r['vals']) == len(names) and all(str(v).strip() for v in r['vals'])]
    if not names or len(names) > 2 or len(rows) < 2:
        return None  # Etsy accepte 2 options au plus ; une seule variante en stock = annonce simple
    seen, out = set(), []
    for r in rows:
        k = tuple(str(v).strip() for v in r['vals'])
        if k in seen:
            continue
        seen.add(k)
        out.append({'vals': list(k), 'price': float(r.get('price') or 0), 'qty': int(r['qty'])})
    return {'options': names, 'rows': out} if len(out) >= 2 else None


def _ebay_variants(it):
    vs = it.findall('.//%sVariations/%sVariation' % (EBAY_NS, EBAY_NS))
    if len(vs) < 2:
        return None
    names, rows = [], []
    for v in vs:
        spec = [(_t(n, EBAY_NS + 'Name').strip(), _t(n, EBAY_NS + 'Value').strip())
                for n in v.findall('./%sVariationSpecifics/%sNameValueList' % (EBAY_NS, EBAY_NS))]
        if not spec:
            continue
        if not names:
            names = [n for n, _x in spec]
        d = dict(spec)
        qty = max(int(_t(v, EBAY_NS + 'Quantity') or 0) - int(_t(v, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0), 0)
        try:
            price = float(_t(v, EBAY_NS + 'StartPrice') or 0)
        except ValueError:
            price = 0.0
        rows.append({'vals': [d.get(n, '') for n in names], 'price': price, 'qty': qty})
    return _clean_variants(names, rows)


def _shopify_variants(pr):
    opts = [o.get('name') or '' for o in (pr.get('options') or [])]
    vs = pr.get('variants') or []
    if len(vs) < 2 or not opts or opts == ['Title']:
        return None
    rows = []
    for v in vs:
        try:
            price = float(v.get('price') or 0)
        except ValueError:
            price = 0.0
        rows.append({'vals': [v.get('option%d' % (i + 1)) or '' for i in range(len(opts))], 'price': price,
                     'qty': int(v.get('inventory_quantity') or 0)})
    return _clean_variants(opts, rows)


def _etsy_variants(lid):
    prods = (_etsy_get('/application/listings/%s/inventory' % lid).get('products')) or []
    if len(prods) < 2:
        return None
    names, rows = [], []
    for p in prods:
        if p.get('is_deleted'):
            continue
        pvs = p.get('property_values') or []
        if not pvs:
            continue
        if not names:
            names = [pv.get('property_name') or '' for pv in pvs]
        d = {pv.get('property_name') or '': ', '.join(pv.get('values') or []) for pv in pvs}
        o = (p.get('offerings') or [{}])[0]
        pr = o.get('price') or {}
        price = (pr.get('amount') or 0) / float(pr.get('divisor') or 100)
        rows.append({'vals': [d.get(n, '') for n in names], 'price': price,
                     'qty': int(o.get('quantity') or 0) if o.get('is_enabled', True) else 0})
    return _clean_variants(names, rows)


def _apply_variants_etsy(lid, variants, sku, force=False):
    h = _etsy_ctx()
    r = requests.get('https://openapi.etsy.com/v3/application/listings/%s/inventory' % lid, headers=h, timeout=30)
    if r.status_code != 200:
        raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:150]))
    prods = r.json().get('products') or []
    if not force and (len(prods) > 1 or any(p.get('property_values') for p in prods)):
        return {'skipped': 'deja a variantes sur Etsy'}
    o0 = ((prods[0].get('offerings') or [{}])[0]) if prods else {}
    rs = o0.get('readiness_state_id')
    p0 = o0.get('price') or {}
    price0 = (p0.get('amount') or 0) / float(p0.get('divisor') or 100)
    opts = variants['options']
    pids = [513, 514][:len(opts)]  # proprietes « personnalisees » d'Etsy
    products = []
    for row in variants['rows']:
        off = {'quantity': int(row['qty']), 'is_enabled': True, 'price': round(float(row['price'] or price0), 2)}
        if rs:
            off['readiness_state_id'] = rs
        products.append({'sku': sku or '',
                         'property_values': [{'property_id': pids[k], 'property_name': str(opts[k])[:20], 'scale_id': None,
                                              'value_ids': [], 'values': [str(row['vals'][k])[:45]]} for k in range(len(opts))],
                         'offerings': [off]})
    prices = {p['offerings'][0]['price'] for p in products}
    body = {'products': products, 'price_on_property': pids if len(prices) > 1 else [], 'quantity_on_property': pids,
            'sku_on_property': [], 'readiness_state_on_property': []}
    h2 = dict(h)
    h2['Content-Type'] = 'application/json'
    u = requests.put('https://openapi.etsy.com/v3/application/listings/%s/inventory' % lid, headers=h2, json=body, timeout=40)
    if u.status_code not in (200, 201):
        raise StoreError('Etsy %s : %s' % (u.status_code, u.text[:300]))
    return {'n': len(products)}


def _apply_variants_shopify(pid, variants, sku, force=False):
    shop, h = _shopify_ctx()
    base = 'https://%s/admin/api/2024-01' % shop
    r = requests.get(base + '/products/%s.json' % pid, headers=h, timeout=30)
    if r.status_code != 200:
        raise StoreError('Shopify %s : %s' % (r.status_code, r.text[:150]))
    pr = r.json().get('product', {})
    vs0 = pr.get('variants') or []
    if not force and len(vs0) > 1:
        return {'skipped': 'deja a variantes sur Shopify'}
    price0 = float((vs0[0].get('price') if vs0 else 0) or 0)
    opts = variants['options']
    # Les quantites par variante exigent les droits « inventaire » du jeton Shopify : on verifie AVANT de toucher au produit.
    loc_id = None
    if vs0 and vs0[0].get('inventory_item_id'):
        pr_lv = requests.get(base + '/inventory_levels.json', headers=h, timeout=30,
                             params={'inventory_item_ids': vs0[0]['inventory_item_id']})
        if pr_lv.status_code != 200:
            raise StoreError("Shopify : droits « inventaire » manquants sur le jeton (read_inventory / write_inventory) : "
                             "rien n'a ete modifie sur ce produit")
        lv = pr_lv.json().get('inventory_levels') or []
        loc_id = lv[0].get('location_id') if lv else None
    if not loc_id:
        raise StoreError("Shopify : emplacement de stock introuvable : rien n'a ete modifie sur ce produit")
    vbody = []
    for k, row in enumerate(variants['rows']):
        vb = {'price': '%.2f' % float(row['price'] or price0), 'sku': sku or '', 'inventory_management': 'shopify',
              'inventory_policy': 'deny', 'requires_shipping': True}
        for i, v in enumerate(row['vals']):
            vb['option%d' % (i + 1)] = str(v)[:255]
        if k == 0 and vs0:
            vb['id'] = vs0[0]['id']  # la variante existante est reutilisee, les autres sont creees
        vbody.append(vb)
    obody = [{'name': str(n)[:255]} for n in opts]
    for i, o in enumerate((pr.get('options') or [])[:len(opts)]):
        obody[i]['id'] = o['id']  # on renomme l'option « Title » au lieu d'en ajouter une
    u = requests.put(base + '/products/%s.json' % pid, headers=h, json={'product': {'id': int(pid), 'options': obody, 'variants': vbody}}, timeout=40)
    if u.status_code != 200:
        raise StoreError('Shopify %s : %s' % (u.status_code, u.text[:300]))
    newv = u.json().get('product', {}).get('variants') or []
    want = {tuple(str(v) for v in row['vals']): int(row['qty']) for row in variants['rows']}
    for v in newv:
        key = tuple(str(v.get('option%d' % (i + 1)) or '') for i in range(len(opts)))
        if key not in want or not v.get('inventory_item_id'):
            continue
        s = requests.post(base + '/inventory_levels/set.json', headers=h, timeout=30,
                          json={'location_id': loc_id, 'inventory_item_id': v['inventory_item_id'], 'available': want[key]})
        if s.status_code != 200:
            raise StoreError('Shopify stock %s : %s' % (s.status_code, s.text[:200]))
    return {'n': len(newv)}


@ls_bp.route('/ls/variants_apply', methods=['POST'])
def ls_variants_apply():
    """{plat:'etsy'|'shopify', ref:{id}, variants:{options,rows}, sku, force?} -> recree les variantes sur l'annonce."""
    j = request.json or {}
    plat, ref, v = j.get('plat'), j.get('ref') or {}, j.get('variants') or {}
    clean = _clean_variants(v.get('options') or [], [
        {'vals': [str(x) for x in (r.get('vals') or [])], 'price': r.get('price') or 0, 'qty': int(r.get('qty') or 0)}
        for r in (v.get('rows') or [])])
    if not ref.get('id') or not clean:
        return jsonify({'error': 'variantes invalides (2 options maximum, 2 variantes en stock minimum)'}), 400
    try:
        if plat == 'etsy':
            res = _apply_variants_etsy(ref['id'], clean, j.get('sku'), bool(j.get('force')))
        elif plat == 'shopify':
            res = _apply_variants_shopify(ref['id'], clean, j.get('sku'), bool(j.get('force')))
        else:
            return jsonify({'error': 'plateforme inconnue'}), 400
        return jsonify(dict(res, ok=True))
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': 'variantes: %s' % e}), 500


_IMG_OK = re.compile(r'^https://([a-z0-9-]+\.)*(ebayimg\.com|etsystatic\.com|shopify\.com|shopifycdn\.com)/', re.I)


@ls_bp.route('/ls/imgproxy')
def ls_imgproxy():
    from flask import Response
    url = request.args.get('url', '')
    if not _IMG_OK.match(url):
        return jsonify({'error': 'hote non autorise'}), 400
    try:
        r = requests.get(url, timeout=25)
        if r.status_code != 200 or len(r.content) > 12 * 1024 * 1024:
            return jsonify({'error': 'image indisponible'}), 502
        return Response(r.content, mimetype=r.headers.get('Content-Type', 'image/jpeg'),
                        headers={'Cache-Control': 'public, max-age=3600'})
    except Exception as e:
        return jsonify({'error': str(e)[:100]}), 502


@ls_bp.route('/ls/stock_desc_update', methods=['POST'])
def ls_stock_desc_update():
    """{refs:{plat:{id,shop}}, title, html, text} -> met a jour titre + description sur chaque plateforme."""
    j = request.json or {}
    refs = j.get('refs') or {}
    title = (j.get('title') or '').strip()
    html = j.get('html') or ''
    text = j.get('text') or ''
    res = {}
    if not html and not title:
        return jsonify({'error': 'rien a enregistrer'}), 400
    if 'ebay' in refs and refs['ebay'].get('id'):
        try:
            inner = '<ItemID>%s</ItemID>' % xml_escape(refs['ebay']['id'])
            if title:
                inner += '<Title>%s</Title>' % xml_escape(title[:80])
            if html:
                inner += '<Description><![CDATA[%s]]></Description>' % html.replace(']]>', ']]]]><![CDATA[>')
            root = _ebay_call('ReviseFixedPriceItem', '<Item>%s</Item>' % inner)
            errs = [e for e in _errors(root) if e[0] == 'Error']
            if errs and 'inventory-based' in errs[0][1].lower():
                res['ebay'] = _ebay_inv_revise(refs['ebay']['id'], j.get('sku') or refs['ebay'].get('sku') or '', title, html, j.get('aspects'))
            else:
                res['ebay'] = {'error': errs[0][1][:150]} if errs else {'ok': True}
        except Exception as e:
            res['ebay'] = {'error': str(e)[:150]}
    if 'shopify' in refs and refs['shopify'].get('id'):
        try:
            shop, h = _shopify_ctx()
            prod = {'id': int(refs['shopify']['id'])}
            if title:
                prod['title'] = title
            if html:
                prod['body_html'] = html
            r = requests.put('https://%s/admin/api/2024-01/products/%s.json' % (shop, refs['shopify']['id']),
                             headers=h, json={'product': prod}, timeout=40)
            res['shopify'] = {'ok': True} if r.status_code == 200 else {'error': 'Shopify %s : %s' % (r.status_code, r.text[:100])}
        except Exception as e:
            res['shopify'] = {'error': str(e)[:150]}
    if 'etsy' in refs and refs['etsy'].get('id'):
        try:
            h = _etsy_ctx()
            h['Content-Type'] = 'application/json'
            body = {}
            if title:
                body['title'] = title[:140]
            if text:
                body['description'] = text
            shop = refs['etsy'].get('shop') or _etsy_shop()
            r = requests.patch('https://openapi.etsy.com/v3/application/shops/%s/listings/%s' % (shop, refs['etsy']['id']),
                               headers=h, json=body, timeout=40)
            res['etsy'] = {'ok': True} if r.status_code in (200, 201) else {'error': 'Etsy %s : %s' % (r.status_code, r.text[:100])}
        except Exception as e:
            res['etsy'] = {'error': str(e)[:150]}
    return jsonify({'results': res})


# --------------------------------------------------------------------------
# Etsy : envoi des photos puis mise en ligne (brouillon -> actif)
# --------------------------------------------------------------------------
@ls_bp.route('/ls/etsy_finish', methods=['POST'])
def ls_etsy_finish():
    """{shop_id, listing_id, images:[{data(base64 jpeg), alt}], activate:true}"""
    d = request.json or {}
    shop, lid = d.get('shop_id'), d.get('listing_id')
    images = (d.get('images') or [])[:10]
    if not shop or not lid:
        return jsonify({'error': 'shop_id / listing_id manquant'}), 400
    out = {'uploaded': 0, 'errors': []}
    try:
        h = _etsy_ctx()
        for i, im in enumerate(images):
            try:
                raw = base64.b64decode(im.get('data', ''))
                r = requests.post('https://openapi.etsy.com/v3/application/shops/%s/listings/%s/images' % (shop, lid),
                                  headers=h, files={'image': ('photo%d.jpg' % (i + 1), raw, 'image/jpeg')},
                                  data={'rank': ((d.get('ranks') or [])[i] if i < len(d.get('ranks') or []) else i + 1), 'alt_text': str(im.get('alt') or '')[:500], 'overwrite': ('true' if d.get('overwrite') else 'false')}, timeout=60)
                if r.status_code in (200, 201):
                    out['uploaded'] += 1
                else:
                    out['errors'].append('photo %d : %s %s' % (i + 1, r.status_code, r.text[:100]))
            except Exception as e:
                out['errors'].append('photo %d : %s' % (i + 1, str(e)[:80]))
        out['activated'] = False
        if d.get('activate', True):
            if out['uploaded'] == 0:
                out['errors'].append("aucune photo envoyee : annonce laissee en brouillon (Etsy exige au moins une photo)")
            else:
                h2 = dict(h)
                h2['Content-Type'] = 'application/json'
                r = requests.patch('https://openapi.etsy.com/v3/application/shops/%s/listings/%s' % (shop, lid),
                                   headers=h2, json={'state': 'active'}, timeout=40)
                if r.status_code in (200, 201):
                    out['activated'] = True
                else:
                    out['errors'].append('mise en ligne : %s %s' % (r.status_code, r.text[:160]))
        return jsonify(out)
    except StoreError as e:
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500



# --------------------------------------------------------------------------
# SYNCHRO DU STOCK PAR VARIANTE (numero) : une vente d'un numero sur une plateforme baisse le meme numero ailleurs.
# Etat par article (st['vs'][cle]) : last = dernier stock observe par plateforme et par numero ;
# owe = baisses restant a appliquer sur une plateforme (reessayees au passage suivant si l'ecriture a echoue).
# Regle : ventes_p = max(last_p - actuel_p, 0) ; a_appliquer_p += somme des ventes des AUTRES plateformes ;
# nouveau stock_p = max(actuel_p - a_appliquer_p, 0). Les hausses (reapprovisionnement) ne sont pas propagees.
# --------------------------------------------------------------------------
_VAR_TITLE = re.compile(r'\bnumbers?\b', re.I)
MAX_VAR_CHANGES = 60


def _vkey(vals):
    return ' / '.join(str(v).strip() for v in vals)


def _var_read_ebay(ref):
    root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(ref['id']))
    it = root.find('.//%sItem' % EBAY_NS)
    if it is None:
        raise StoreError('eBay : annonce illisible')
    out = {}
    for v in it.findall('.//%sVariations/%sVariation' % (EBAY_NS, EBAY_NS)):
        spec = [(_t(n, EBAY_NS + 'Name').strip(), _t(n, EBAY_NS + 'Value').strip())
                for n in v.findall('./%sVariationSpecifics/%sNameValueList' % (EBAY_NS, EBAY_NS))]
        if not spec:
            continue
        sold = int(_t(v, EBAY_NS + 'SellingStatus/' + EBAY_NS + 'QuantitySold') or 0)
        tot = int(_t(v, EBAY_NS + 'Quantity') or 0)
        out[_vkey([x[1] for x in spec])] = {'qty': max(tot - sold, 0), 'sold': sold, 'spec': spec}
    return out


def _var_read_etsy(ref):
    inv = _etsy_get('/application/listings/%s/inventory' % ref['id'])
    out = {}
    for p in inv.get('products') or []:
        if p.get('is_deleted'):
            continue
        pvs = p.get('property_values') or []
        if not pvs:
            continue
        o = (p.get('offerings') or [{}])[0]
        out[_vkey([', '.join(pv.get('values') or []) for pv in pvs])] = {
            'qty': int(o.get('quantity') or 0) if o.get('is_enabled', True) else 0}
    return out


def _var_read_shopify(ref):
    shop, h = _shopify_ctx()
    r = requests.get('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']), headers=h, timeout=30)
    if r.status_code != 200:
        raise StoreError('Shopify %s : %s' % (r.status_code, r.text[:120]))
    pr = r.json().get('product', {})
    opts = [o.get('name') or '' for o in (pr.get('options') or [])]
    vs = pr.get('variants') or []
    if len(vs) < 2 or opts == ['Title']:
        return {}
    return {_vkey([v.get('option%d' % (i + 1)) or '' for i in range(len(opts))]):
            {'qty': int(v.get('inventory_quantity') or 0), 'inv_item': v.get('inventory_item_id')} for v in vs}


_VAR_READ = {'ebay': _var_read_ebay, 'etsy': _var_read_etsy, 'shopify': _var_read_shopify}


def _var_set_ebay(ref, cur, changes):
    for key, qty in changes.items():
        c = cur[key]
        nv = ''.join('<NameValueList><Name>%s</Name><Value>%s</Value></NameValueList>' % (xml_escape(n), xml_escape(v))
                     for n, v in c['spec'])
        root = _ebay_call('ReviseFixedPriceItem',
                          '<Item><ItemID>%s</ItemID><Variations><Variation><Quantity>%d</Quantity>'
                          '<VariationSpecifics>%s</VariationSpecifics></Variation></Variations></Item>'
                          % (xml_escape(ref['id']), int(qty) + int(c.get('sold') or 0), nv))
        errs = [e for e in _errors(root) if e[0] == 'Error']
        if errs:
            raise StoreError('eBay : ' + errs[0][1][:140])
    after = _var_read_ebay(ref)  # controle : le stock disponible doit etre celui demande
    bad = ['%s=%s' % (k, after.get(k, {}).get('qty')) for k, q in changes.items() if after.get(k, {}).get('qty') != q]
    if bad:
        raise StoreError('eBay : stock obtenu different de celui demande (%s)' % ', '.join(bad[:3]))


def _var_set_etsy(ref, cur, changes):
    h = _etsy_ctx()
    r = requests.get('https://openapi.etsy.com/v3/application/listings/%s/inventory' % ref['id'], headers=h, timeout=30)
    if r.status_code != 200:
        raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:150]))
    inv = r.json()
    products = []
    for p in inv.get('products') or []:
        if p.get('is_deleted'):
            continue
        pvs = p.get('property_values') or []
        key = _vkey([', '.join(pv.get('values') or []) for pv in pvs]) if pvs else None
        offs = []
        for o in p.get('offerings') or []:
            pr = o.get('price') or {}
            qty = int(o.get('quantity') or 0)
            enabled = o.get('is_enabled', True)
            if key in changes:
                qty, enabled = int(changes[key]), int(changes[key]) > 0
            off = {'quantity': max(qty, 1), 'is_enabled': bool(enabled),
                   'price': (pr.get('amount') or 0) / float(pr.get('divisor') or 100)}
            if o.get('readiness_state_id'):
                off['readiness_state_id'] = o['readiness_state_id']
            offs.append(off)
        products.append({'sku': p.get('sku', ''),
                         'property_values': [{'property_id': pv.get('property_id'), 'property_name': pv.get('property_name'),
                                              'scale_id': pv.get('scale_id'), 'value_ids': pv.get('value_ids', []),
                                              'values': pv.get('values', [])} for pv in pvs],
                         'offerings': offs})
    body = {'products': products, 'price_on_property': inv.get('price_on_property') or [],
            'quantity_on_property': inv.get('quantity_on_property') or [],
            'sku_on_property': inv.get('sku_on_property') or [],
            'readiness_state_on_property': inv.get('readiness_state_on_property') or []}
    h2 = dict(h)
    h2['Content-Type'] = 'application/json'
    u = requests.put('https://openapi.etsy.com/v3/application/listings/%s/inventory' % ref['id'], headers=h2, json=body, timeout=40)
    if u.status_code not in (200, 201):
        raise StoreError('Etsy %s : %s' % (u.status_code, u.text[:200]))


def _shopify_inv_ok():
    """Le jeton Shopify a-t-il les droits « inventaire » (lecture des emplacements) ?"""
    try:
        shop, h = _shopify_ctx()
        return requests.get('https://%s/admin/api/2024-01/locations.json' % shop, headers=h, timeout=20).status_code == 200
    except Exception:
        return False


def _var_set_shopify(ref, cur, changes):
    shop, h = _shopify_ctx()
    base = 'https://%s/admin/api/2024-01' % shop
    for key, qty in changes.items():
        item = cur[key].get('inv_item')
        lv = requests.get(base + '/inventory_levels.json', headers=h, params={'inventory_item_ids': item}, timeout=30)
        if lv.status_code != 200:
            raise StoreError('Shopify : droits inventaire manquants')
        levels = lv.json().get('inventory_levels') or []
        if not levels:
            raise StoreError('Shopify : emplacement de stock introuvable')
        s = requests.post(base + '/inventory_levels/set.json', headers=h, timeout=30,
                          json={'location_id': levels[0]['location_id'], 'inventory_item_id': item, 'available': int(qty)})
        if s.status_code != 200:
            raise StoreError('Shopify stock %s : %s' % (s.status_code, s.text[:150]))


_VAR_SET = {'ebay': _var_set_ebay, 'etsy': _var_set_etsy, 'shopify': _var_set_shopify}


def _variant_plan(last, owe, cur):
    """Calcul pur (testable) : last/owe/cur = {plat: {cle: qty}} -> (cibles {plat: {cle: qty}}, nouvelles dettes, ventes)."""
    plats = list(cur)
    keys = set.intersection(*[set(cur[p]) for p in plats]) if plats else set()
    sold = {p: {k: max(int(last.get(p, {}).get(k, cur[p][k])) - cur[p][k], 0) for k in keys} for p in plats}
    new_owe, targets = {}, {}
    for p in plats:
        for k in keys:
            n = int(owe.get(p, {}).get(k, 0)) + sum(sold[q][k] for q in plats if q != p)
            if n > 0:
                new_owe.setdefault(p, {})[k] = n
                targets.setdefault(p, {})[k] = max(cur[p][k] - n, 0)
    return targets, new_owe, sold


def _variant_sync(items, ok_plats, st, actions, deadline, dry=False):
    vs = st.setdefault('vs', {})
    shop_ok = None
    changes_done = 0
    for k, it in items.items():
        if it.get('status') != 'active' or it.get('pending') or not _VAR_TITLE.search(it.get('title') or ''):
            continue
        live = [p for p in PLATS if p in ok_plats and (it['p'].get(p) or {}).get('active')]
        if len(live) < 2:
            continue
        if time.time() > deadline:
            break
        cur_full = {}
        try:
            for p in live:
                if p == 'shopify':
                    if shop_ok is None:
                        shop_ok = _shopify_inv_ok()
                    if not shop_ok:
                        continue  # sans droits d'ecriture sur le stock, Shopify ne participe pas
                cur_full[p] = _VAR_READ[p](it['p'][p])
        except Exception as ex:
            actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'error': 'stock par numero (lecture) : %s' % str(ex)[:100]})
            continue
        cur_full = {p: v for p, v in cur_full.items() if len(v) >= 2}
        if len(cur_full) < 2:
            continue
        cur = {p: {key: d['qty'] for key, d in v.items()} for p, v in cur_full.items()}
        rec = vs.get(k) or {}
        last, owe = rec.get('last') or {}, rec.get('owe') or {}
        targets, new_owe, sold = _variant_plan(last, owe, cur) if rec else ({}, {}, {})
        new_last = {p: dict(v) for p, v in cur.items()}
        remaining_owe = {}
        for p, tg in targets.items():
            if dry:
                actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'did': 'A FAIRE %s : %s' % (p, ', '.join('%s %d->%d' % (kk, cur[p][kk], q) for kk, q in tg.items()))})
                remaining_owe[p] = new_owe[p]
                continue
            if changes_done + len(tg) > MAX_VAR_CHANGES:
                remaining_owe[p] = new_owe[p]  # trop de modifications d'un coup : reporte au passage suivant
                continue
            try:
                _VAR_SET[p](it['p'][p], cur_full[p], tg)
                changes_done += len(tg)
                for kk, q in tg.items():
                    new_last[p][kk] = q
                actions.append({'title': it.get('title'), 'sku': it.get('sku'),
                                'did': 'stock par numero %s : %s' % (p, ', '.join('%s %d->%d' % (kk, cur[p][kk], q) for kk, q in tg.items()))})
            except Exception as ex:
                remaining_owe[p] = new_owe[p]  # echec : la baisse reste due, reessayee au prochain passage
                actions.append({'title': it.get('title'), 'sku': it.get('sku'), 'error': 'stock par numero %s : %s' % (p, str(ex)[:110])})
        if not dry:
            vs[k] = {'last': new_last, 'owe': remaining_owe}


@ls_bp.route('/ls/variant_sync', methods=['GET', 'POST'])
def ls_variant_sync():
    """Diagnostic : synchro du stock par numero sur quelques articles. ?apply=1 pour agir (sinon a blanc), ?q=texte, ?limit=N."""
    if not _sync_lock.acquire(blocking=False):
        return jsonify({'error': 'synchronisation deja en cours'}), 409
    try:
        apply_ = request.args.get('apply') == '1'
        q = (request.args.get('q') or '').lower()
        limit = max(1, min(int(request.args.get('limit', 5)), 40))
        st, sha = _load(STOCK_PATH)
        items = st.get('items') or {}
        sel = {k: it for k, it in items.items() if (not q or q in (it.get('title') or '').lower() or q == (it.get('sku') or '').lower())}
        sel = dict(list(sel.items())[:limit]) if not q else sel
        acts = []
        before = json.dumps(st.get('vs') or {}, sort_keys=True)
        t0 = time.time()
        _variant_sync(sel, list(PLATS), st, acts, t0 + 100, dry=not apply_)
        saved = None
        if apply_:
            log = st.get('log') or []
            for a in acts:
                log.append(dict(a, at=_today_key()[1]))
            st['log'] = log[-200:]
            saved = _save(st, sha, 'ls: stock par numero (diagnostic)', STOCK_PATH)
        return jsonify({'apply': apply_, 'n_items': len(sel), 'actions': acts, 'saved': saved, 'secs': round(time.time() - t0),
                        'vs_changed': before != json.dumps(st.get('vs') or {}, sort_keys=True)})
    except Exception as e:
        return jsonify({'error': '%s | %s' % (e, traceback.format_exc()[-400:])}), 500
    finally:
        _sync_lock.release()


def _variant_pass(skip_plats=()):
    """Passage « stock par numero » apres la synchro principale (etat et sauvegarde separes)."""
    if not _sync_lock.acquire(blocking=False):
        return {'skipped': 'synchronisation en cours'}
    try:
        st, sha = _load(STOCK_PATH)
        items = st.get('items') or {}
        acts = []
        _variant_sync(items, [p for p in PLATS if p not in skip_plats], st, acts, time.time() + 280)
        now = _today_key()[1]
        log = st.get('log') or []
        for a in acts:
            log.append(dict(a, at=now))
        st['log'] = log[-200:]
        for _ in range(5):
            if _save(st, sha, 'ls: stock par numero %s' % now, STOCK_PATH):
                break
            _fresh, sha = _load(STOCK_PATH)
        return {'actions': acts}
    finally:
        _sync_lock.release()


def _sync_worker(run_id):  # noqa: F811 - remplace la version precedente : synchro principale puis stock par numero
    try:
        res, code = _stock_sync_core(False)
        res = json.loads(json.dumps(res, default=str))
        if code == 200 and res.get('ok'):
            try:
                res['variants'] = json.loads(json.dumps(_variant_pass(tuple((res.get('errors') or {}).keys())), default=str))
            except Exception as e:
                res['variants'] = {'error': str(e)[:200]}
        _sync_state.update(code=code, result=res, error=(res.get('error') if code != 200 else None))
    except BaseException as e:
        _sync_state.update(code=500, result=None,
                           error='%s: %s | %s' % (type(e).__name__, e, traceback.format_exc()[-900:]))
    finally:
        _sync_state['finished'] = time.time()
        _sync_state['running'] = False



@ls_bp.route('/ls/variant_noop', methods=['POST'])
def ls_variant_noop():
    """Test d'ecriture SANS changement : remet une variante a sa quantite actuelle. {plat, ref:{id}, key?}."""
    j = request.json or {}
    plat, ref = j.get('plat'), j.get('ref') or {}
    try:
        if plat not in _VAR_SET:
            return jsonify({'error': 'plateforme inconnue'}), 400
        cur = _VAR_READ[plat](ref)
        if len(cur) < 2:
            return jsonify({'error': 'pas de variantes'}), 400
        key = j.get('key') if j.get('key') in cur else sorted(cur)[0]
        _VAR_SET[plat](ref, cur, {key: cur[key]['qty']})
        after = _VAR_READ[plat](ref)
        return jsonify({'ok': True, 'key': key, 'before': cur[key]['qty'], 'after': after.get(key, {}).get('qty'),
                        'same_all': {k: v['qty'] for k, v in cur.items()} == {k: v['qty'] for k, v in after.items()}})
    except Exception as e:
        return jsonify({'error': '%s' % e}), 500


# --------------------------------------------------------------------------
# Remise en ligne d'une annonce desactivee (Etsy -> actif, Shopify -> actif)
# --------------------------------------------------------------------------
@ls_bp.route('/ls/stock_activate', methods=['POST'])
def ls_stock_activate():
    """{plat:'etsy'|'shopify', ref:{id,shop}} -> remet l'annonce en ligne."""
    j = request.json or {}
    plat, ref = j.get('plat'), j.get('ref') or {}
    try:
        if plat == 'etsy':
            h = _etsy_ctx()
            h['Content-Type'] = 'application/json'
            shop = ref.get('shop') or _etsy_shop()
            r = requests.patch('https://openapi.etsy.com/v3/application/shops/%s/listings/%s' % (shop, ref['id']),
                               headers=h, json={'state': 'active'}, timeout=40)
            if r.status_code not in (200, 201):
                return jsonify({'error': 'Etsy %s : %s' % (r.status_code, r.text[:160])}), 400
            return jsonify({'ok': True})
        if plat == 'shopify':
            shop, h = _shopify_ctx()
            r = requests.put('https://%s/admin/api/2024-01/products/%s.json' % (shop, ref['id']), headers=h,
                             json={'product': {'id': int(ref['id']), 'status': 'active'}}, timeout=40)
            if r.status_code != 200:
                return jsonify({'error': 'Shopify %s : %s' % (r.status_code, r.text[:160])}), 400
            return jsonify({'ok': True})
        return jsonify({'error': 'plateforme inconnue'}), 400
    except Exception as e:
        return jsonify({'error': str(e)[:200]}), 500



# --------------------------------------------------------------------------
# Caracteristiques eBay (item specifics) + dimensions Etsy : lecture / mise a jour des mesures
# --------------------------------------------------------------------------
_DIM_ASPECTS = {'height': 'h', 'item height': 'h', 'width': 'w', 'item width': 'w', 'diameter': 'w', 'item diameter': 'w',
                'length': 'l', 'item length': 'l', 'depth': 'd', 'item depth': 'd'}


def _ebay_specs_read(item_id):
    root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(item_id))
    it = root.find('.//%sItem' % EBAY_NS)
    if it is None:
        raise StoreError('eBay : annonce illisible')
    out = []
    for nv in it.findall('.//%sItemSpecifics/%sNameValueList' % (EBAY_NS, EBAY_NS)):
        out.append([_t(nv, EBAY_NS + 'Name'), [(v.text or '') for v in nv.findall(EBAY_NS + 'Value')]])
    return out


@ls_bp.route('/ls/stock_specs', methods=['POST'])
def ls_stock_specs():
    """{refs:{ebay:{id}, etsy:{id,shop}}, dims:{w,h,l,d en cm}, apply:bool} : lit les caracteristiques eBay et les
    dimensions Etsy ; avec apply, remplace uniquement les mesures deja presentes (jamais d'ajout)."""
    j = request.json or {}
    refs, dims, apply_ = j.get('refs') or {}, j.get('dims') or {}, bool(j.get('apply'))
    out = {}
    if refs.get('ebay'):
        try:
            specs = _ebay_specs_read(refs['ebay']['id'])
            out['ebay'] = {'before': specs}
            if apply_:
                new, changed, unset = [], [], []
                for name, vals in specs:
                    k = _DIM_ASPECTS.get((name or '').strip().lower())
                    if k:
                        if dims.get(k) is None:
                            unset.append('%s=%s' % (name, ','.join(vals)))
                        else:
                            old = vals[0] if vals else ''
                            nv = ('%s cm' % dims[k]) if 'cm' in old.lower() else ('%.1f in' % (float(dims[k]) / 2.54))
                            vals = [nv]
                            changed.append('%s: %s -> %s' % (name, old, nv))
                    new.append([name, vals])
                if changed:
                    xml = ''.join('<NameValueList><Name>%s</Name>%s</NameValueList>' %
                                  (xml_escape(n), ''.join('<Value>%s</Value>' % xml_escape(v) for v in vs)) for n, vs in new)
                    root = _ebay_call('ReviseFixedPriceItem', '<Item><ItemID>%s</ItemID><ItemSpecifics>%s</ItemSpecifics></Item>' % (xml_escape(refs['ebay']['id']), xml))
                    errs = [e for e in _errors(root) if e[0] == 'Error']
                    if errs:
                        raise StoreError('eBay : ' + errs[0][1][:150])
                out['ebay']['changed'] = changed
                out['ebay']['not_set'] = unset
        except Exception as e:
            out['ebay_error'] = str(e)[:200]
    if refs.get('etsy'):
        try:
            jj = _etsy_get('/application/listings/%s' % refs['etsy']['id'])
            keys = ['item_length', 'item_width', 'item_height', 'item_dimensions_unit']
            out['etsy'] = {'before': {k: jj.get(k) for k in keys}}
            if apply_:
                unit = (jj.get('item_dimensions_unit') or 'cm')
                f = {'cm': 1.0, 'mm': 10.0, 'in': 1 / 2.54, 'inches': 1 / 2.54}.get(unit)
                if f is None:
                    unit, f = 'cm', 1.0
                body = {'item_dimensions_unit': unit}
                for key, k in (('item_width', 'w'), ('item_height', 'h'), ('item_length', 'l')):
                    if dims.get(k) is not None:
                        body[key] = round(float(dims[k]) * f, 2)
                h = _etsy_ctx()
                h['Content-Type'] = 'application/json'
                shop = refs['etsy'].get('shop') or _etsy_shop()
                r = requests.patch('https://openapi.etsy.com/v3/application/shops/%s/listings/%s' % (shop, refs['etsy']['id']),
                                   headers=h, json=body, timeout=40)
                if r.status_code not in (200, 201):
                    raise StoreError('Etsy %s : %s' % (r.status_code, r.text[:160]))
                out['etsy']['sent'] = body
        except Exception as e:
            out['etsy_error'] = str(e)[:200]
    return jsonify(out)



# --------------------------------------------------------------------------
# Caracteristiques eBay v2 : lecture avec IncludeItemSpecifics, remplacement des mesures (diametre/hauteur/largeur)
# --------------------------------------------------------------------------
def _ebay_specs_read2(item_id):
    root = _ebay_call('GetItem', '<ItemID>%s</ItemID><IncludeItemSpecifics>true</IncludeItemSpecifics><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(item_id))
    it = root.find('.//%sItem' % EBAY_NS)
    if it is None:
        raise StoreError('eBay : annonce illisible')
    out = []
    for nv in it.findall('.//%sItemSpecifics/%sNameValueList' % (EBAY_NS, EBAY_NS)):
        out.append([_t(nv, EBAY_NS + 'Name'), [(v.text or '') for v in nv.findall(EBAY_NS + 'Value')]])
    return out


@ls_bp.route('/ls/stock_specs2', methods=['POST'])
def ls_stock_specs2():
    """{refs:{ebay:{id}}, dims:{w,h en cm}, apply:bool} : hauteur -> Item Height, largeur/diametre -> Item Diameter
    (ou Item Width si pas de diametre). Une mesure numerique non fournie est retiree (valeur fausse)."""
    j = request.json or {}
    ref, dims, apply_ = (j.get('refs') or {}).get('ebay') or {}, j.get('dims') or {}, bool(j.get('apply'))
    out = {}
    try:
        specs = _ebay_specs_read2(ref['id'])
        out['before'] = [[n, v] for n, v in specs if re.search(r'height|width|length|diameter|depth|size|dimension', n or '', re.I)]
        out['n_specs'] = len(specs)
        if apply_:
            has_diam = any((n or '').strip().lower() in ('item diameter', 'diameter') for n, _v in specs)
            new, changed = [], []
            for name, vals in specs:
                k = (name or '').strip().lower()
                tgt = None
                if k in ('item height', 'height'):
                    tgt = 'h'
                elif k in ('item diameter', 'diameter'):
                    tgt = 'w'
                elif k in ('item width', 'width') and not has_diam:
                    tgt = 'w'
                if tgt:
                    old = vals[0] if vals else ''
                    if dims.get(tgt) is not None:
                        nv = ('%s cm' % dims[tgt]) if 'cm' in old.lower() else ('%.1f in' % (float(dims[tgt]) / 2.54))
                        changed.append('%s: %s -> %s' % (name, old, nv))
                        vals = [nv]
                    elif re.search(r'\d', old):
                        changed.append('%s: %s -> (retire)' % (name, old))
                        continue
                new.append([name, vals])
            if changed:
                xml = ''.join('<NameValueList><Name>%s</Name>%s</NameValueList>' %
                              (xml_escape(n), ''.join('<Value>%s</Value>' % xml_escape(v) for v in vs)) for n, vs in new)
                root = _ebay_call('ReviseFixedPriceItem', '<Item><ItemID>%s</ItemID><ItemSpecifics>%s</ItemSpecifics></Item>' % (xml_escape(ref['id']), xml))
                errs = [e for e in _errors(root) if e[0] == 'Error']
                if errs:
                    raise StoreError('eBay : ' + errs[0][1][:150])
            out['changed'] = changed
    except Exception as e:
        out['error'] = str(e)[:200]
    return jsonify(out)



# --------------------------------------------------------------------------
# Caracteristiques eBay v3 : Item Height <- hauteur ; Item Width / Length / Diameter <- largeur (pots ronds)
# --------------------------------------------------------------------------
@ls_bp.route('/ls/stock_specs3', methods=['POST'])
def ls_stock_specs3():
    j = request.json or {}
    ref, dims, apply_ = (j.get('refs') or {}).get('ebay') or {}, j.get('dims') or {}, bool(j.get('apply'))
    out = {}
    try:
        specs = _ebay_specs_read2(ref['id'])
        out['n_specs'] = len(specs)
        new, changed = [], []
        for name, vals in specs:
            k = (name or '').strip().lower()
            tgt = None
            if k in ('item height', 'height'):
                tgt = 'h'
            elif k in ('item width', 'width', 'item length', 'length', 'item diameter', 'diameter'):
                tgt = 'w'
            if tgt:
                old = vals[0] if vals else ''
                if dims.get(tgt) is not None:
                    nv = ('%s cm' % dims[tgt]) if 'cm' in old.lower() else ('%.1f in' % (float(dims[tgt]) / 2.54))
                    if nv != old:
                        changed.append('%s: %s -> %s' % (name, old, nv))
                    vals = [nv]
                elif re.search(r'\d', old):
                    changed.append('%s: %s -> (retire)' % (name, old))
                    continue
            new.append([name, vals])
        out['changed'] = changed
        if apply_ and changed:
            xml = ''.join('<NameValueList><Name>%s</Name>%s</NameValueList>' %
                          (xml_escape(n), ''.join('<Value>%s</Value>' % xml_escape(v) for v in vs)) for n, vs in new)
            root = _ebay_call('ReviseFixedPriceItem', '<Item><ItemID>%s</ItemID><ItemSpecifics>%s</ItemSpecifics></Item>' % (xml_escape(ref['id']), xml))
            errs = [e for e in _errors(root) if e[0] == 'Error']
            if errs:
                raise StoreError('eBay : ' + errs[0][1][:150])
            out['applied'] = True
    except Exception as e:
        out['error'] = str(e)[:200]
    return jsonify(out)



# --------------------------------------------------------------------------
# Caracteristiques eBay v4 : comme v3, mais une mesure inconnue devient 'Does not apply' (champ obligatoire)
# --------------------------------------------------------------------------
@ls_bp.route('/ls/stock_specs4', methods=['POST'])
def ls_stock_specs4():
    j = request.json or {}
    ref, dims, apply_ = (j.get('refs') or {}).get('ebay') or {}, j.get('dims') or {}, bool(j.get('apply'))
    out = {}
    try:
        specs = _ebay_specs_read2(ref['id'])
        new, changed = [], []
        for name, vals in specs:
            k = (name or '').strip().lower()
            tgt = None
            if k in ('item height', 'height'):
                tgt = 'h'
            elif k in ('item width', 'width', 'item length', 'length', 'item diameter', 'diameter'):
                tgt = 'w'
            if tgt:
                old = vals[0] if vals else ''
                if dims.get(tgt) is not None:
                    nv = ('%s cm' % dims[tgt]) if 'cm' in old.lower() else ('%.1f in' % (float(dims[tgt]) / 2.54))
                elif re.search(r'\d', old):
                    nv = 'Does not apply'
                else:
                    nv = old
                if nv != old:
                    changed.append('%s: %s -> %s' % (name, old, nv))
                vals = [nv]
            new.append([name, vals])
        out['changed'] = changed
        if apply_ and changed:
            xml = ''.join('<NameValueList><Name>%s</Name>%s</NameValueList>' %
                          (xml_escape(n), ''.join('<Value>%s</Value>' % xml_escape(v) for v in vs)) for n, vs in new)
            root = _ebay_call('ReviseFixedPriceItem', '<Item><ItemID>%s</ItemID><ItemSpecifics>%s</ItemSpecifics></Item>' % (xml_escape(ref['id']), xml))
            errs = [e for e in _errors(root) if e[0] == 'Error']
            if errs:
                raise StoreError('eBay : ' + errs[0][1][:150])
            out['applied'] = True
    except Exception as e:
        out['error'] = str(e)[:200]
    return jsonify(out)


# ===== PATCH prix : ne memoriser le prix de reference que si la repercussion a reussi =====
# Avant : quand la copie d'un prix etait sautee (lecture du stock impossible, plafond Etsy, plus de 15 changements),
# les nouveaux prix devenaient quand meme la reference et l'ecart entre plateformes devenait permanent.
def _price_align(it, e, ok_plats, out):  # noqa: F811
    """Un prix modifie directement sur une plateforme est repercute sur les autres (annonces simples uniquement)."""
    try:
        cur = {}
        for p, v in (e.get('price_by') or {}).items():
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if f > 0 and p in ok_plats and (e['p'].get(p) or {}).get('id'):
                cur[p] = f
        prev = it.get('pb') or {}
        keep_prev = False  # True : on garde l'ancienne reference pour reessayer a la prochaine synchro
        if len(cur) >= 2 and prev:
            changed = [p for p in cur if p in prev and abs(cur[p] - prev[p]) > 0.005]
            targets = {round(cur[p], 2) for p in changed}
            if len(targets) == 1:
                target = targets.pop()
                todo = [q for q in cur if abs(cur[q] - target) > 0.005]
                if todo:
                    if len(out) >= 15:
                        keep_prev = True  # trop de changements dans ce passage : la suite au prochain
                    else:
                        multi = False
                        unknown = False
                        failed = False
                        for q in cur:  # annonces a variantes : prix par variante, on ne touche a rien
                            sl = _stock_left(q, e['p'][q])
                            if sl is None:
                                unknown = True  # lecture impossible (erreur, plafond Etsy...) : on reessaiera
                            elif sl[0] > 1:
                                multi = True
                        if unknown:
                            keep_prev = True
                        elif not multi:
                            for q in todo:
                                try:
                                    res = _set_price(q, e['p'][q], target)
                                    cur[q] = target
                                    out.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': [],
                                                'did': 'prix repercute : %s (modifie sur %s)' % (res, '+'.join(changed))})
                                except Exception as ex:
                                    failed = True
                                    out.append({'title': it.get('title'), 'sku': it.get('sku'), 'gone_on': [],
                                                'error': 'prix %s : %s' % (q, str(ex)[:100])})
                            if failed:
                                return  # on garde l'ancien prix de reference : nouvel essai a la prochaine synchro
        if cur and not keep_prev:
            it['pb'] = {p: round(v, 2) for p, v in cur.items()}
    except Exception:
        pass



# --------------------------------------------------------------------------
# eBay OAuth utilisateur : remplace le jeton Auth'n'Auth des API Trading (fin le 30/06/2027)
#   GET /ls/ebay_oauth_start?ru=<RuName>  -> page d'autorisation eBay
#   GET /ls/ebay_oauth_callback           -> retour eBay : affiche le refresh token (a coller dans Render : EBAY_REFRESH_TOKEN)
#   GET /ls/ebay_oauth_status             -> test : lit les profils de livraison avec le jeton OAuth
# --------------------------------------------------------------------------
EBAY_OAUTH_SCOPES = ' '.join([
    'https://api.ebay.com/oauth/api_scope/sell.inventory',
    'https://api.ebay.com/oauth/api_scope/sell.account',
    'https://api.ebay.com/oauth/api_scope/sell.fulfillment',
])
EBAY_TOKEN_URL = 'https://api.ebay.com/identity/v1/oauth2/token'
_EBAY_OAUTH = {'refresh': '', 'access': '', 'exp': 0}


def _ebay_basic():
    c = _creds()
    return 'Basic ' + base64.b64encode(('%s:%s' % (c['app'], c['cert'])).encode()).decode()


def _ebay_user_token():
    """Jeton d'acces OAuth utilisateur, renouvele avec le refresh token (variable EBAY_REFRESH_TOKEN)."""
    now = time.time()
    if _EBAY_OAUTH['access'] and _EBAY_OAUTH['exp'] > now + 60:
        return _EBAY_OAUTH['access']
    rt = (os.environ.get('EBAY_REFRESH_TOKEN') or _EBAY_OAUTH['refresh'] or '').strip()
    if not rt:
        raise StoreError("eBay OAuth non connecte : ouvre /ls/ebay_oauth_start?ru=TON_RUNAME")
    r = requests.post(EBAY_TOKEN_URL,
                      headers={'Content-Type': 'application/x-www-form-urlencoded', 'Authorization': _ebay_basic()},
                      data={'grant_type': 'refresh_token', 'refresh_token': rt, 'scope': EBAY_OAUTH_SCOPES}, timeout=30)
    j = r.json() if r.content else {}
    if r.status_code != 200 or not j.get('access_token'):
        raise StoreError('eBay OAuth : %s %s' % (r.status_code, str(j.get('error_description') or j.get('error') or r.text)[:160]))
    _EBAY_OAUTH['access'] = j['access_token']
    _EBAY_OAUTH['exp'] = now + int(j.get('expires_in') or 7200)
    return _EBAY_OAUTH['access']


@ls_bp.route('/ls/ebay_oauth_start')
def ls_ebay_oauth_start():
    from urllib.parse import quote
    from flask import redirect
    ru = (os.environ.get('EBAY_RUNAME') or request.args.get('ru') or '').strip()
    app_id = _creds()['app']
    if not ru or not app_id:
        return 'RuName ou identifiant application manquant : ouvre /ls/ebay_oauth_start?ru=TON_RUNAME', 400
    url = ('https://auth.ebay.com/oauth2/authorize?client_id=%s&response_type=code&redirect_uri=%s&scope=%s&state=%s&prompt=login'
           % (quote(app_id, safe=''), quote(ru, safe=''), quote(EBAY_OAUTH_SCOPES, safe=''), quote(ru, safe='')))
    return redirect(url)


@ls_bp.route('/ls/ebay_oauth_callback')
def ls_ebay_oauth_callback():
    code = request.args.get('code', '')
    ru = (os.environ.get('EBAY_RUNAME') or request.args.get('state') or '').strip()
    if not code or not ru:
        return 'Autorisation refusee ou incomplete : ' + xml_escape(request.query_string.decode()[:200]), 400
    r = requests.post(EBAY_TOKEN_URL,
                      headers={'Content-Type': 'application/x-www-form-urlencoded', 'Authorization': _ebay_basic()},
                      data={'grant_type': 'authorization_code', 'code': code, 'redirect_uri': ru}, timeout=30)
    j = r.json() if r.content else {}
    if r.status_code != 200 or not j.get('refresh_token'):
        return 'Echec de l\'echange du code : ' + xml_escape(str(j or r.text)[:300]), 400
    _EBAY_OAUTH['refresh'] = j['refresh_token']
    _EBAY_OAUTH['access'] = j.get('access_token', '')
    _EBAY_OAUTH['exp'] = time.time() + int(j.get('expires_in') or 7200)
    days = int(int(j.get('refresh_token_expires_in') or 0) / 86400)
    page = ('<html><body style="font-family:sans-serif;max-width:720px;margin:30px auto">'
            '<h2>eBay OAuth connecte</h2>'
            '<p>Copie cette valeur dans Render &gt; Environment, variable <b>EBAY_REFRESH_TOKEN</b> (valable environ %d jours), puis enregistre.</p>'
            '<textarea readonly onclick="this.select()" style="width:100%%;height:140px">%s</textarea>'
            '<p>En attendant, la connexion fonctionne jusqu\'au prochain redemarrage du serveur.</p>'
            '<p><a href="/ls/ebay_oauth_status">Tester la connexion</a></p></body></html>') % (days, xml_escape(j['refresh_token']))
    return page


@ls_bp.route('/ls/ebay_oauth_status')
def ls_ebay_oauth_status():
    try:
        tk = _ebay_user_token()
        r = requests.get('https://api.ebay.com/sell/account/v1/fulfillment_policy', params={'marketplace_id': 'EBAY_US'},
                         headers={'Authorization': 'Bearer ' + tk}, timeout=30)
        j = r.json() if r.content else {}
        ok = r.status_code == 200
        return jsonify({'connected': ok, 'http': r.status_code,
                        'policies': [p.get('name') for p in (j.get('fulfillmentPolicies') or [])][:20],
                        'error': None if ok else str(j)[:300]})
    except Exception as e:
        return jsonify({'connected': False, 'error': str(e)[:300]})



# --------------------------------------------------------------------------
# Sonde LECTURE SEULE vers l'API Sell eBay (migration Trading -> REST), avec le jeton OAuth.
#   GET /ls/ebay_probe?p=/sell/inventory/v1/inventory_item&limit=5
# --------------------------------------------------------------------------
@ls_bp.route('/ls/ebay_probe')
def ls_ebay_probe():
    p = (request.args.get('p') or '').strip()
    if not p.startswith('/sell/') or '..' in p:
        return jsonify({'error': 'chemin refuse'}), 400
    try:
        tk = _ebay_user_token()
        params = {k: v for k, v in request.args.items() if k != 'p'}
        r = requests.get('https://api.ebay.com' + p, params=params,
                         headers={'Authorization': 'Bearer ' + tk, 'Accept': 'application/json',
                                  'Content-Language': 'en-US', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_US'}, timeout=30)
        try:
            j = r.json() if r.content else {}
        except Exception:
            j = {'raw': r.text[:500]}
        return jsonify({'http': r.status_code, 'data': j})
    except Exception as e:
        return jsonify({'error': str(e)[:300]}), 500



# --------------------------------------------------------------------------
# Migration Trading -> Inventory API (bulkMigrateListing), 5 annonces max par appel.
#   POST /ls/ebay_migrate   {"ids": ["123", ...], "confirm": "MIGRER"}
# --------------------------------------------------------------------------
@ls_bp.route('/ls/ebay_migrate', methods=['POST'])
def ls_ebay_migrate():
    d = request.json or {}
    ids = [str(i).strip() for i in (d.get('ids') or []) if str(i).strip().isdigit()]
    if d.get('confirm') != 'MIGRER' or not 1 <= len(ids) <= 5:
        return jsonify({'error': 'ids (1 a 5) et confirm=MIGRER requis'}), 400
    try:
        tk = _ebay_user_token()
        r = requests.post('https://api.ebay.com/sell/inventory/v1/bulk_migrate_listing',
                          json={'requests': [{'listingId': i} for i in ids]},
                          headers={'Authorization': 'Bearer ' + tk, 'Content-Type': 'application/json',
                                   'Accept': 'application/json', 'Content-Language': 'en-US'}, timeout=60)
        try:
            j = r.json() if r.content else {}
        except Exception:
            j = {'raw': r.text[:500]}
        return jsonify({'http': r.status_code, 'data': j})
    except Exception as e:
        return jsonify({'error': str(e)[:300]}), 500



# --------------------------------------------------------------------------
# Creation d'annonce via l'API REST Inventory (remplace AddFixedPriceItem, fin des API Trading le 30/06/2027).
# Repli automatique sur Trading si l'API Inventory refuse AVANT publication (variable EBAY_CREATE_ENGINE=trading
# pour forcer l'ancienne methode).
# --------------------------------------------------------------------------
_INV = 'https://api.ebay.com/sell/inventory/v1'
_COND_ENUM = {'1000': 'NEW', '1500': 'NEW_OTHER', '1750': 'NEW_WITH_DEFECTS', '2000': 'CERTIFIED_REFURBISHED',
              '2010': 'EXCELLENT_REFURBISHED', '2020': 'VERY_GOOD_REFURBISHED', '2030': 'GOOD_REFURBISHED',
              '2500': 'SELLER_REFURBISHED', '2750': 'LIKE_NEW', '3000': 'USED_EXCELLENT',
              '4000': 'USED_VERY_GOOD', '5000': 'USED_GOOD', '6000': 'USED_ACCEPTABLE',
              '7000': 'FOR_PARTS_OR_NOT_WORKING'}
_INV_LOC = {'key': ''}


class _InvFail(Exception):
    """Echec definitif de l'API Inventory avant publication : le repli Trading est sans risque de doublon."""


def _inv_req(method, path, body=None, params=None, tk=None):
    r = requests.request(method, _INV + path, params=params, json=body, timeout=60,
                         headers={'Authorization': 'Bearer ' + tk, 'Content-Type': 'application/json',
                                  'Accept': 'application/json', 'Content-Language': 'en-US'})
    try:
        j = r.json() if r.content else {}
    except Exception:
        j = {'raw': r.text[:300]}
    return r.status_code, j


def _inv_err(j):
    errs = (j or {}).get('errors') or []
    msg = ' ; '.join(str(e.get('longMessage') or e.get('message') or '')[:220] for e in errs[:3])
    return msg or str(j)[:220]


def _inv_location(tk):
    if _INV_LOC['key']:
        return _INV_LOC['key']
    key = os.environ.get('EBAY_LOCATION_KEY', '').strip()
    if not key:
        st, j = _inv_req('GET', '/location', tk=tk)
        locs = [l for l in (j.get('locations') or []) if l.get('merchantLocationStatus') == 'ENABLED']
        fr = [l for l in locs if ((l.get('location') or {}).get('address') or {}).get('country') == 'FR']
        fr.sort(key=lambda l: 0 if ((l.get('location') or {}).get('address') or {}).get('postalCode') else 1)
        pick = (fr or locs or [None])[0]
        if pick:
            key = pick.get('merchantLocationKey') or ''
    if not key:
        key = 'FR_26200'
        st, j = _inv_req('POST', '/location/' + key,
                         {'location': {'address': {'country': 'FR', 'postalCode': '26200'}},
                          'locationTypes': ['WAREHOUSE'], 'merchantLocationStatus': 'ENABLED', 'name': 'France'}, tk=tk)
        if st not in (200, 201, 204):
            raise _InvFail('lieu de stock : %s %s' % (st, _inv_err(j)))
    _INV_LOC['key'] = key
    return key


def _ebay_create_inventory(d, title, description, price, ship_id, pay_id, ret_id, category_id):
    from urllib.parse import quote as _q
    try:
        tk = _ebay_user_token()
    except StoreError as e:
        raise _InvFail(str(e))
    sku = str(d.get('sku') or '').strip()
    if not sku:
        raise _InvFail('SKU manquant')
    aspects = {}
    for k, v in (d.get('item_specifics') or {}).items():
        vals = [str(x).strip()[:65] for x in (v if isinstance(v, list) else [v]) if str(x or '').strip()]
        if k and vals:
            aspects[str(k)[:65]] = vals[:30]
    imgs = [u for u in (d.get('image_urls') or [])[:24] if u]
    product = {'title': title, 'description': description or title}
    if aspects:
        product['aspects'] = aspects
    if imgs:
        product['imageUrls'] = imgs
    item = {'product': product,
            'condition': _COND_ENUM.get(str(d.get('condition_id') or '3000'), 'USED_EXCELLENT'),
            'availability': {'shipToLocationAvailability': {'quantity': 1}}}
    skuq = _q(sku, safe='')
    st, j = _inv_req('PUT', '/inventory_item/' + skuq, item, tk=tk)
    if st not in (200, 204):
        raise _InvFail('inventory_item %s : %s' % (st, _inv_err(j)))
    try:
        offer = {'sku': sku, 'marketplaceId': 'EBAY_US', 'format': 'FIXED_PRICE', 'availableQuantity': 1,
                 'categoryId': str(category_id), 'listingDescription': description or title, 'listingDuration': 'GTC',
                 'pricingSummary': {'price': {'value': '%.2f' % price, 'currency': 'USD'}},
                 'listingPolicies': {'fulfillmentPolicyId': ship_id, 'paymentPolicyId': pay_id,
                                     'returnPolicyId': ret_id},
                 'merchantLocationKey': _inv_location(tk)}
        st, j = _inv_req('POST', '/offer', offer, tk=tk)
        offer_id = (j or {}).get('offerId') if st in (200, 201) else None
        if not offer_id:
            # offre deja existante pour ce SKU (essai precedent) : on la reprend
            st2, j2 = _inv_req('GET', '/offer', params={'sku': sku, 'marketplace_id': 'EBAY_US'}, tk=tk)
            ex = [o for o in (j2.get('offers') or []) if o.get('offerId')]
            if ex and ex[0].get('status') == 'PUBLISHED' and (ex[0].get('listing') or {}).get('listingId'):
                return {'success': True, 'item_id': str(ex[0]['listing']['listingId']), 'ack': 'Success',
                        'category_id': str(category_id), 'api': 'inventory', 'offer_id': ex[0]['offerId'],
                        'warnings': ['annonce deja publiee pour ce SKU']}
            if not ex:
                raise _InvFail('offer %s : %s' % (st, _inv_err(j)))
            offer_id = ex[0]['offerId']
            st, j = _inv_req('PUT', '/offer/' + offer_id, offer, tk=tk)
            if st not in (200, 204):
                raise _InvFail('offer update %s : %s' % (st, _inv_err(j)))
        try:
            st, j = _inv_req('POST', '/offer/%s/publish' % offer_id, tk=tk)
        except requests.exceptions.RequestException as e:
            # resultat inconnu (delai depasse...) : pas de repli, risque de doublon
            raise StoreError('publication eBay incertaine (%s) : verifie sur eBay avant de recommencer' % str(e)[:100])
        listing_id = (j or {}).get('listingId')
        if st != 200 or not listing_id:
            raise _InvFail('publish %s : %s' % (st, _inv_err(j)))
        res = {'success': True, 'item_id': str(listing_id), 'ack': 'Success', 'category_id': str(category_id),
               'api': 'inventory', 'offer_id': offer_id}
        warns = [str(w.get('message') or '')[:200] for w in ((j or {}).get('warnings') or [])][:3]
        if warns:
            res['warnings'] = warns
        return res
    except _InvFail:
        # nettoyage : rien n'est publie, on retire l'article Inventory pour laisser la voie libre au repli
        try:
            _inv_req('DELETE', '/inventory_item/' + skuq, tk=tk)
        except Exception:
            pass
        raise



# --------------------------------------------------------------------------
# Migration en masse des annonces Trading -> Inventory API (thread de fond, 1 annonce par appel).
#   POST /ls/ebay_migrate_all   {"ids": [...], "confirm": "MIGRER", "pause": 1.5}
#   GET  /ls/ebay_migrate_status
#   POST /ls/ebay_migrate_stop
# --------------------------------------------------------------------------
_MIG = {'running': False, 'stop': False, 'total': 0, 'done': 0, 'ok': 0, 'already': 0, 'failed': [],
        'started': 0.0, 'finished': 0.0, 'note': '', 'last': ''}


def _mig_batch(lids):
    tk = _ebay_user_token()
    r = requests.post('https://api.ebay.com/sell/inventory/v1/bulk_migrate_listing',
                      json={'requests': [{'listingId': i} for i in lids]}, timeout=120,
                      headers={'Authorization': 'Bearer ' + tk, 'Content-Type': 'application/json',
                               'Accept': 'application/json', 'Content-Language': 'en-US'})
    try:
        j = r.json() if r.content else {}
    except Exception:
        j = {}
    out = {}
    resp = j.get('responses') or []
    for x in resp:
        errs = x.get('errors') or []
        out[str(x.get('listingId'))] = (x.get('statusCode') or r.status_code,
                                        str((errs[0].get('message') if errs else '') or '')[:160],
                                        ((x.get('inventoryItems') or [{}])[0]).get('sku', ''))
    gerr = '' if resp else str((((j.get('errors') or [{}])[0]).get('message')) or '')[:160]
    return out, r.status_code, gerr


def _mig_worker(ids, pause):
    consec = 0
    try:
        for k in range(0, len(ids), 3):
            if _MIG['stop']:
                _MIG['note'] = 'arrete a la demande'
                break
            grp = ids[k:k + 3]
            todo = list(grp)
            res = {}
            for attempt in range(3):
                try:
                    out, http, gerr = _mig_batch(todo)
                except Exception as e:
                    out, http, gerr = {}, 0, 'exception %s' % str(e)[:100]
                for lid in todo:
                    res[lid] = out.get(lid) or (http or 0, gerr or 'pas de reponse', '')
                todo = [lid for lid in todo if res[lid][0] in (0, 429, 500, 502, 503)]
                if not todo:
                    break
                time.sleep(5 * (attempt + 1))
            limit = False
            for lid in grp:
                sc, msg, sku = res[lid]
                _MIG['last'] = '%s:%s' % (lid, sc)
                if sc == 200:
                    _MIG['ok'] += 1
                    consec = 0
                elif sc == 409 and 'already migrated' in msg.lower():
                    _MIG['already'] += 1
                    consec = 0
                else:
                    consec += 1
                    if len(_MIG['failed']) < 300:
                        _MIG['failed'].append([lid, sc, msg, sku])
                _MIG['done'] += 1
                if sc == 429 or 'limit' in msg.lower():
                    limit = True
            if limit:
                _MIG['note'] = 'limite eBay atteinte : arret'
                break
            if consec >= 8:
                _MIG['note'] = '8 echecs de suite : arret'
                break
            time.sleep(pause)
    except Exception as e:
        _MIG['note'] = 'erreur : %s' % str(e)[:150]
    finally:
        _MIG['running'] = False
        _MIG['finished'] = time.time()


@ls_bp.route('/ls/ebay_migrate_all', methods=['POST'])
def ls_ebay_migrate_all():
    d = request.json or {}
    ids = []
    for i in (d.get('ids') or []):
        i = str(i).strip()
        if i.isdigit() and i not in ids:
            ids.append(i)
    if d.get('confirm') != 'MIGRER' or not ids or len(ids) > 3000:
        return jsonify({'error': 'ids (1 a 3000) et confirm=MIGRER requis'}), 400
    if _MIG['running']:
        return jsonify({'error': 'migration deja en cours'}), 409
    try:
        pause = max(0.5, min(float(d.get('pause') or 1.5), 10))
    except Exception:
        pause = 1.5
    _MIG.update({'running': True, 'stop': False, 'total': len(ids), 'done': 0, 'ok': 0, 'already': 0,
                 'failed': [], 'started': time.time(), 'finished': 0.0, 'note': '', 'last': ''})
    threading.Thread(target=_mig_worker, args=(ids, pause), daemon=True).start()
    return jsonify({'started': True, 'total': len(ids)}), 202


@ls_bp.route('/ls/ebay_migrate_status')
def ls_ebay_migrate_status():
    m = dict(_MIG)
    m['failed_count'] = len(m['failed'])
    m['failed'] = m['failed'][-15:]
    m['now'] = time.time()
    return jsonify(m)


@ls_bp.route('/ls/ebay_migrate_stop', methods=['POST'])
def ls_ebay_migrate_stop():
    _MIG['stop'] = True
    return jsonify({'stopping': True})



@ls_bp.route('/ls/ping')
def ls_ping():
    # Route ultra-legere pour le cron de reveil (aucun appel externe, reponse immediate)
    return 'ok', 200, {'Cache-Control': 'no-store', 'Content-Type': 'text/plain'}



def _ebay_inv_revise(item_id, sku, title, html, aspects=None):
    """Titre / description d'une annonce migree vers l'API Inventory (la revision Trading est refusee pour ces annonces)."""
    from urllib.parse import quote as _q
    tk = _ebay_user_token()
    if not sku:
        root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(item_id))
        it = root.find('.//%sItem' % EBAY_NS)
        sku = _t(it, EBAY_NS + 'SKU') if it is not None else ''
    if not sku:
        return {'error': 'SKU eBay introuvable'}
    skuq = _q(sku, safe='')
    st, inv = _inv_req('GET', '/inventory_item/' + skuq, tk=tk)
    if st != 200:
        return {'error': ('inventory_item %s : %s' % (st, _inv_err(inv)))[:150]}
    prod = inv.get('product') or {}
    if title:
        prod['title'] = title[:80]
    if html:
        prod['description'] = html
    if aspects:
        pa = dict(prod.get('aspects') or {})
        for ak, av in aspects.items():
            pa[str(ak)[:65]] = [str(x)[:65] for x in (av if isinstance(av, list) else [av])]
        prod['aspects'] = pa
    # corps minimal : on ne renvoie que les champs modifiables (le poids 0 laisse par la migration est refuse par eBay)
    body = {k: v for k, v in inv.items() if k in ('condition', 'conditionDescription', 'packageWeightAndSize')}
    pw = body.get('packageWeightAndSize') or {}
    if not float((pw.get('weight') or {}).get('value') or 0) > 0:
        body.pop('packageWeightAndSize', None)
    qty = ((inv.get('availability') or {}).get('shipToLocationAvailability') or {}).get('quantity')
    if qty is not None:
        body['availability'] = {'shipToLocationAvailability': {'quantity': qty}}
    body['product'] = prod
    st, j = _inv_req('PUT', '/inventory_item/' + skuq, body, tk=tk)
    if st not in (200, 204):
        return {'error': ('inventory_item PUT %s : %s' % (st, _inv_err(j)))[:150]}
    if html:
        st, jo = _inv_req('GET', '/offer', params={'sku': sku, 'marketplace_id': 'EBAY_US'}, tk=tk)
        offs = [o for o in (jo.get('offers') or []) if o.get('offerId')]
        pub = [o for o in offs if str((o.get('listing') or {}).get('listingId') or '') == str(item_id)] or offs
        for o in pub[:1]:
            ob = {k: v for k, v in o.items() if k not in ('offerId', 'status', 'listing')}
            ob['listingDescription'] = html
            st, j = _inv_req('PUT', '/offer/' + o['offerId'], ob, tk=tk)
            if st not in (200, 204):
                return {'error': ('offer PUT %s : %s' % (st, _inv_err(j)))[:150]}
    return {'ok': True}



def _ebay_inv_end(item_id):
    """Termine une annonce migree vers l'API Inventory (EndFixedPriceItem est refuse pour ces annonces) : retrait de l'offre."""
    tk = _ebay_user_token()
    root = _ebay_call('GetItem', '<ItemID>%s</ItemID><DetailLevel>ReturnAll</DetailLevel>' % xml_escape(item_id))
    it = root.find('.//%sItem' % EBAY_NS)
    sku = _t(it, EBAY_NS + 'SKU') if it is not None else ''
    if not sku:
        raise StoreError('eBay : SKU introuvable')
    st, jo = _inv_req('GET', '/offer', params={'sku': sku, 'marketplace_id': 'EBAY_US'}, tk=tk)
    offs = [o for o in (jo.get('offers') or []) if o.get('offerId') and o.get('status') == 'PUBLISHED']
    pub = [o for o in offs if str((o.get('listing') or {}).get('listingId') or '') == str(item_id)] or offs
    if not pub:
        raise StoreError('eBay : aucune offre publiee pour ce SKU')
    st, j = _inv_req('POST', '/offer/%s/withdraw' % pub[0]['offerId'], tk=tk)
    if st not in (200, 204):
        raise StoreError(('eBay : retrait %s %s' % (st, _inv_err(j)))[:150])
    return 'eBay -> termine'
