import os, re, json, secrets, hmac, threading, time, base64, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify, session, Response
from werkzeug.security import generate_password_hash, check_password_hash
import pymongo
from pymongo import ReturnDocument

BASE = os.path.dirname(os.path.abspath(__file__))
SL_TZ = timezone(timedelta(hours=5, minutes=30))
STORE_NAME = 'Hasiya Top Up Store'

# ---- MongoDB. Set MONGODB_URI in the hosting environment (e.g. MongoDB Atlas).
MONGODB_URI = os.environ.get('MONGODB_URI', '').strip()
MONGODB_DB = os.environ.get('MONGODB_DB', 'hasiya').strip() or 'hasiya'
db = pymongo.MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)[MONGODB_DB] if MONGODB_URI else None

# ---- UcBot (ffapi.ucbot.net, Singapore shell). Secrets stay on the server, in environment variables.
UCBOT_BASE = os.environ.get('UCBOT_BASE', 'https://ffapi.ucbot.net').rstrip('/')
UCBOT_TOKEN = os.environ.get('UCBOT_TOKEN', '').strip()
UCBOT_SHELL_CODE = os.environ.get('UCBOT_SHELL_CODE', 'lksgshell').strip()
UCBOT_PLAYER_PATH = os.environ.get('UCBOT_PLAYER_PATH', '').strip()  # player lookup endpoint, set when known
SHELL_USERNAME = os.environ.get('SHELL_USERNAME', '').strip()
SHELL_PASSWORD = os.environ.get('SHELL_PASSWORD', '')
SHELL_AUTOCODE = os.environ.get('SHELL_AUTOCODE', '').strip()

ADMIN_USER = os.environ.get('ADMIN_USER', '').strip()
ADMIN_PASS = os.environ.get('ADMIN_PASS', '')

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                  PERMANENT_SESSION_LIFETIME=timedelta(days=7), MAX_CONTENT_LENGTH=30 * 1024 * 1024)

USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{3,20}$')
UID_RE = re.compile(r'^\d{6,15}$')
ACCOUNT_ROLES = ('seller',)                   # accounts are sellers; the admin is the other role
IMAGE_TYPES = ('image/png', 'image/jpeg', 'image/webp')
MAX_IMAGE_BYTES = 300 * 1024
CATEGORIES = [('membership', 'Memberships'), ('evo', 'EVO Wallet'),
              ('levelup', 'Level Up Pass'), ('topup', 'Top Up Event')]
CATEGORY_LABEL = dict(CATEGORIES)

# id, category, name, amount, default price (Rs), UcBot package code, sort
PRODUCTS = [
    ('ff-weekly-lite', 'membership', 'Weekly Lite Membership', '', 130, 'LITE', 1),
    ('ff-weekly', 'membership', 'Weekly Membership', '', 590, 'WEEKLY', 2),
    ('ff-monthly', 'membership', 'Monthly Membership', '', 2950, 'MONTHLY', 3),
    ('evo-3d', 'evo', 'EVO 3 Days', '', 0, '3D', 4),
    ('evo-7d', 'evo', 'EVO 7 Days', '', 0, '7D', 5),
    ('evo-30d', 'evo', 'EVO 30 Days', '', 0, '30D', 6),
    ('lvl6', 'levelup', 'Level Up 6', '', 0, 'lvl6', 7),
    ('lvl10', 'levelup', 'Level Up 10', '', 0, 'lvl10', 8),
    ('lvl15', 'levelup', 'Level Up 15', '', 0, 'lvl15', 9),
    ('lvl20', 'levelup', 'Level Up 20', '', 0, 'lvl20', 10),
    ('lvl25', 'levelup', 'Level Up 25', '', 0, 'lvl25', 11),
    ('lvl30', 'levelup', 'Level Up 30', '', 0, 'lvl30', 12),
    ('ff-d25', 'topup', 'Diamond × 25', '25', 100, '25', 13),
    ('ff-d100', 'topup', 'Diamond × 100', '100', 350, '100', 14),
    ('ff-d310', 'topup', 'Diamond × 310', '310', 1050, '310', 15),
    ('ff-d520', 'topup', 'Diamond × 520', '520', 1750, '520', 16),
    ('ff-d1060', 'topup', 'Diamond × 1060', '1060', 3400, '1060', 17),
    ('ff-d2180', 'topup', 'Diamond × 2180', '2180', 6800, '2180', 18),
    ('ff-d5600', 'topup', 'Diamond × 5600', '5600', 16800, '5600', 19),
    ('ff-d11500', 'topup', 'Diamond × 11500', '11500', 34000, '11500', 20),
]


# ---- database helpers --------------------------------------------------------
def require_db():
    if db is None:
        raise RuntimeError('MONGODB_URI is not set on the server.')
    return db


def init_db():
    """Adds any missing products. Prices, codes and photos the admin set are kept."""
    d = require_db()
    d.users.update_many({'role': 'customer'}, {'$set': {'role': 'seller'}})
    for pid, cat, name, amount, price, code, so in PRODUCTS:
        d.products.update_one({'_id': pid}, {
            '$set': {'category': cat, 'name': name, 'amount': amount, 'sort': so},
            '$setOnInsert': {'price': price, 'ucbot_code': code, 'enabled': 1, 'image_type': '', 'image_b64': ''},
        }, upsert=True)


def next_order_id():
    doc = require_db().counters.find_one_and_update({'_id': 'orders'}, {'$inc': {'seq': 1}},
                                                    upsert=True, return_document=ReturnDocument.AFTER)
    return int(doc['seq'])


def now():
    return datetime.now(SL_TZ).strftime('%Y-%m-%d %H:%M:%S')


def fail(msg, code=400, **extra):
    return jsonify(error=msg, **extra), code


def get_setting(key, default=''):
    doc = require_db().settings.find_one({'_id': key})
    return doc['value'] if doc else default


def set_setting(key, value):
    require_db().settings.update_one({'_id': key}, {'$set': {'value': value}}, upsert=True)


def get_balance(username):
    doc = require_db().users.find_one({'_id': username})
    return int(doc['balance']) if doc else 0


def ensure_admin_wallet():
    """The admin's login comes from the environment, but the admin also has a wallet to buy with."""
    if ADMIN_USER and require_db().users.find_one({'_id': ADMIN_USER}) is None:
        require_db().users.insert_one({'_id': ADMIN_USER, 'password_hash': '', 'role': 'admin',
                                       'balance': 0, 'created': now()})


BUYER_ROLES = ('seller', 'admin')


def current_account():
    """(role, username, balance). role is None when nobody is logged in."""
    if session.get('role') == 'admin':
        ensure_admin_wallet()
        return 'admin', ADMIN_USER, get_balance(ADMIN_USER)
    user = session.get('user')
    if not user:
        return None, None, None
    doc = require_db().users.find_one({'_id': user})
    if not doc:
        session.clear()
        return None, None, None
    return doc['role'], user, int(doc['balance'])


def admin_only():
    return session.get('role') == 'admin'


@app.errorhandler(pymongo.errors.PyMongoError)
def db_down(exc):
    app.logger.error('database error: %s', exc)
    return fail('The database is not reachable right now. Try again in a moment.', 503)


@app.errorhandler(RuntimeError)
def runtime_problem(exc):
    return fail(str(exc), 503)


# ---- UcBot top-up ------------------------------------------------------------
def _json_or_none(raw):
    try:
        return json.loads(raw.decode('utf-8', 'replace'))
    except (ValueError, AttributeError):
        return None


HTTP_MESSAGES = {
    401: 'The top-up service rejected the API token. Ask the admin.',
    402: 'Top-up credits are used up or the token expired. Ask the admin.',
    403: 'The top-up service blocked this server. Ask the admin.',
    429: 'Too many top-ups at once. Wait a minute and try again.',
    500: 'The top-up service had an internal error. You were not charged.',
}


def ucbot_topup(orderid, uid, package):
    """POST /topup-sync to ffapi.ucbot.net. Returns the decoded response body."""
    if not (UCBOT_TOKEN and SHELL_USERNAME and SHELL_PASSWORD and SHELL_AUTOCODE):
        raise RuntimeError('The top-up service is not set up yet. Ask the admin.')
    body = json.dumps({
        'orderid': str(orderid), 'playerid': uid, 'code': UCBOT_SHELL_CODE, 'package': str(package),
        'username': SHELL_USERNAME, 'password': SHELL_PASSWORD, 'autocode': SHELL_AUTOCODE,
    }).encode('utf-8')
    req = urllib.request.Request(UCBOT_BASE + '/topup-sync', data=body, method='POST', headers={
        'Authorization': UCBOT_TOKEN, 'Content-Type': 'application/json',
        'Accept': 'application/json', 'User-Agent': 'HasiyaStore/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read(256 * 1024)
    except urllib.error.HTTPError as exc:
        data = _json_or_none(exc.read(64 * 1024)) or {}
        raise RuntimeError(HTTP_MESSAGES.get(exc.code) or str(data.get('error') or 'The top-up was declined.'))
    except Exception:
        raise RuntimeError('The top-up service is unreachable right now.')
    data = _json_or_none(raw)
    if not isinstance(data, dict):
        raise RuntimeError('The top-up service sent an unexpected answer.')
    return data


# ---- invoices ----------------------------------------------------------------
def invoice_number(oid):
    return f'HST-{int(oid):06d}'


def invoice_view(o):
    """The one invoice format: used on screen, in the API, and in the Discord PDF."""
    try:
        trx_detail = json.loads(o.get('detail') or '{}')
    except ValueError:
        trx_detail = {}
    return {
        'order_id': o['_id'],
        'invoice_no': o.get('invoice_no', invoice_number(o['_id'])),
        'date': o.get('created', ''),
        'status': o.get('status', ''),
        'reason': o.get('reason', ''),
        'customer': o.get('username', ''),  # the seller account
        'player_id': o.get('uid', ''),
        'player_name': o.get('player_name') or '-',
        'top_up': CATEGORY_LABEL.get(o.get('category', ''), ''),
        'product_name': o.get('product_name', ''),
        'amount': o.get('product_amount') or '-',
        'price': int(o.get('price') or 0),
        'total': int(o.get('price') or 0),
        'payment_method': 'Wallet balance',
        'transaction_id': o.get('trx_id') or str(trx_detail.get('trx_id') or '-'),
        'wallet_balance_after': o.get('balance_after'),
    }


def invoice_pdf_lines(v):
    status = v['status'].upper() + (f" ({v['reason'][:80]})" if v['reason'] else '')
    balance = v['wallet_balance_after']
    return [
        f'{STORE_NAME} - INVOICE',
        f"Invoice no.: {v['invoice_no']}",
        f"Order ID: {v['order_id']}",
        f"Date: {v['date']}",
        f'Status: {status}',
        f"Seller account: {v['customer']}",
        f"Player ID: {v['player_id']}",
        f"Player name: {v['player_name']}",
        f"Top up: {v['top_up']}",
        f"Product: {v['product_name']}",
        f"Amount: {v['amount']}",
        f"Price: Rs. {v['price']:,}",
        f"Total: Rs. {v['total']:,}",
        f"Payment method: {v['payment_method']}",
        f"Transaction ID: {v['transaction_id']}",
        f"Wallet balance after: Rs. {int(balance or 0):,}",
    ]


def make_pdf(lines):
    """A one-page PDF with plain text lines. No extra packages needed."""
    def esc(t):
        t = str(t).encode('latin-1', 'replace').decode('latin-1')
        return t.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    ops = []
    y = 790
    for i, line in enumerate(lines):
        size, font = (18, 'F2') if i == 0 else (11, 'F1')
        ops.append(f'BT /{font} {size} Tf 50 {y} Td ({esc(line)}) Tj ET')
        y -= 26 if i == 0 else 17
    content = '\n'.join(ops).encode('latin-1')
    objs = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>',
    ]
    out = b'%PDF-1.4\n'
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode()
    for off in offsets:
        out += f'{off:010d} 00000 n \n'.encode()
    out += f'trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()
    return out


# ---- Discord: the only notification channel ----------------------------------
DISCORD_RE = re.compile(r'^https://(?:(?:ptb|canary)\.)?(?:discord|discordapp)\.com/api(?:/v\d+)?/webhooks/\d+/[\w-]+/?$')


def discord_post(url, payload, pdf=None, filename=None, attempts=3):
    """Posts a Discord message. With pdf, the file is attached as files[0]."""
    last = ''
    for i in range(attempts):
        if pdf is None:
            body = json.dumps(payload).encode('utf-8')
            ctype = 'application/json'
        else:
            boundary = secrets.token_hex(16)
            body = (f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
                    f'Content-Type: application/json\r\n\r\n').encode() + json.dumps(payload).encode('utf-8')
            body += (f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'
                     f'Content-Type: application/pdf\r\n\r\n').encode() + pdf + f'\r\n--{boundary}--\r\n'.encode()
            ctype = f'multipart/form-data; boundary={boundary}'
        req = urllib.request.Request(url, data=body, method='POST', headers={
            'Content-Type': ctype, 'User-Agent': 'HasiyaStore/1.0'})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, ''
        except urllib.error.HTTPError as exc:
            last = f'HTTP {exc.code}'
        except Exception as exc:
            last = str(exc)[:200]
        time.sleep(2 ** i)
    return 0, last


def notify(title, fields, color=0x8B5CF6, pdf=None, filename=None):
    """One Discord message. Runs in the background so the store never waits on Discord."""
    url = get_setting('discord_invoice_url')
    if not url:
        return
    embed = {
        'title': str(title)[:250], 'color': color, 'timestamp': datetime.now(timezone.utc).isoformat(),
        'fields': [{'name': str(k)[:250], 'value': str(v if v not in (None, '') else '-')[:1000], 'inline': True}
                   for k, v in fields][:25],
        'footer': {'text': STORE_NAME},
    }

    def run():
        status, err = discord_post(url, {'embeds': [embed]}, pdf, filename)
        if not 200 <= status < 300:
            app.logger.warning('discord notify failed (%s): %s', title, err or status)
    threading.Thread(target=run, daemon=True).start()


def notify_topup_done(v):
    pdf = make_pdf(invoice_pdf_lines(v))
    notify('✅ Top-up completed', [
        ('Invoice', v['invoice_no']), ('Seller', v['customer']), ('Player ID', v['player_id']),
        ('Player name', v['player_name']), ('Top up', v['top_up']), ('Product', v['product_name']),
        ('Amount', v['amount']), ('Price', f"Rs. {v['price']:,}"), ('Total', f"Rs. {v['total']:,}"),
        ('Transaction ID', v['transaction_id']), ('Wallet after', f"Rs. {int(v['wallet_balance_after'] or 0):,}"),
        ('Status', v['status'].upper()),
    ], color=0x22C55E, pdf=pdf, filename=v['invoice_no'] + '.pdf')


def notify_refund(v):
    notify('↩️ Top-up refunded', [
        ('Invoice', v['invoice_no']), ('Seller', v['customer']), ('Player ID', v['player_id']),
        ('Product', v['product_name']), ('Total', f"Rs. {v['total']:,}"), ('Reason', v['reason'] or '-'),
        ('Wallet after', f"Rs. {int(v['wallet_balance_after'] or 0):,}"),
    ], color=0xFF3B5C)


def send_invoice(o):
    """Called after a completed top-up: the same invoice as on screen, sent to Discord."""
    notify_topup_done(invoice_view(o))


# ---- UcBot player lookup (optional until UCBOT_PLAYER_PATH is set) ----------------
def _first_str(d, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ''


def ucbot_player(uid):
    """Player name, level and Level Up Pass status from the API.
    Returns None when the lookup is not connected. Raises RuntimeError on API errors."""
    if not UCBOT_PLAYER_PATH:
        return None
    if not UCBOT_TOKEN:
        raise RuntimeError('UCBOT_TOKEN is not set on the server.')
    sep = '&' if '?' in UCBOT_PLAYER_PATH else '?'
    url = UCBOT_BASE + UCBOT_PLAYER_PATH + sep + urllib.parse.urlencode({'server': 'sg', 'uid': uid})
    req = urllib.request.Request(url, headers={'Authorization': UCBOT_TOKEN, 'Accept': 'application/json',
                                               'User-Agent': 'HasiyaStore/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(64 * 1024)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(HTTP_MESSAGES.get(exc.code) or 'The player lookup failed.')
    except Exception:
        raise RuntimeError('The top-up service is unreachable right now.')
    data = _json_or_none(raw)
    if not isinstance(data, dict):
        raise RuntimeError('The top-up service sent an unexpected answer.')
    d = data.get('data') if isinstance(data.get('data'), dict) else data
    has_pass = None
    for k in ('has_level_pass', 'level_pass', 'levelup_pass'):
        if k in d:
            has_pass = bool(d[k])
            break
    level = d.get('level')
    in_game = None
    for k in ('in_game', 'is_online', 'online'):
        if k in d:
            in_game = bool(d[k])
            break
    return {'name': _first_str(d, ('nickname', 'name', 'username', 'player_name')),
            'level': level if level not in (None, '') else None, 'has_level_pass': has_pass,
            'in_game': in_game}


def maintenance_on():
    return get_setting('maintenance') == '1'


# ---- public store ------------------------------------------------------------
@app.route('/')
def index():
    return Response(INDEX_HTML, mimetype='text/html')


@app.route('/api/products')
def products():
    rows = require_db().products.find({'enabled': 1}).sort('sort', 1)
    out = []
    for d in rows:
        item = {'id': d['_id'], 'category': d['category'], 'name': d['name'], 'amount': d['amount'],
                'price': int(d['price']), 'enabled': d['enabled'],
                'buyable': int(d['price']) > 0 and bool(d['ucbot_code']),
                'image': f"/api/product-image/{d['_id']}" if d.get('image_b64') else ''}
        out.append(item)
    return jsonify(categories=[{'key': k, 'title': t} for k, t in CATEGORIES], products=out)


@app.route('/api/product-image/<pid>')
def product_image(pid):
    d = require_db().products.find_one({'_id': pid}, {'image_type': 1, 'image_b64': 1})
    if not d or not d.get('image_b64'):
        return fail('No picture for this product.', 404)
    return Response(base64.b64decode(d['image_b64']), mimetype=d.get('image_type') or 'image/png',
                    headers={'Cache-Control': 'public, max-age=300'})


def product_access(info):
    """Which products this player can buy: yes / no / unknown, based on the player lookup."""
    out = []
    for d in require_db().products.find({'enabled': 1}).sort('sort', 1):
        ready = int(d['price']) > 0 and bool(d['ucbot_code'])
        if not ready:
            access = 'na'
        elif d['category'] != 'levelup':
            access = 'yes'
        elif info is None or info.get('has_level_pass') is None:
            access = 'unknown'
        else:
            access = 'yes' if info['has_level_pass'] else 'no'
        out.append({'id': d['_id'], 'name': d['name'], 'category': d['category'],
                    'category_title': CATEGORY_LABEL.get(d['category'], ''), 'price': int(d['price']),
                    'access': access})
    return out


@app.route('/api/status')
def public_status():
    return jsonify(maintenance=maintenance_on(), store=STORE_NAME)


@app.route('/api/player-check', methods=['POST'])
def player_check():
    uid = re.sub(r'\s', '', str((request.get_json(silent=True) or {}).get('uid', '')))
    if not UID_RE.match(uid):
        return fail('Enter a valid Free Fire ID (6 to 15 digits).')
    try:
        info = ucbot_player(uid)
    except RuntimeError as exc:
        return fail(str(exc), 502)
    if info is None:
        return jsonify(ok=True, uid=uid, name='', valid=None, in_game=None,
                       message='The ID format is correct. Name and status need the player lookup, which is not connected yet.')
    return jsonify(ok=True, uid=uid, name=info.get('name', ''), valid=bool(info.get('name')),
                   in_game=info.get('in_game'), message='')


# ---- login, logout, me -------------------------------------------------------
@app.route('/api/login', methods=['POST'])
def login():
    body = request.get_json(silent=True) or {}
    username = str(body.get('username', '')).strip()
    password = str(body.get('password', ''))
    if ADMIN_USER and ADMIN_PASS and username == ADMIN_USER and hmac.compare_digest(password, ADMIN_PASS):
        session.clear()
        session.permanent = True
        session['role'] = 'admin'
        return jsonify(role='admin', username=ADMIN_USER)
    doc = require_db().users.find_one({'_id': username})
    if not doc or not check_password_hash(doc['password_hash'], password):
        return fail('Wrong username or password.', 401)
    session.clear()
    session.permanent = True
    session['user'] = username
    return jsonify(role=doc['role'], username=username, balance=int(doc['balance']))


@app.route('/api/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify(ok=True)


@app.route('/api/me')
def me():
    role, name, bal = current_account()
    if role is None:
        return jsonify(role=None)
    return jsonify(role=role, username=name, balance=bal)


# ---- buying: checkout, pay from wallet, invoice ------------------------------
@app.route('/api/buy', methods=['POST'])
def buy():
    role, user, _ = current_account()
    if role not in BUYER_ROLES:
        return fail('Please log in first.', 401)
    if maintenance_on():
        return fail('The store is under maintenance. Try again later.', 503)
    body = request.get_json(silent=True) or {}
    uid = re.sub(r'\s', '', str(body.get('uid', '')))
    if not UID_RE.match(uid):
        return fail('Check a valid Free Fire ID first.')
    d = require_db()
    p = d.products.find_one({'_id': str(body.get('product_id', ''))})
    if not p or not p.get('enabled'):
        return fail('Product not found.', 404)
    price = int(p['price'])
    if price <= 0:
        return fail('This item is not priced yet.')
    if not p['ucbot_code']:
        return fail('This item is not linked to the top-up service yet.')
    if p['category'] == 'levelup':
        try:
            info = ucbot_player(uid)
        except RuntimeError as exc:
            return fail(str(exc), 502)
        has_pass = (info or {}).get('has_level_pass')
        if has_pass is False:
            return fail('This player does not have the Level Up Pass.')
        if has_pass is None and body.get('pass_confirmed') is not True:
            return fail('Confirm that this player has the Level Up Pass before buying a level.')

    # Take the money first. The conditional update stops two purchases from overspending the wallet.
    debit = d.users.update_one({'_id': user, 'balance': {'$gte': price}}, {'$inc': {'balance': -price}})
    if debit.matched_count == 0:
        return fail('Not enough wallet balance.')
    oid = next_order_id()
    d.orders.insert_one({
        '_id': oid, 'invoice_no': invoice_number(oid), 'username': user, 'uid': uid, 'player_name': '',
        'product_id': p['_id'], 'product_name': p['name'], 'product_amount': p.get('amount', ''),
        'category': p['category'], 'price': price, 'status': 'pending', 'reason': '', 'trx_id': '',
        'detail': '', 'balance_after': None, 'created': now(),
    })
    try:
        data = ucbot_topup(f"{invoice_number(oid)}-{secrets.token_hex(3)}", uid, p['ucbot_code'])
        if str(data.get('status', '')).lower() != 'success':
            raise RuntimeError(str(data.get('error') or 'The top-up was declined.'))
    except RuntimeError as exc:
        d.users.update_one({'_id': user}, {'$inc': {'balance': price}})
        d.orders.update_one({'_id': oid}, {'$set': {'status': 'refunded', 'reason': str(exc)[:300],
                                                    'balance_after': get_balance(user)}})
        order = d.orders.find_one({'_id': oid})
        notify_refund(invoice_view(order))
        return fail(f'Top-up failed: {exc} Your wallet was refunded.', 502,
                    invoice=invoice_view(order), balance=get_balance(user))

    bal = get_balance(user)
    d.orders.update_one({'_id': oid}, {'$set': {
        'status': 'completed', 'player_name': str(data.get('nickname') or '')[:60],
        'trx_id': str(data.get('trx_id') or ''), 'detail': json.dumps(data, ensure_ascii=False)[:2000],
        'balance_after': bal}})
    order = d.orders.find_one({'_id': oid})
    send_invoice(order)
    return jsonify(ok=True, message='Product purchased. Top-up is done.', balance=bal,
                   invoice=invoice_view(order))


def _own_order(oid, user, admin=False):
    o = require_db().orders.find_one({'_id': oid})
    if not o or (not admin and o['username'] != user):
        return None
    return o


@app.route('/api/orders')
def orders():
    role, user, _ = current_account()
    if role not in BUYER_ROLES:
        return jsonify(orders=[])
    rows = require_db().orders.find({'username': user}).sort('_id', -1).limit(50)
    return jsonify(orders=[invoice_view(o) for o in rows])


@app.route('/api/orders/<int:oid>/invoice.pdf')
def order_invoice_pdf(oid):
    role, user, _ = current_account()
    if role is None:
        return fail('Please log in first.', 401)
    o = _own_order(oid, user, admin=(role == 'admin'))
    if not o:
        return fail('Invoice not found.', 404)
    pdf = make_pdf(invoice_pdf_lines(invoice_view(o)))
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'attachment; filename={invoice_number(oid)}.pdf'})


@app.route('/api/orders/<int:oid>')
def order_invoice(oid):
    role, user, _ = current_account()
    if role is None:
        return fail('Please log in first.', 401)
    o = _own_order(oid, user, admin=(role == 'admin'))
    if not o:
        return fail('Invoice not found.', 404)
    return jsonify(invoice=invoice_view(o))


# ---- admin: accounts, wallets, products --------------------------------------
@app.route('/api/admin/data')
def admin_data():
    if not admin_only():
        return fail('Admin only.', 403)
    d = require_db()
    users = [{'username': u['_id'], 'role': u['role'], 'balance': int(u['balance']), 'created': u['created']}
             for u in d.users.find().sort('created', -1) if u['role'] != 'admin']
    prods = []
    for p in d.products.find().sort('sort', 1):
        prods.append({'id': p['_id'], 'category': p['category'], 'name': p['name'], 'amount': p['amount'],
                      'price': int(p['price']), 'ucbot_code': p['ucbot_code'], 'enabled': p['enabled'],
                      'has_image': bool(p.get('image_b64'))})
    orders_ = [invoice_view(o) for o in d.orders.find().sort('_id', -1).limit(100)]
    return jsonify(users=users, products=prods, orders=orders_)


@app.route('/api/admin/users', methods=['POST'])
def admin_create_user():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    username = str(body.get('username', '')).strip()
    password = str(body.get('password', ''))
    if not username or len(username) > 60:
        return fail('Enter a username (1 to 60 characters).')
    if not password:
        return fail('Enter a password.')
    if ADMIN_USER and username == ADMIN_USER:
        return fail('This username is not available.')
    if require_db().users.find_one({'_id': username}):
        return fail('This username is already taken.')
    require_db().users.insert_one({'_id': username, 'password_hash': generate_password_hash(password),
                                   'role': 'seller', 'balance': 0, 'created': now()})
    notify('👤 Seller account created', [('Username', username), ('Role', 'seller')], color=0x3B82F6)
    return jsonify(ok=True)


@app.route('/api/admin/role', methods=['POST'])
def admin_role():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    role = str(body.get('role', ''))
    username = str(body.get('username', ''))
    if role not in ACCOUNT_ROLES:
        return fail('Accounts are sellers. Only the seller role is available.')
    res = require_db().users.update_one({'_id': username}, {'$set': {'role': role}})
    if res.matched_count == 0:
        return fail('User not found.', 404)
    notify('🔁 Role changed', [('Username', username), ('New role', role)], color=0x3B82F6)
    return jsonify(ok=True)


@app.route('/api/admin/balance', methods=['POST'])
def admin_balance():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    try:
        amount = int(body.get('amount', 0))
    except (TypeError, ValueError):
        return fail('Amount must be a whole number.')
    username = str(body.get('username', ''))
    if username == ADMIN_USER:
        ensure_admin_wallet()
    doc = require_db().users.find_one({'_id': username})
    if not doc:
        return fail('User not found.', 404)
    new_balance = max(0, int(doc['balance']) + amount)
    require_db().users.update_one({'_id': username}, {'$set': {'balance': new_balance}})
    notify('💰 Wallet changed', [('Username', username), ('Change', f'{amount:+,}'),
                                 ('New balance', f'Rs. {new_balance:,}')], color=0x8B5CF6)
    return jsonify(ok=True, balance=new_balance)


@app.route('/api/admin/product', methods=['POST'])
def admin_product():
    if not admin_only():
        return fail('Admin only.', 403)
    body = request.get_json(silent=True) or {}
    pid = str(body.get('id', ''))
    d = require_db()
    p = d.products.find_one({'_id': pid})
    if not p:
        return fail('Product not found.', 404)
    try:
        price = max(0, int(body.get('price', p['price'])))
    except (TypeError, ValueError):
        return fail('Price must be a whole number.')
    enabled = 1 if body.get('enabled', p['enabled']) in (True, 1, '1') else 0
    code = str(body.get('ucbot_code', p['ucbot_code'])).strip()[:80]
    d.products.update_one({'_id': pid}, {'$set': {'price': price, 'enabled': enabled, 'ucbot_code': code}})
    notify('🏷 Product updated', [('Product', p['name']), ('Price', f'Rs. {price:,}'),
                                  ('UcBot code', code), ('On', 'yes' if enabled else 'no')], color=0x8B5CF6)
    return jsonify(ok=True)


@app.route('/api/admin/product-image', methods=['POST'])
def admin_product_image():
    if not admin_only():
        return fail('Admin only.', 403)
    f = request.files.get('file')
    pid = request.form.get('id', '')
    if not f:
        return fail('Choose a picture first.')
    if f.mimetype not in IMAGE_TYPES:
        return fail('Use a PNG, JPEG or WebP picture.')
    data = f.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return fail('The picture must be 300 KB or smaller.')
    res = require_db().products.update_one({'_id': pid}, {'$set': {
        'image_type': f.mimetype, 'image_b64': base64.b64encode(data).decode('ascii')}})
    if res.matched_count == 0:
        return fail('Product not found.', 404)
    return jsonify(ok=True)


def ucbot_status_data():
    """Reads the UcBot account and credit status (GET /status/{token}). Raises RuntimeError on failure."""
    if not UCBOT_TOKEN:
        raise RuntimeError('UCBOT_TOKEN is not set on the server.')
    req = urllib.request.Request(UCBOT_BASE + '/status/' + urllib.parse.quote(UCBOT_TOKEN, safe=''),
                                 headers={'Accept': 'application/json', 'User-Agent': 'HasiyaStore/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read(64 * 1024)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(HTTP_MESSAGES.get(exc.code) or 'Could not read the API status.')
    except Exception:
        raise RuntimeError('The top-up service is unreachable right now.')
    data = _json_or_none(raw)
    if not isinstance(data, dict) or data.get('status') != 'success':
        raise RuntimeError(str((data or {}).get('error') or 'Unexpected answer from the top-up service.'))
    d = data.get('data') or {}
    c = d.get('credits') or {}
    return {
        'name': str(d.get('name', '')), 'account_status': str(d.get('account_status', '')),
        'expiry_date': str(d.get('expiry_date', '')), 'is_expired': bool(d.get('is_expired')),
        'max_limit': int(c.get('max_limit') or 0), 'limit_left': int(c.get('limit_left') or 0),
        'used_this_month': int(c.get('used_this_month') or 0), 'checked_at': now(),
    }


@app.route('/api/admin/ucbot-status')
def admin_ucbot_status():
    if not admin_only():
        return fail('Admin only.', 403)
    try:
        return jsonify(ucbot_status_data())
    except RuntimeError as exc:
        return fail(str(exc), 502)


@app.route('/api/admin/stats')
def admin_stats():
    """Store totals for the Status menu, plus the UcBot account status."""
    if not admin_only():
        return fail('Admin only.', 403)
    d = require_db()
    done = list(d.orders.find({'status': 'completed'}))
    today = datetime.now(SL_TZ).strftime('%Y-%m-%d')
    by_cat = {}
    for o in done:
        label = CATEGORY_LABEL.get(o.get('category', ''), o.get('category', ''))
        by_cat[label] = by_cat.get(label, 0) + 1
    store = {
        'completed': len(done),
        'completed_today': sum(1 for o in done if str(o.get('created', '')).startswith(today)),
        'refunded': d.orders.count_documents({'status': 'refunded'}),
        'pending': d.orders.count_documents({'status': 'pending'}),
        'sales_total': sum(int(o.get('price') or 0) for o in done),
        'sales_today': sum(int(o.get('price') or 0) for o in done if str(o.get('created', '')).startswith(today)),
        'by_category': by_cat,
        'sellers': d.users.count_documents({'role': 'seller'}),
    }
    try:
        ucbot = ucbot_status_data()
    except RuntimeError as exc:
        ucbot = {'error': str(exc)}
    return jsonify(store=store, ucbot=ucbot, checked_at=now())


@app.route('/api/admin/test-api', methods=['POST'])
def admin_test_api():
    """Checks the Discord link, sends a test message, and checks the UcBot token and player lookup."""
    if not admin_only():
        return fail('Admin only.', 403)
    checks = []

    def add(name, ok, detail):
        checks.append({'name': name, 'ok': bool(ok), 'detail': detail})

    durl = get_setting('discord_invoice_url')
    if not durl:
        add('Discord link', False, 'No link saved.')
    else:
        try:
            req = urllib.request.Request(durl.rstrip('/'), headers={'User-Agent': 'HasiyaStore/1.0'})
            with urllib.request.urlopen(req, timeout=10) as r:
                info = _json_or_none(r.read(64 * 1024)) or {}
            add('Discord link', True, f"Channel found: {info.get('name') or 'unnamed'}")
        except urllib.error.HTTPError as exc:
            add('Discord link', False, f'Discord says HTTP {exc.code}. Check the link.')
        except Exception:
            add('Discord link', False, 'Could not reach Discord.')
        pdf = make_pdf(['Hasiya Top Up Store - TEST', 'Sent from the admin panel test.', f'Sent: {now()}'])
        payload = {'embeds': [{'title': '🧪 Test message', 'description': 'Sent from the admin panel test.',
                               'color': 0x8B5CF6, 'timestamp': datetime.now(timezone.utc).isoformat(),
                               'footer': {'text': STORE_NAME}}]}
        status, err = discord_post(durl, payload, pdf, 'test-invoice.pdf', attempts=1)
        add('Discord message', 200 <= status < 300,
            'Received by Discord. Check the channel.' if status else f'Not received: {err}')

    try:
        u = ucbot_status_data()
        add('UcBot token', True, f"Account {u['name'] or '-'} · {u['limit_left']} credits left")
    except RuntimeError as exc:
        add('UcBot token', False, str(exc))

    add('Player lookup', bool(UCBOT_PLAYER_PATH),
        'Lookup path is set. Try a real ID in the ID check.' if UCBOT_PLAYER_PATH
        else 'Not connected. Set UCBOT_PLAYER_PATH on the server.')
    return jsonify(checks=checks, ok=all(c['ok'] for c in checks), checked_at=now())


@app.route('/api/admin/maintenance', methods=['GET', 'POST'])
def admin_maintenance():
    if not admin_only():
        return fail('Admin only.', 403)
    if request.method == 'GET':
        return jsonify(maintenance=maintenance_on())
    on = bool((request.get_json(silent=True) or {}).get('on'))
    set_setting('maintenance', '1' if on else '0')
    notify('🛠 Maintenance ' + ('ON' if on else 'OFF'), [('Store', STORE_NAME), ('Changed by', 'admin')],
           color=0xFACC15 if on else 0x22C55E)
    return jsonify(ok=True, maintenance=on)


@app.route('/api/admin/discord-invoice', methods=['GET', 'POST'])
def admin_discord_invoice():
    if not admin_only():
        return fail('Admin only.', 403)
    if request.method == 'GET':
        return jsonify(url=get_setting('discord_invoice_url'))
    url = str((request.get_json(silent=True) or {}).get('url', '')).strip()
    if url and not DISCORD_RE.match(url):
        return fail('Paste a Discord channel webhook link (https://discord.com/api/webhooks/...).')
    set_setting('discord_invoice_url', url)
    return jsonify(ok=True, url=url)


# ---- admin: backup and restore (MongoDB collections as JSON) -----------------
BACKUP_COLLECTIONS = ('users', 'products', 'orders', 'settings', 'counters')


@app.route('/api/admin/backup')
def admin_backup():
    if not admin_only():
        return fail('Admin only.', 403)
    d = require_db()
    data = {'version': 3, 'store': STORE_NAME, 'created': now()}
    for name in BACKUP_COLLECTIONS:
        data[name] = list(d[name].find())
    fname = 'hasiya-backup-' + datetime.now(SL_TZ).strftime('%Y%m%d-%H%M%S') + '.json'
    return Response(json.dumps(data, ensure_ascii=False, default=str), mimetype='application/json',
                    headers={'Content-Disposition': f'attachment; filename={fname}'})


@app.route('/api/admin/restore', methods=['POST'])
def admin_restore():
    """Adds back or updates documents. Nothing is deleted."""
    if not admin_only():
        return fail('Admin only.', 403)
    f = request.files.get('file')
    if not f:
        return fail('Choose a backup file first.')
    try:
        data = json.loads(f.read().decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return fail('This is not a valid backup file.')
    if not isinstance(data, dict) or 'users' not in data or 'products' not in data:
        return fail('This is not a Hasiya backup file.')
    d = require_db()
    counts = {}
    for name in BACKUP_COLLECTIONS:
        n = 0
        for doc in data.get(name, []) or []:
            if isinstance(doc, dict) and '_id' in doc:
                d[name].replace_one({'_id': doc['_id']}, doc, upsert=True)
                n += 1
        counts[name] = n
    top = max([int(o['_id']) for o in data.get('orders', []) if isinstance(o, dict) and str(o.get('_id', '')).isdigit()] or [0])
    d.counters.update_one({'_id': 'orders'}, {'$max': {'seq': top}}, upsert=True)
    return jsonify(ok=True, message='Backup restored.', counts=counts)


INDEX_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#8b5cf6">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Rajdhani:wght@400;500;600;700&display=swap" rel="stylesheet">
<link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@700;800&display=swap" rel="stylesheet">
<title>Hasiya Top Up Store</title>
<style>
:root{--bg:#0a0614;--line:#2a1c4a;--txt:#ece8ff;--mut:#8f84b4;--acc:#8b5cf6;--acc2:#a78bfa;--red:#ff3b5c;--ok:#22c55e;--gold:#facc15;--ease:cubic-bezier(.2,.8,.2,1)}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;background:radial-gradient(ellipse at 50% -10%,#24124a 0%,var(--bg) 55%) fixed;color:var(--txt);font-family:Rajdhani,"Segoe UI",system-ui,sans-serif;font-size:15px;line-height:1.4}
body{padding:env(safe-area-inset-top,0) 0 env(safe-area-inset-bottom,0)}
.hidden{display:none!important}
header.top{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 14px;position:sticky;top:0;z-index:5;background:rgba(8,4,17,.86);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px}
.logo{width:40px;height:40px;border-radius:12px;background:linear-gradient(135deg,var(--acc),var(--acc2));display:grid;place-items:center;font-family:Orbitron,sans-serif;font-weight:800;font-size:18px;color:#fff;box-shadow:0 8px 20px rgba(139,92,246,.35)}
.brand b{display:block;font-family:Orbitron,sans-serif;font-size:15px;letter-spacing:1px}
.brand b span{color:var(--acc)}
.brand small{color:var(--mut);font-size:12px;letter-spacing:.5px}
.acct{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.acct .bal{color:var(--gold);font-weight:700}
main{max-width:720px;margin:0 auto;padding:16px}
section{margin-bottom:14px}
h3{font-family:Orbitron,sans-serif;font-size:13px;letter-spacing:1.5px;text-transform:uppercase;color:var(--acc2);margin:22px 0 10px}
.card{background:linear-gradient(180deg,#140c26,#0d0719);border:1px solid var(--line);border-radius:16px;padding:16px;margin-bottom:12px}
input,select{width:100%;background:#0c0719;border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:11px 13px;font:inherit;font-size:15px;margin:6px 0;outline:none}
input:focus,select:focus{border-color:var(--acc)}
.row{display:flex;gap:8px;align-items:center}
.row input{margin:6px 0}
.btn{font:inherit;font-size:14px;font-weight:600;padding:10px 14px;border-radius:10px;border:1px solid var(--line);background:#0c0719;color:var(--txt);cursor:pointer;width:100%;transition:box-shadow .25s var(--ease)}
.btn:hover{box-shadow:0 8px 22px rgba(139,92,246,.3)}
.btn.buy{background:linear-gradient(135deg,var(--acc),var(--acc2));border-color:transparent;color:#fff;box-shadow:0 8px 20px rgba(139,92,246,.3)}
.btn.ghost{background:transparent}
.btn.sm{width:auto;padding:7px 12px;font-size:12px}
.btn:disabled{opacity:.45;cursor:not-allowed;box-shadow:none}
.muted{color:var(--mut);font-size:13px}
.note{color:var(--mut);font-size:13px;margin:6px 0 0}
.ok-text{color:var(--ok)}.bad-text{color:var(--red)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.item{background:linear-gradient(180deg,#140c26,#0d0719);border:1px solid var(--line);border-radius:16px;padding:14px 10px;text-align:center;display:flex;flex-direction:column;gap:6px;align-items:center}
.ico{font-size:30px;height:72px;line-height:72px}
.pic{width:72px;height:72px;object-fit:contain}
.item b{font-family:Orbitron,sans-serif;font-size:13px}
.item small{color:var(--mut);font-size:12px}
.price{color:var(--gold);font-family:Orbitron,sans-serif;font-weight:700;font-size:15px;margin:4px 0}
.item .btn{margin-top:4px}
.line{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid var(--line)}
.line:last-of-type{border-bottom:0}
.line.total b{color:var(--gold);font-size:17px}
.check{display:flex;gap:8px;align-items:center;margin:10px 0;color:#cfc6ee}
.check input{width:20px;height:20px;accent-color:var(--acc);margin:0}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle;color:#cfc6ee}
th{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.5px}
td input,td select{margin:0;padding:7px 9px;font-size:13px}
td input[type=checkbox]{width:22px;height:22px;accent-color:var(--acc)}
td input[type=file]{padding:4px;font-size:12px}
.st{text-transform:capitalize;font-weight:700}
.st.completed{color:var(--ok)}.st.refunded,.st.pending{color:var(--red)}
.empty{text-align:center;color:var(--mut);padding:12px}
.modal{position:fixed;inset:0;background:rgba(4,2,10,.7);display:grid;place-items:center;padding:16px;z-index:20;overflow:auto}
.sheet{width:100%;max-width:380px;background:linear-gradient(180deg,#170e2e,#0e0820);border:1px solid var(--line);border-radius:18px;padding:22px 20px;box-shadow:0 0 40px rgba(139,92,246,.18);display:flex;flex-direction:column;gap:6px}
.sheet h3{margin:0 0 8px;color:var(--txt)}
.sheet.invoice{max-width:460px}
.inv-head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;border-bottom:1px dashed var(--line);padding-bottom:10px;margin-bottom:6px}
.inv-head b{font-family:Orbitron,sans-serif;font-size:14px;letter-spacing:1px}
.badge{font-family:Orbitron,sans-serif;font-size:11px;padding:5px 10px;border-radius:999px;letter-spacing:1px}
.badge.completed{background:rgba(34,197,94,.15);color:var(--ok);border:1px solid var(--ok)}
.badge.refunded,.badge.pending{background:rgba(255,59,92,.12);color:var(--red);border:1px solid var(--red)}
.inv-total{display:flex;justify-content:space-between;padding-top:10px;font-family:Orbitron,sans-serif}
.inv-total b{color:var(--gold)}
#loading{position:fixed;inset:0;background:rgba(4,2,10,.85);display:none;flex-direction:column;align-items:center;justify-content:center;gap:14px;z-index:40}
#loading.show{display:flex}
.spinner{width:56px;height:56px;border-radius:50%;border:5px solid var(--line);border-top-color:var(--acc);animation:spin .9s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#toast{position:fixed;left:50%;bottom:20px;transform:translateX(-50%) translateY(20px);background:#170e2e;border:1px solid var(--acc);padding:10px 16px;border-radius:12px;opacity:0;transition:.25s;pointer-events:none;max-width:90%;text-align:center;z-index:50}
#toast.show{opacity:1;transform:translateX(-50%)}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.tabs button{font:inherit;font-size:13px;font-weight:600;padding:8px 12px;border-radius:999px;border:1px solid var(--line);background:#0c0719;color:var(--mut);cursor:pointer}
.tabs button.on{background:linear-gradient(135deg,var(--acc),var(--acc2));color:#fff;border-color:transparent}
.drawer{position:fixed;inset:0;background:rgba(4,2,10,.94);padding:16px;z-index:25;overflow:auto}
.drawer .top{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
.drawer .top b{font-family:Orbitron,sans-serif;letter-spacing:1px;color:var(--acc2)}
.drawer button{display:flex;align-items:center;gap:10px;width:100%;text-align:left;background:#170e2e;border:1px solid var(--line);color:var(--txt);padding:16px 14px;border-radius:14px;font:inherit;font-size:17px;font-weight:600;margin-bottom:10px;cursor:pointer}
.drawer button:active{background:#24124a}
.drawer button.danger{color:var(--red)}
.drawer button.close{background:transparent;color:var(--mut);justify-content:center}
.preview-bar{background:var(--gold);color:#1a0a2e;text-align:center;font-weight:700;font-size:12px;padding:6px}
@media (max-width:360px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<header class="top">
  <div class="brand"><div class="logo">H</div><div><b>HASIYA <span>TOP UP</span></b><small>FREE FIRE SG · INSTANT DELIVERY</small></div></div>
  <div id="authBox"></div>
</header>

<main>
  <div id="maintBanner" class="card hidden" style="border-color:var(--gold)"><b style="color:var(--gold)">🛠 The store is under maintenance.</b> <span class="muted">You can still check your ID. Buying is paused.</span></div>
  <section id="idCard" class="card">
    <h3 style="margin-top:0">Check your Free Fire ID</h3>
    <div class="row"><input id="idInput" inputmode="numeric" placeholder="Enter your Free Fire ID" autocomplete="off"><button class="btn buy sm" onclick="checkPlayer()">Check ID</button></div>
    <div id="idOut" class="note"></div>
  </section>
  <div id="store"></div>

  <section id="checkout"></section>

  <section id="ordersPanel" class="card hidden">
    <h3 style="margin-top:0">My invoices</h3>
    <table><thead><tr><th>Date</th><th>Invoice</th><th>Item</th><th>Total</th><th>Status</th><th></th></tr></thead>
    <tbody id="orders"></tbody></table>
  </section>

  <section id="adminPanel" class="hidden">
    <div class="row" style="margin-bottom:10px"><button class="btn ghost sm" onclick="showView('store')">← Back to store</button><button class="btn ghost sm" aria-label="Menu" onclick="toggleMenu()">☰ Menu</button></div>
    <div id="adminTabs" class="tabs">
      <button data-tab="accounts" onclick="showAdminTab('accounts')">Accounts</button>
      <button data-tab="products" onclick="showAdminTab('products')">Products</button>
      <button data-tab="invoices" onclick="showAdminTab('invoices')">Invoices</button>
      <button data-tab="settings" onclick="showAdminTab('settings')">Settings</button>
    </div>
    <div class="card" data-tab="accounts">
      <h3 style="margin-top:0">Create account</h3>
      <p class="muted">There is no public sign-up. Create the seller account here and give the login to the seller.</p>
      <input id="newUser" placeholder="Username" autocomplete="off">
      <input id="newPass" type="password" placeholder="Password" autocomplete="new-password">
      <button class="btn buy" onclick="createAccount()">Create account</button>
    </div>

    <div class="card" data-tab="accounts">
      <h3 style="margin-top:0">Accounts and wallets</h3>
      <p class="muted">Add or subtract seller wallet balance.</p>
      <table><thead><tr><th>User</th><th>Role</th><th>Balance</th><th>Wallet</th></tr></thead>
      <tbody id="adminUsers"></tbody></table>
    </div>

    <div class="card" data-tab="products">
      <h3 style="margin-top:0">Products, prices and photos</h3>
      <p class="muted">Each product has a price, a UcBot code, and one photo (PNG, JPEG or WebP, up to 300 KB). Items with price 0 or no UcBot code show "Not available".</p>
      <table><thead><tr><th>Item</th><th>Price (Rs)</th><th>UcBot code</th><th>Photo</th><th>On</th><th></th></tr></thead>
      <tbody id="adminProducts"></tbody></table>
    </div>

    <div class="card" data-tab="invoices">
      <h3 style="margin-top:0">Invoices</h3>
      <table><thead><tr><th>Date</th><th>Invoice</th><th>Seller</th><th>Item</th><th>Player ID</th><th>Total</th><th>Status</th></tr></thead>
      <tbody id="adminOrders"></tbody></table>
    </div>

    <div class="card" data-tab="settings">
      <h3 style="margin-top:0">Discord notifications</h3>
      <p class="muted">Every update goes to this Discord channel: completed top-ups (with the invoice PDF), refunds, new accounts, role and wallet changes, product edits, and maintenance on/off.</p>
      <input id="discordUrl" placeholder="https://discord.com/api/webhooks/...">
      <div class="row"><button class="btn sm" onclick="saveDiscord()">Save Discord link</button><button class="btn ghost sm" onclick="testDiscord()">Send test invoice</button></div>
    </div>

    <div class="card" data-tab="settings">
      <h3 style="margin-top:0">Maintenance</h3>
      <p class="muted">When on, sellers can't buy. The ID check at the top still works.</p>
      <div class="row"><button id="maintBtn" class="btn buy sm" onclick="toggleMaintenance()">Turn maintenance on</button><span id="maintState" class="muted"></span></div>
    </div>

    <div class="card" data-tab="settings">
      <h3 style="margin-top:0">Backup and restore</h3>
      <button class="btn sm" onclick="downloadBackup()">Download backup</button>
      <input type="file" id="restoreFile" accept="application/json,.json" style="margin-top:8px">
      <button class="btn ghost sm" onclick="restoreBackup()">Restore backup</button>
      <p class="muted">Restore adds back or updates data. Nothing is deleted.</p>
    </div>
  </section>
  <section id="statusPanel" class="hidden">
    <div class="row" style="margin-bottom:10px"><button class="btn ghost sm" onclick="showView('store')">← Back to store</button><button class="btn ghost sm" aria-label="Menu" onclick="toggleMenu()">☰ Menu</button></div>
    <div class="card"><h3 style="margin-top:0">UcBot API</h3><div id="ucStatus"><p class="muted">Loading…</p></div></div>
    <div class="card"><h3 style="margin-top:0">Store totals</h3><div id="storeStats"><p class="muted">Loading…</p></div></div>
    <button class="btn ghost sm" onclick="loadStatus()">Refresh</button>
  </section>

  <section id="testPanel" class="hidden">
    <div class="row" style="margin-bottom:10px"><button class="btn ghost sm" onclick="showView('store')">← Back to store</button><button class="btn ghost sm" aria-label="Menu" onclick="toggleMenu()">☰ Menu</button></div>
    <div class="card"><h3 style="margin-top:0">Test API and notifications</h3>
      <p class="muted">Checks the Discord link, sends a test message to the channel, checks the UcBot token, and checks the player lookup. "Received" means Discord accepted the message. Look in the channel to confirm.</p>
      <button class="btn buy" onclick="runApiTest()">Run tests</button>
      <div id="testResults" style="margin-top:12px"></div>
    </div>
  </section>
</main>
<div id="adminMenu" class="drawer hidden">
  <div class="top"><b>MENU</b><button class="close" onclick="closeMenu()" style="width:auto;padding:8px 14px">✕ Close</button></div>
  <button onclick="showView('store')">🏪 Store</button>
  <button onclick="showView('admin')">⚙ Admin panel</button>
  <button onclick="openPrices()">💲 Prices</button>
  <button onclick="menuMaintenance()">🛠 Maintenance: <span id="menuMaint">OFF</span></button>
  <button onclick="openCreateAccount()">＋ Create seller account</button>
  <button onclick="showView('status')">📊 Status</button>
  <button onclick="showView('test')">🔔 Test API</button>
  <button class="danger" onclick="logout()">⎋ Logout</button>
</div>

<div id="loading"><div class="spinner"></div><div>Processing your payment…</div></div>
<div id="modal" class="modal hidden" onclick="if(event.target===this)closeModal()"><div class="sheet" id="sheet"></div></div>
<div id="toast"></div>

<script>
const PREVIEW = new URLSearchParams(location.search).has('preview');
const state = {me:{role:null}, products:[], categories:[], uid:'', uidVerified:false, checkout:null, pendingBuy:null, lastInvoice:null, view:'store', adminTab:'accounts', maintenance:false, player:null};
const ACCESS_ICON = {yes:'✅', no:'🔒', unknown:'❔', na:'—'};
const ACCESS_TEXT = {yes:'Can buy', no:'Needs Level Up Pass', unknown:'Confirm before buying', na:'Not available'};
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const rs = n => 'Rs. ' + Number(n || 0).toLocaleString();
const sleep = ms => new Promise(r => setTimeout(r, ms));
const isAccount = () => state.me.role === 'seller' || state.me.role === 'admin';
const catTitle = key => (state.categories.find(c => c.key === key) || {}).title || '';

function toast(msg){
  const t = $('toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove('show'), 2800);
}

/* ---------- data layer: live API, or sample data in preview ---------- */
const PREVIEW_PRICES = {'ff-weekly-lite':130,'ff-weekly':590,'ff-monthly':2950,'ff-d25':100,'ff-d100':350,'ff-d310':1050,'ff-d520':1750,'ff-d1060':3400,'ff-d2180':6800,'ff-d5600':16800,'ff-d11500':34000};
const MOCK = {
  me:{role:null},
  categories:[{key:'membership',title:'Memberships'},{key:'evo',title:'EVO Wallet'},{key:'levelup',title:'Level Up Pass'},{key:'topup',title:'Top Up Event'}],
  products:[
    ['ff-weekly-lite','membership','Weekly Lite Membership',''],['ff-weekly','membership','Weekly Membership',''],['ff-monthly','membership','Monthly Membership',''],
    ['evo-3d','evo','EVO 3 Days',''],['evo-7d','evo','EVO 7 Days',''],['evo-30d','evo','EVO 30 Days',''],
    ['lvl6','levelup','Level Up 6',''],['lvl10','levelup','Level Up 10',''],['lvl15','levelup','Level Up 15',''],['lvl20','levelup','Level Up 20',''],['lvl25','levelup','Level Up 25',''],['lvl30','levelup','Level Up 30',''],
    ['ff-d25','topup','Diamond × 25','25'],['ff-d100','topup','Diamond × 100','100'],['ff-d310','topup','Diamond × 310','310'],['ff-d520','topup','Diamond × 520','520'],
    ['ff-d1060','topup','Diamond × 1060','1060'],['ff-d2180','topup','Diamond × 2180','2180'],['ff-d5600','topup','Diamond × 5600','5600'],['ff-d11500','topup','Diamond × 11500','11500']
  ].map(([id,category,name,amount],i)=>({id,category,name,amount,price:PREVIEW_PRICES[id]||0,enabled:1,ucbot_code:'preview',has_image:0,image:'',sort:i+1})),
  users:[{username:'seller1',role:'seller',balance:5000,created:'2026-12-02'},{username:'seller2',role:'seller',balance:0,created:'2026-12-03'}],
  orders:[], nextId:1, maintenance:false
};
function mock(path, body={}){
  const ok = x => Promise.resolve(x);
  const bad = (m, extra) => { const e = new Error(m); if(extra) e.data = extra; return Promise.reject(e); };
  const outP = p => ({...p, buyable: p.price>0 && !!p.ucbot_code, image: p.image||''});
  if(path==='/api/me') return ok(MOCK.me);
  if(path==='/api/products') return ok({categories:MOCK.categories, products: MOCK.products.filter(p=>p.enabled).map(outP)});
  if(path==='/api/verify-uid'){ return /^\d{6,15}$/.test(body.uid||'') ? ok({ok:true,message:'ID format is valid. The game name appears on your invoice after the top-up.'}) : bad('Enter a valid Free Fire ID (6 to 15 digits).'); }
  if(path==='/api/login'){
    const u = MOCK.users.find(x=>x.username===body.username);
    if(body.username==='admin') MOCK.me = {role:'admin',username:'admin',balance:2000};
    else if(u) MOCK.me = {role:u.role, username:u.username, balance:u.balance};
    else return bad('Wrong username or password.');
    return ok(MOCK.me);
  }
  if(path==='/api/logout'){ MOCK.me={role:null}; return ok({}); }
  if(path==='/api/buy'){
    const p = MOCK.products.find(x=>x.id===body.product_id);
    if(!p||p.price<=0) return bad('This item is not priced yet.');
    if(p.category==='levelup' && body.pass_confirmed!==true) return bad('Confirm that this player has the Level Up Pass before buying a level.');
    if(MOCK.me.balance<p.price) return bad('Not enough wallet balance.');
    MOCK.me.balance -= p.price;
    const id = MOCK.nextId++;
    const inv = {order_id:id, invoice_no:'HST-'+String(id).padStart(6,'0'), date:'preview', status:'completed', reason:'', customer:MOCK.me.username,
      player_id:body.uid, player_name:'PreviewPlayer', top_up:catTitle(p.category), product_name:p.name, amount:p.amount||'-', price:p.price, total:p.price,
      payment_method:'Wallet balance', transaction_id:'preview-'+id, wallet_balance_after:MOCK.me.balance};
    MOCK.orders.unshift(inv);
    return ok({ok:true,message:'Product purchased. Top-up is done.',balance:MOCK.me.balance,invoice:inv});
  }
  if(path==='/api/orders') return ok({orders:MOCK.orders});
  if(/^\/api\/orders\/\d+$/.test(path)) return ok({invoice: MOCK.orders.find(o=>o.order_id===Number(path.split('/').pop()))});
  if(path==='/api/admin/data') return ok({users:MOCK.users,products:MOCK.products,orders:MOCK.orders});
  if(path==='/api/admin/role'){ const u=MOCK.users.find(x=>x.username===body.username); if(u) u.role=body.role; return ok({ok:true}); }
  if(path==='/api/admin/balance'){ const u=MOCK.users.find(x=>x.username===body.username); if(u) u.balance=Math.max(0,u.balance+body.amount); return ok({ok:true}); }
  if(path==='/api/admin/product'){ Object.assign(MOCK.products.find(x=>x.id===body.id), {price:body.price,enabled:body.enabled,ucbot_code:body.ucbot_code}); return ok({ok:true}); }
  if(path==='/api/admin/users'){ MOCK.users.push({username:body.username,role:'seller',balance:0,created:'preview'}); return ok({ok:true}); }
  if(path==='/api/admin/stats') return ok({store:{completed:3,completed_today:1,refunded:1,pending:0,sales_total:2100,sales_today:350,by_category:{'Top Up Event':2,'Memberships':1},customers:1,sellers:1}, ucbot:{name:'Sample shop',account_status:'active',expiry_date:'2027-04-22 10:00:00',is_expired:false,max_limit:1000,limit_left:742,used_this_month:258,checked_at:'preview'}, checked_at:'preview'});
  if(path==='/api/admin/test-api') return ok({ok:true, checks:[{name:'Webhook',ok:true,detail:'Received (HTTP 204)'},{name:'Discord link',ok:true,detail:'Channel found: invoices'},{name:'Discord test invoice',ok:true,detail:'Received by Discord. Check the channel for the file.'},{name:'UcBot token',ok:true,detail:'Account Sample shop · 742 credits left'}]});
  if(path==='/api/admin/ucbot-status') return ok({name:'Sample shop', account_status:'active', expiry_date:'2027-04-22 10:00:00', is_expired:false, credits:{max_limit:1000,limit_left:742,used_this_month:258}, checked_at:'preview'});
  if(path==='/api/status') return ok({maintenance:!!MOCK.maintenance, store:'Hasiya Top Up Store'});
  if(path==='/api/admin/maintenance'){ if(body && body.on !== undefined){ MOCK.maintenance = !!body.on; } return ok({ok:true, maintenance:!!MOCK.maintenance}); }
  if(path==='/api/player-check'){
    if(!/^\d{6,15}$/.test(body.uid||'')) return bad('Enter a valid Free Fire ID (6 to 15 digits).');
    return ok({ok:true, uid:body.uid, name:'', valid:null, in_game:null,
      message:'The ID format is correct. Name and status need the player lookup, which is not connected yet.'});
  }
  if(path==='/api/admin/webhook') return ok({url:''});
  if(path==='/api/admin/discord-invoice') return ok({url:''});
  if(path==='/api/admin/discord-invoice/test') return ok({message:'Preview: test invoice sent'});

  return bad('Unknown request');
}
async function api(path, body){
  if(PREVIEW) return mock(path, body);
  const r = await fetch(path, {
    method: body!==undefined ? 'POST' : 'GET',
    headers: {'Content-Type':'application/json'},
    body: body!==undefined ? JSON.stringify(body) : undefined,
    credentials: 'same-origin'
  });
  const j = await r.json().catch(() => ({}));
  if(!r.ok){ const e = new Error(j.error || 'Request failed'); e.data = j; throw e; }
  return j;
}

/* ---------- store: four sections, in the order given ---------- */
function accessFor(id){ const a = state.player && state.player.products.find(x => x.id === id); return a ? a.access : null; }
function card(p){
  const art = p.image ? `<img class="pic" src="${esc(p.image)}" alt="">` : `<div class="ico">💎</div>`;
  const tag = '';
  let btn;
  if(state.maintenance) btn = `<button class="btn ghost" disabled>Maintenance</button>`;
  else if(p.buyable) btn = `<button class="btn buy" onclick="openCheckout('${esc(p.id)}')">Buy</button>`;
  else btn = `<button class="btn ghost" disabled>Not available</button>`;
  return `<div class="item">${art}<b>${esc(p.name)}</b><small>${esc(p.amount)}</small>${tag}<div class="price">${rs(p.price)}</div>${btn}</div>`;
}
function renderStore(){
  $('store').innerHTML = state.categories.map(cat => {
    const items = state.products.filter(p => p.category === cat.key);
    return `<section><h3>${esc(cat.title)}</h3><div class="grid">${items.map(card).join('') || '<div class="empty">Nothing here yet</div>'}</div></section>`;
  }).join('');
}
async function loadStore(){
  const d = await api('/api/products');
  state.categories = d.categories; state.products = d.products; renderStore();
}

/* ---------- checkout: opens below the chosen item ---------- */
function openCheckout(id){
  state.checkout = state.products.find(x => x.id === id) || null;
  state.uidVerified = false;
  renderCheckout();
  if(state.checkout) $('checkout').scrollIntoView({behavior:'smooth', block:'start'});
}
function closeCheckout(){ state.checkout = null; renderCheckout(); }
function renderCheckout(){
  const p = state.checkout;
  if(!p){ $('checkout').innerHTML = ''; return; }
  const lvl = p.category === 'levelup';
  const logged = isAccount();
  $('checkout').innerHTML = `<div class="card">
    <h3 style="margin-top:0">Checkout</h3>
    <div class="muted" style="margin-bottom:4px">Free Fire ID</div>
    <div class="row"><input id="coUid" inputmode="numeric" placeholder="Enter your Free Fire ID" value="${esc(state.uid)}" oninput="state.uid=this.value;state.uidVerified=false;updatePay()"><button class="btn sm" onclick="verifyUid()">Verify ID</button></div>
    <div id="uidMsg" class="note"></div>
    <div class="line"><span>Top up</span><b>${esc(catTitle(p.category))}</b></div>
    <div class="line"><span>Product</span><b>${esc(p.name)}${p.amount ? ' · ' + esc(p.amount) : ''}</b></div>
    <div class="line"><span>Price</span><b>${rs(p.price)}</b></div>
    <div class="line total"><span>Total</span><b>${rs(p.price)}</b></div>
    <div class="line"><span>Payment</span><b>${logged ? 'Wallet · ' + rs(state.me.balance) : 'Log in to pay'}</b></div>
    ${needPassTick(p) ? `<label class="check"><input type="checkbox" id="passOk" onchange="updatePay()"> This player has the Level Up Pass</label>` : ''}
    <button id="payBtn" class="btn buy" onclick="${logged ? 'payFromWallet()' : 'loginToPay()'}">${logged ? 'Pay from wallet' : 'Log in to pay'}</button>
    <button class="btn ghost sm" style="margin-top:8px" onclick="closeCheckout()">Cancel</button>
  </div>`;
  updatePay();
}
function needPassTick(p){
  if(p.category !== 'levelup') return false;
  return !(state.player && state.player.connected && state.player.has_level_pass === true);
}
function updatePay(){
  const p = state.checkout; const btn = $('payBtn'); if(!p || !btn) return;
  if(!isAccount()) { btn.disabled = false; return; }
  if(state.maintenance){ btn.disabled = true; btn.textContent = 'Maintenance'; return; }
  const passOk = !needPassTick(p) || ($('passOk') && $('passOk').checked);
  btn.disabled = !(state.uidVerified && passOk);
}
async function verifyUid(){
  $('idInput').value = $('coUid').value.trim();
  await checkPlayer();
}
function loginToPay(){
  state.pendingBuy = state.checkout && state.checkout.id;
  openLogin();
}
async function payFromWallet(){
  const p = state.checkout; if(!p) return;
  const uid = $('coUid').value.trim();
  const body = {uid, product_id:p.id};
  if(needPassTick(p)) body.pass_confirmed = !!($('passOk') && $('passOk').checked);
  $('loading').classList.add('show');
  try{
    const [outcome] = await Promise.all([
      api('/api/buy', body).then(r => ({ok:true, r})).catch(e => ({ok:false, e})),
      sleep(3000)
    ]);
    $('loading').classList.remove('show');
    if(!outcome.ok){
      const inv = outcome.e.data && outcome.e.data.invoice;
      if(outcome.e.data && typeof outcome.e.data.balance === 'number'){ state.me.balance = outcome.e.data.balance; renderAuth(); }
      if(inv){ state.lastInvoice = inv; loadOrders(); showInvoice(inv); }
      else toast(outcome.e.message);
      return;
    }
    state.me.balance = outcome.r.balance; renderAuth();
    state.checkout = null; renderCheckout();
    state.lastInvoice = outcome.r.invoice;
    loadOrders();
    showPurchased();
  }catch(e){
    $('loading').classList.remove('show'); toast(e.message);
  }
}

/* ---------- invoice and notice ---------- */
function invoiceHTML(v){
  const refunded = v.status !== 'completed';
  const rows = [
    ['Order ID', v.invoice_no], ['Date', v.date], ['Seller', v.customer], ['Player ID', v.player_id], ['Player name', v.player_name],
    ['Top up', v.top_up], ['Product', v.product_name], ['Amount', v.amount], ['Price', rs(v.price)],
    ['Total', rs(v.total)], ['Payment method', v.payment_method], ['Transaction ID', v.transaction_id],
    ['Wallet balance after', rs(v.wallet_balance_after)]
  ];
  return `<div class="inv-head"><div><b>${esc(v.invoice_no)}</b><div class="muted">Hasiya Top Up Store</div></div>
      <span class="badge ${esc(v.status)}">${esc(v.status)}</span></div>
    ${rows.map(([k,val]) => `<div class="line"><span class="muted">${esc(k)}</span><b style="text-align:right">${esc(val)}</b></div>`).join('')}
    ${refunded && v.reason ? `<p class="bad-text">${esc(v.reason)}</p>` : ''}
    <div class="inv-total"><span>Paid</span><b>${rs(v.total)}</b></div>
    <a class="btn buy" style="display:block;text-align:center;text-decoration:none;margin-top:12px" href="/api/orders/${Number(v.order_id)}/invoice.pdf" download>⬇ Download PDF invoice</a>`;
}
function showInvoice(v){
  openModal(`<div class="sheet invoice">${invoiceHTML(v)}<button class="btn buy" style="margin-top:12px" onclick="closeModal()">Close</button></div>`);
}
function showPurchased(){
  openModal(`<div class="sheet" style="text-align:center">
    <div style="font-size:44px">✅</div>
    <h3 style="text-align:center">Product purchased</h3>
    <p class="muted" style="text-align:center">Top-up is done. Your invoice is ready.</p>
    <button class="btn buy" onclick="showInvoice(state.lastInvoice)">View invoice</button>
    <button class="btn ghost" onclick="closeModal()">Close</button></div>`);
}
async function viewInvoice(id){
  try{ const r = await api('/api/orders/' + id); showInvoice(r.invoice); }
  catch(e){ toast(e.message); }
}

/* ---------- account bar, orders ---------- */
function renderAuth(){
  const m = state.me, box = $('authBox');
  if(isAccount())
    box.innerHTML = `<div class="acct"><span>${esc(m.username)}${m.role==='seller'?' · seller':''}</span><span class="bal">${rs(m.balance)}</span><button class="btn ghost sm" onclick="logout()">Logout</button></div>`;
  else if(m.role==='admin')
    box.innerHTML = `<div class="acct"><span class="bal">${rs(m.balance)}</span><button class="btn sm" aria-label="Menu" onclick="toggleMenu()" style="font-size:20px;padding:4px 14px">☰</button></div>`;
  else
    box.innerHTML = `<button class="btn sm" onclick="openLogin()">Log in</button>`;
  applyView();
  if(state.checkout) renderCheckout();
}
async function loadOrders(){
  if(!isAccount()) return;
  const {orders} = await api('/api/orders');
  $('orders').innerHTML = orders.length ? orders.map(o =>
    `<tr><td>${esc(o.date)}</td><td>${esc(o.invoice_no)}</td><td>${esc(o.product_name)}</td><td>${rs(o.total)}</td>
     <td class="st ${esc(o.status)}">${esc(o.status)}</td><td><button class="btn ghost sm" onclick="viewInvoice(${Number(o.order_id)})">View</button></td></tr>`
  ).join('') : '<tr><td colspan="6" class="empty">No invoices yet</td></tr>';
}

/* ---------- admin ---------- */
async function loadAdmin(){
  if(state.me.role!=='admin') return;
  const m = await api('/api/admin/maintenance'); state.maintenance = !!m.maintenance; renderMaintenanceButton();
  const d = await api('/api/admin/data');
  $('adminUsers').innerHTML = d.users.map(u => `<tr>
    <td>${esc(u.username)}</td>
    <td>seller</td>
    <td>${rs(u.balance)}</td>
    <td><input type="number" min="0" id="bal-${esc(u.username)}" placeholder="Rs" style="width:90px">
        <button class="btn sm" onclick="adjust('${esc(u.username)}',1)">+</button>
        <button class="btn ghost sm" onclick="adjust('${esc(u.username)}',-1)">−</button></td></tr>`).join('')
    || '<tr><td colspan="4" class="empty">No accounts yet</td></tr>';
  $('adminProducts').innerHTML = d.products.map(p => `<tr>
    <td>${esc(p.name)}<br><small class="muted">${esc(p.category)}</small></td>
    <td><input type="number" min="0" id="pr-${esc(p.id)}" value="${p.price}" style="width:100px"></td>
    <td><input id="uc-${esc(p.id)}" value="${esc(p.ucbot_code)}" placeholder="code" style="width:100px"></td>
    <td>${p.has_image ? '✅ photo set' : '—'}<br><input type="file" accept="image/png,image/jpeg,image/webp" id="ph-${esc(p.id)}" onchange="uploadPhoto('${esc(p.id)}')"></td>
    <td><input type="checkbox" id="en-${esc(p.id)}" ${p.enabled?'checked':''}></td>
    <td><button class="btn sm" onclick="saveProduct('${esc(p.id)}')">Save</button></td></tr>`).join('');
  $('adminOrders').innerHTML = d.orders.map(o =>
    `<tr><td>${esc(o.date)}</td><td>${esc(o.invoice_no)}</td><td>${esc(o.customer)}</td><td>${esc(o.product_name)}</td><td>${esc(o.player_id)}</td><td>${rs(o.total)}</td><td class="st ${esc(o.status)}">${esc(o.status)}</td></tr>`
  ).join('') || '<tr><td colspan="7" class="empty">No invoices</td></tr>';
}
async function createAccount(){
  try{
    await api('/api/admin/users', {username:$('newUser').value.trim(), password:$('newPass').value});
    $('newUser').value=''; $('newPass').value=''; toast('Account created'); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function saveRole(username){
  try{ await api('/api/admin/role', {username, role:$('role-'+username).value}); toast('Role saved'); loadAdmin(); }
  catch(e){ toast(e.message); }
}
async function adjust(username, sign){
  const amount = Number($('bal-'+username).value||0) * sign;
  if(!amount) return toast('Enter an amount');
  try{ await api('/api/admin/balance', {username, amount}); toast('Wallet updated'); loadAdmin(); }
  catch(e){ toast(e.message); }
}
async function saveProduct(id){
  try{
    await api('/api/admin/product', {id, price:Number($('pr-'+id).value||0), ucbot_code:$('uc-'+id).value.trim(), enabled:$('en-'+id).checked?1:0});
    toast('Saved'); await loadStore(); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function uploadPhoto(id){
  if(PREVIEW) return toast('Photo upload works on the live server');
  const f = $('ph-'+id).files[0]; if(!f) return;
  const fd = new FormData(); fd.append('id', id); fd.append('file', f);
  try{
    const r = await fetch('/api/admin/product-image', {method:'POST', body:fd, credentials:'same-origin'});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.error || 'Upload failed');
    toast('Photo saved'); await loadStore(); loadAdmin();
  }catch(e){ toast(e.message); }
}
async function saveDiscord(){
  try{ await api('/api/admin/discord-invoice', {url:$('discordUrl').value.trim()}); toast('Discord link saved'); }
  catch(e){ toast(e.message); }
}
async function testDiscord(){
  try{ const r = await api('/api/admin/discord-invoice/test', {}); toast(r.message || 'Test sent'); }
  catch(e){ toast(e.message); }
}
async function loadWebhook(){
  if(state.me.role!=='admin') return;
  const dd = await api('/api/admin/discord-invoice'); $('discordUrl').value = dd.url || '';
}
async function downloadBackup(){
  if(PREVIEW) return toast('Backup works on the live server');
  try{
    const r = await fetch('/api/admin/backup', {credentials:'same-origin'});
    if(!r.ok) throw new Error('Could not create backup.');
    const blob = await r.blob();
    const name = ((r.headers.get('Content-Disposition')||'').match(/filename=([^;]+)/) || [,'hasiya-backup.json'])[1];
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click();
    toast('Backup downloaded');
  }catch(e){ toast(e.message); }
}
async function restoreBackup(){
  const f = $('restoreFile').files[0];
  if(!f) return toast('Choose a backup file first');
  if(!confirm('Restore this backup? Accounts, prices, photos and invoices in the file will be added or updated.')) return;
  if(PREVIEW) return toast('Restore works on the live server');
  try{
    const fd = new FormData(); fd.append('file', f);
    const r = await fetch('/api/admin/restore', {method:'POST', body:fd, credentials:'same-origin'});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.error || 'Restore failed');
    $('restoreFile').value=''; toast(j.message || 'Restored'); await loadStore(); loadAdmin(); loadWebhook();
  }catch(e){ toast(e.message); }
}

/* ---------- admin menu shortcuts ---------- */
function openPrices(){ closeMenu(); showView('admin'); showAdminTab('products'); }
async function menuMaintenance(){ closeMenu(); await toggleMaintenance(); }

/* ---------- ID check, maintenance ---------- */
async function checkPlayer(){
  const v = $('idInput').value.trim();
  $('idOut').innerHTML = '<p class="muted">Checking…</p>';
  try{
    const r = await api('/api/player-check', {uid:v});
    state.uid = v; state.uidVerified = true; state.player = r;
    if($('coUid')) $('coUid').value = v;
    renderPlayer(r); renderStore();
    if(state.checkout) renderCheckout();
  }catch(e){
    state.player = null; state.uidVerified = false;
    $('idOut').innerHTML = `<p class="bad-text">${esc(e.message)}</p>`;
  }
}
function renderPlayer(r){
  const valid = r.valid === true ? 'Valid ✅' : r.valid === false ? 'Not valid ❌' : 'Not checked yet';
  const ingame = r.in_game === true ? 'In game 🎮' : r.in_game === false ? 'Not in game' : 'Unknown';
  const rows = [['Player ID', r.uid], ['Name', r.name || '-'], ['ID status', valid], ['In game', ingame]];
  $('idOut').innerHTML = rows.map(([k,v]) => `<div class="line"><span class="muted">${esc(k)}</span><b>${esc(v)}</b></div>`).join('')
    + (r.message ? `<p class="muted">${esc(r.message)}</p>` : '');
}
async function loadPublicStatus(){
  try{ const s = await api('/api/status'); state.maintenance = !!s.maintenance; }catch(e){ state.maintenance = false; }
  applyView();
  renderStore();
  if(state.checkout) renderCheckout();
}
async function toggleMaintenance(){
  const next = !state.maintenance;
  try{
    await api('/api/admin/maintenance', {on: next});
    state.maintenance = next; await loadPublicStatus(); renderMaintenanceButton(); toast('Maintenance ' + (next ? 'ON' : 'OFF'));
  }catch(e){ toast(e.message); }
}
function renderMaintenanceButton(){
  if($('menuMaint')) $('menuMaint').textContent = state.maintenance ? 'ON' : 'OFF';
  $('maintBtn').textContent = state.maintenance ? 'Turn maintenance off' : 'Turn maintenance on';
  $('maintState').textContent = state.maintenance ? 'Currently ON: buying is paused' : 'Currently OFF: store is open';
}

/* ---------- admin tabs and UcBot status ---------- */
function showAdminTab(name){
  document.querySelectorAll('#adminPanel [data-tab]').forEach(el => el.classList.toggle('hidden', el.dataset.tab !== name));
  document.querySelectorAll('#adminTabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === name));
  state.adminTab = name;
}
function toggleMenu(){ $('adminMenu').classList.toggle('hidden'); }
function closeMenu(){ $('adminMenu').classList.add('hidden'); }
function applyView(){
  const v = state.view || 'store', admin = state.me.role === 'admin';
  $('store').classList.toggle('hidden', v !== 'store');
  $('checkout').classList.toggle('hidden', v !== 'store');
  $('ordersPanel').classList.toggle('hidden', !(v === 'store' && isAccount()));
  $('idCard').classList.toggle('hidden', v !== 'store');
  $('maintBanner').classList.toggle('hidden', v !== 'store' || !state.maintenance);
  $('adminPanel').classList.toggle('hidden', !(admin && v === 'admin'));
  $('statusPanel').classList.toggle('hidden', !(admin && v === 'status'));
  $('testPanel').classList.toggle('hidden', !(admin && v === 'test'));
  $('adminMenu').classList.add('hidden');
}
function showView(v){
  state.view = v; applyView();
  if(v === 'admin') showAdminTab(state.adminTab || 'accounts');
  if(v === 'status') loadStatus();
  if(v === 'test') $('testResults').innerHTML = '';
  window.scrollTo(0, 0);
}
function row(k, v, cls){ return `<div class="line"><span class="muted">${esc(k)}</span><b class="${cls||''}">${esc(v)}</b></div>`; }
async function loadStatus(){
  $('ucStatus').innerHTML = '<p class="muted">Checking…</p>';
  $('storeStats').innerHTML = '<p class="muted">Loading…</p>';
  try{
    const s = await api('/api/admin/stats');
    const u = s.ucbot || {};
    if(u.error){
      $('ucStatus').innerHTML = `<p class="bad-text">${esc(u.error)}</p>`;
    }else{
      const max = u.max_limit || 0, left = Math.max(0, u.limit_left || 0);
      const pct = max ? Math.round(left / max * 100) : 0;
      $('ucStatus').innerHTML = row('Account', u.name || '-')
        + row('Account status', u.account_status || '-', u.account_status === 'active' ? 'ok-text' : 'bad-text')
        + row('Expiry', (u.expiry_date || '-') + (u.is_expired ? ' (expired)' : ''))
        + row('Credits total', Number(max).toLocaleString())
        + row('Credits left', Number(left).toLocaleString())
        + row('Used this month', Number(u.used_this_month || 0).toLocaleString())
        + `<div style="height:10px;background:#0c0719;border:1px solid var(--line);border-radius:999px;overflow:hidden;margin-top:10px"><div style="height:100%;width:${pct}%;background:linear-gradient(90deg,var(--acc),var(--acc2))"></div></div>
           <p class="muted">${pct}% left · checked ${esc(u.checked_at || '')}</p>`;
    }
    const t = s.store;
    $('storeStats').innerHTML = row('Top-ups completed', t.completed)
      + row('Completed today', t.completed_today)
      + row('Refunded', t.refunded)
      + row('Pending', t.pending)
      + row('Sales total', rs(t.sales_total))
      + row('Sales today', rs(t.sales_today))
      + row('Sellers', t.sellers)
      + Object.entries(t.by_category || {}).map(([k,v]) => row('Top-ups: ' + k, v)).join('');
  }catch(e){
    $('ucStatus').innerHTML = `<p class="bad-text">${esc(e.message)}</p>`;
    $('storeStats').innerHTML = '';
  }
}
async function runApiTest(){
  $('testResults').innerHTML = '<p class="muted">Running tests…</p>';
  try{
    const r = await api('/api/admin/test-api', {});
    $('testResults').innerHTML = r.checks.map(c => `<div class="line">
        <span>${c.ok ? '✅' : '❌'} <b>${esc(c.name)}</b></span><span class="muted" style="text-align:right">${esc(c.detail)}</span></div>`).join('')
      + `<p class="${r.ok ? 'ok-text' : 'bad-text'}" style="margin-top:10px">${r.ok ? 'All checks passed.' : 'Some checks failed. Fix the items marked ❌.'}</p>`;
  }catch(e){
    $('testResults').innerHTML = `<p class="bad-text">${esc(e.message)}</p>`;
  }
}
function openCreateAccount(){
  closeMenu();
  openModal(`<h3>Create account</h3>
    <input id="newUser" placeholder="Username" autocomplete="off">
    <input id="newPass" type="password" placeholder="Password" autocomplete="new-password">
    <button class="btn buy" onclick="createAccountFromMenu()">Create account</button>
    <p class="muted" style="text-align:center">Any username and password can be used.</p>`);
}
async function createAccountFromMenu(){
  try{
    await api('/api/admin/users', {username:$('newUser').value.trim(), password:$('newPass').value});
    closeModal(); toast('Account created'); if(state.view === 'admin') loadAdmin();
  }catch(e){ toast(e.message); }
}

/* ---------- login ---------- */
function openModal(html){ $('sheet').innerHTML = html; $('modal').classList.remove('hidden'); }
function closeModal(){ $('modal').classList.add('hidden'); }
function openLogin(){
  openModal(`<h3>Log in</h3>
    <input id="au" placeholder="Username" autocomplete="username">
    <input id="ap" type="password" placeholder="Password" autocomplete="current-password">
    <button class="btn buy" onclick="submitLogin()">Log in</button>
    <p class="muted" style="text-align:center">Accounts are created by the store admin.</p>`);
}
async function submitLogin(){
  try{
    state.me = await api('/api/login', {username:$('au').value.trim(), password:$('ap').value});
    closeModal(); renderAuth(); await loadOrders(); await loadAdmin(); await loadWebhook(); await loadPublicStatus();
    if(state.me.role==='admin') showView('admin');
    toast(state.me.role==='admin' ? 'Welcome, admin' : 'Welcome, ' + state.me.username);
    const pending = state.pendingBuy; state.pendingBuy = null;
    if(pending && isAccount() && state.checkout && state.checkout.id === pending) renderCheckout();
  }catch(e){ toast(e.message); }
}
async function logout(){
  await api('/api/logout', {}); state.me = {role:null}; state.view = 'store'; state.checkout = null; renderCheckout(); renderAuth(); toast('Logged out');
}

/* ---------- start ---------- */
(async function init(){
  if(PREVIEW) document.body.insertAdjacentHTML('afterbegin','<div class="preview-bar">PREVIEW · sample data, nothing is saved · log in as "admin" for the admin panel, or buyer1 / seller1</div>');
  try{
    state.me = await api('/api/me');
    if(state.me.role === 'admin') state.view = 'admin';
    await loadPublicStatus(); await loadStore(); renderAuth(); await loadOrders(); await loadAdmin(); await loadWebhook();
  }catch(e){ toast(e.message); }
})();
</script>
</body>
</html>
'''

try:
    init_db()
except Exception as exc:  # the app still starts; the error shows on requests until the database is reachable
    app.logger.error('init_db failed: %s', exc)

if __name__ == '__main__':
    app.run(debug=False, port=int(os.environ.get('PORT', 5000)))
