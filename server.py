"""
SML-App Flask server
Directory layout:
  server.py
  index.html / measurements.html / job-plot.html / setup.html
  data/views.json   ← auto-created
  data/jobs.json    ← auto-created
  input/            ← uploaded time-series CSVs
  jobs/             ← SML measurement CSVs (dropped here by pipeline)
"""
import sys, json, os, uuid, csv, re, configparser, io, threading, time, shutil, logging, gzip
from datetime import datetime, timezone, timedelta
from pathlib import Path
from werkzeug.exceptions import HTTPException
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

#
# Cognito auth — required. Password is never written to disk; it lives in
# the OS keychain, looked up by (KEYRING_SERVICE, COGNITO_USERNAME) at auth time.
try:
    import keyring          # OS keychain (Windows Credential Manager / macOS Keychain)
except Exception:
    keyring = None
try:
    from pycognito import Cognito
except Exception:
    Cognito = None
try:
    # Raised by Cognito.authenticate() when the user is in FORCE_CHANGE_PASSWORD
    # state (default for admin-created users, and what an admin-triggered mass
    # password reset — e.g. after a security incident — puts existing users into).
    # NOTE: verify this exists in the pinned pycognito version; the except-Exception
    # fallback below still catches the failure, just without the specific handling.
    from pycognito.exceptions import ForceChangePasswordException
except Exception:
    ForceChangePasswordException = None

# ── Config ────────────────────────────────────────────────
_cfg = configparser.ConfigParser()
_cfg_path = Path(os.getcwd()) / 'sml-app.config' if getattr(sys, 'frozen', False) \
            else Path(__file__).parent / 'sml-app.config'
_cfg.read(_cfg_path)

def cfg(section, key, fallback=''):
    return _cfg.get(section, key, fallback=fallback)

CUSTID         = cfg('identity', 'custid',         fallback='')
EMAIL          = cfg('identity', 'email',           fallback='')

# Cognito identity — populated by the setup wizard.
COGNITO_USERNAME  = cfg('identity', 'cognito_username',  fallback='')
COGNITO_REGION    = cfg('identity', 'cognito_region',    fallback='us-east-1')
USER_POOL_ID      = cfg('identity', 'user_pool_id',      fallback='')
CLIENT_ID         = cfg('identity', 'client_id',         fallback='')
IDENTITY_POOL_ID  = cfg('identity', 'identity_pool_id',  fallback='')
KEYRING_SERVICE   = 'SML-App'
INPUT_BUCKET   = cfg('storage',  'input_bucket',   fallback='customer.decision-machine.com')
OUTPUT_BUCKET  = cfg('storage',  'output_bucket',  fallback='output.customer.decision-machine.com')
WATCH_PATH     = cfg('storage',  'watch_path',     fallback='')
WATCH_INTERVAL = int(cfg('storage', 'watch_interval', fallback='30'))
AGENT_INTERVAL = int(cfg('storage', 'agent_interval', fallback='60'))

# Upgrade check — Lambda Function URL for the reused accept→fulfill pipeline.
# Shared across every customer (not per-region/per-customer like the Cognito
# fields above), so it's a hardcoded fallback here rather than something
# baked into each build's sml-app.config individually — same convention as
# INPUT_BUCKET/OUTPUT_BUCKET. The [upgrade] override still exists for local
# testing against a different function.
UPGRADE_TRIGGER_URL = cfg('upgrade', 'trigger_url',
                           fallback='https://47d76vlmi5lw3oaltus6plfaou0xptgd.lambda-url.us-east-1.on.aws/')

# ── boto3 session — Cognito federated credentials ─────
# Lazy: no AWS/Cognito call happens at startup. The session is only
# established the first time something actually needs AWS access (TSU
# balance check, job submit, TSU request, or the background S3 agent's
# next poll) — and re-established automatically once the cached
# credentials are within 5 minutes of expiring.
_boto_session  = None
_creds_expiry  = None   # datetime (UTC) the current _boto_session's creds expire
_cognito_obj   = None   # cached pycognito Cognito instance — holds the refresh_token so we
                        # don't have to touch the keychain/password on every renewal
_password_change_required = False  # set when Cognito returns NEW_PASSWORD_REQUIRED —
                                    # e.g. an admin-forced reset (default password, or a
                                    # mass reset after a security incident). Cleared once
                                    # the customer sets a new password via the dashboard.

_EXPIRY_BUFFER = timedelta(minutes=5)

# Guards _boto_session/_creds_expiry/_cognito_obj. Both the S3 agent and the file
# watcher run as background threads and call get_boto_session() independently of
# — and concurrently with — foreground Flask request handlers. Without this lock,
# one thread's authenticate()-in-progress Cognito object can be reset out from
# under it by another thread's failure handler mid-call, surfacing as either a
# None id_token (Logins parameter validation error) or an outright
# "'NoneType' object has no attribute 'id_token'" — both observed in practice.
_cognito_lock = threading.Lock()


class PasswordChangeRequiredError(RuntimeError):
    """Raised when Cognito reports FORCE_CHANGE_PASSWORD for this user. Resolved via
    POST /api/auth/change-password, not by retrying authentication with the old password."""
    pass


class CustidMismatchError(RuntimeError):
    """Raised when sml-app.config's custid doesn't match the authoritative
    custom:custid attribute on the authenticated user's Cognito profile.
    Treated as blocking wherever it's raised — never log-and-continue."""
    pass


def _cognito_get_password():
    if keyring is None:
        raise RuntimeError('keyring package not installed')
    if not COGNITO_USERNAME:
        raise RuntimeError('cognito_username not set in sml-app.config — run the setup wizard')
    pw = keyring.get_password(KEYRING_SERVICE, COGNITO_USERNAME)
    if not pw:
        raise RuntimeError(
            f'No password found in OS keychain for {COGNITO_USERNAME}. '
            f'Run the setup wizard to store it.'
        )
    return pw


def _cognito_id_token(force_password=False):
    """Return a fresh Cognito ID token, refreshing via refresh_token when possible
    and only falling back to a full SRP (password) login when necessary."""
    global _cognito_obj, _password_change_required
    if Cognito is None:
        raise RuntimeError('pycognito package not installed')
    if not (USER_POOL_ID and CLIENT_ID and COGNITO_USERNAME):
        raise RuntimeError('user_pool_id, client_id, and cognito_username must be set in sml-app.config — run the setup wizard')

    if _cognito_obj is not None and not force_password:
        try:
            _cognito_obj.renew_access_token()
            logging.info('Cognito: renewed tokens via refresh_token')
            return _cognito_obj.id_token
        except Exception as e:
            logging.warning(f'Cognito: refresh_token renewal failed, falling back to password auth: {e}')

    password = _cognito_get_password()
    _cognito_obj = Cognito(
        USER_POOL_ID, CLIENT_ID,
        user_pool_region=COGNITO_REGION,
        username=COGNITO_USERNAME,
    )
    try:
        _cognito_obj.authenticate(password=password)
    except Exception as e:
        is_password_change = (
            (ForceChangePasswordException is not None and isinstance(e, ForceChangePasswordException))
            or 'NEW_PASSWORD_REQUIRED' in str(e)
        )
        if is_password_change:
            _password_change_required = True
            logging.warning(f'Cognito: {COGNITO_USERNAME} must set a new password before authenticating '
                             f'(FORCE_CHANGE_PASSWORD — admin reset or first login with a default password)')
            raise PasswordChangeRequiredError(
                'Cognito requires a new password for this account. Set one from the dashboard.'
            ) from e
        raise
    _password_change_required = False
    logging.info(f'Cognito: authenticated {COGNITO_USERNAME} via SRP')
    return _cognito_obj.id_token


def _cognito_federated_credentials(id_token):
    """Exchange a Cognito User Pool ID token for scoped temporary AWS credentials
    via the Identity Pool. custid-scoping is enforced on the IAM role attached
    to the identity pool's authenticated role via principal tags (ABAC)."""
    import boto3
    if not IDENTITY_POOL_ID:
        raise RuntimeError('identity_pool_id not set in sml-app.config — run the setup wizard')
    logins_key = f'cognito-idp.{COGNITO_REGION}.amazonaws.com/{USER_POOL_ID}'
    ci = boto3.client('cognito-identity', region_name=COGNITO_REGION)
    identity_id = ci.get_id(
        IdentityPoolId=IDENTITY_POOL_ID,
        Logins={logins_key: id_token},
    )['IdentityId']
    creds = ci.get_credentials_for_identity(
        IdentityId=identity_id,
        Logins={logins_key: id_token},
    )['Credentials']
    return creds  # {'AccessKeyId', 'SecretKey', 'SessionToken', 'Expiration'}


def get_boto_session():
    global _boto_session, _creds_expiry
    with _cognito_lock:
        now_dt = datetime.now(timezone.utc)
        if _boto_session is not None and now_dt < _creds_expiry - _EXPIRY_BUFFER:
            return _boto_session

        try:
            id_token = _cognito_id_token()
            creds    = _cognito_federated_credentials(id_token)
            _boto_session = __import__('boto3').Session(
                aws_access_key_id     = creds['AccessKeyId'],
                aws_secret_access_key = creds['SecretKey'],
                aws_session_token     = creds['SessionToken'],
            )
            _creds_expiry = creds['Expiration']
            logging.info(f'boto3: obtained Cognito-federated credentials for {COGNITO_USERNAME}, '
                         f'expiring {_creds_expiry.isoformat()}')
        except Exception as e:
            logging.error(f'Cognito authentication failed: {e}')
            # Force a clean password re-auth on the next attempt rather than
            # repeatedly trying a possibly-stale refresh_token.
            _cognito_obj_reset()
            raise

        return _boto_session


def _cognito_obj_reset():
    global _cognito_obj
    _cognito_obj = None


def _verify_custid_matches_cognito():
    """Confirm sml-app.config's custid matches the authoritative custom:custid
    attribute on the authenticated user's Cognito profile. Call this only after
    get_boto_session() has just succeeded (so _cognito_obj holds a fresh
    access_token) — it does not itself trigger authentication.

    Raises CustidMismatchError on any mismatch, missing attribute, or lookup
    failure. Callers must treat that as blocking: no file should reach S3 if
    this raises.
    """
    import boto3
    with _cognito_lock:
        access_token = getattr(_cognito_obj, 'access_token', None)
    if not access_token:
        raise CustidMismatchError('No active Cognito session — cannot verify custid.')

    idp = boto3.client('cognito-idp', region_name=COGNITO_REGION)
    try:
        resp = idp.get_user(AccessToken=access_token)
    except Exception as e:
        logging.error(f'custid verification: failed to fetch Cognito user attributes: {e}')
        raise CustidMismatchError(f'Could not verify custid against Cognito: {e}') from e

    attrs = {a['Name']: a['Value'] for a in resp.get('UserAttributes', [])}
    cognito_custid = attrs.get('custom:custid', '')

    if not cognito_custid:
        raise CustidMismatchError(
            'This Cognito account has no custom:custid attribute set. Contact support.'
        )
    if cognito_custid != CUSTID:
        logging.error(
            f'custid mismatch: sml-app.config has "{CUSTID}" but the Cognito profile for '
            f'{COGNITO_USERNAME} has "{cognito_custid}"'
        )
        raise CustidMismatchError(
            f'custid mismatch: this app is configured for custid "{CUSTID}" but your '
            f'Cognito account is registered to "{cognito_custid}". Request a new build '
            f'with the correct account, or contact support if this persists.'
        )
    return cognito_custid

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')


import sys

# When frozen by PyInstaller, launcher.py has already chdir'd to the .exe
# directory. Resolve BASE from cwd so data/, input/, jobs/ land next to the exe.
BASE  = Path(os.getcwd()) if getattr(sys, 'frozen', False) else Path(__file__).parent
DATA    = BASE / 'data'
INPUT   = BASE / 'input'
JOBS    = BASE / 'jobs'
ARCHIVE = BASE / 'archive'
ERRORS  = BASE / 'errors'
for d in (DATA, INPUT, JOBS, ARCHIVE, ERRORS): d.mkdir(exist_ok=True)

# Resolve WATCH_PATH against BASE so relative paths always land next to the exe
if WATCH_PATH:
    WATCH_PATH = str(BASE / WATCH_PATH)

VIEWS_FILE   = DATA / 'views.json'


def read_json(path, default):
    try: return json.loads(path.read_text()) if path.exists() else default
    except: return default

def write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2))

def now(): return datetime.now(timezone.utc).isoformat()
def find(lst, id_): return next((x for x in lst if x.get('id') == id_), None)

app = Flask(__name__)

# ── HTTP errors ───────────────────────────────────────
# Werkzeug has no class for 402, so abort(402, ...) raised LookupError and the user got a
# bare 500. Register it. API errors are returned as {"error": message} JSON, which is what
# the dashboard's error handling reads (data.error); pages keep the default HTML response.
class PaymentRequired(HTTPException):
    code = 402
    description = 'Payment required.'
app.aborter.mapping.setdefault(402, PaymentRequired)

@app.errorhandler(HTTPException)
def api_http_error(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': e.description or e.name}), e.code
    return e


# ── Static ────────────────────────────────────────────
@app.route('/')
def root():
    # Local features (Views, measurements, file management) don't need custid/email/Cognito
    # at all, so the dashboard is always the landing page. AWS-touching actions surface
    # their own auth problems when actually attempted — see /api/submit-sml, /api/tsu/*.
    return send_from_directory(BASE, 'index.html')

@app.route('/<page>.html')
def pages(page):
    allowed = {'index', 'measurements', 'job-plot', 'dm-plot', 'pdfs-table', 'supply-table', 'setup'}
    if page not in allowed:
        abort(404)
    return send_from_directory(BASE, f'{page}.html')

# ── Cognito region map ────────────────────────────────
# cognito-regions.json ships with the bundle (refreshed every launch, like the
# HTML — see launcher.py) and maps a region code to that region's pool/client/
# identity-pool IDs. The browser only ever sees region codes + display labels;
# /api/setup resolves the actual AWS resource IDs itself, server-side, so a
# customer's form submission can't be tampered with to point at a different
# region's (or another customer's) Cognito resources.
REGIONS_FILE = BASE / 'cognito-regions.json'

def _load_region_map():
    return read_json(REGIONS_FILE, {})

@app.route('/api/regions')
def get_regions():
    """Region codes + labels only — never the underlying pool/client/identity IDs."""
    regions = _load_region_map()
    return jsonify([
        {'code': code, 'label': info.get('label', code)}
        for code, info in regions.items()
    ])

# ── Setup wizard ──────────────────────────────────────
@app.route('/api/setup', methods=['POST'])
def save_setup():
    """Seed the OS keychain with the Cognito password for this build's
    already-provisioned identity. custid/email/cognito_username/cognito_region/
    user_pool_id/client_id/identity_pool_id are baked into sml-app.config at
    build time (build.bat, per the SML-Training provisioning handoff — see
    Authentication & Access in CLAUDE-architecture.md) — this endpoint never
    asks for or writes any of them, only the password, which is never written
    to disk."""
    if not (CUSTID and COGNITO_USERNAME and USER_POOL_ID and CLIENT_ID and IDENTITY_POOL_ID):
        abort(500, 'This build is not provisioned — sml-app.config is missing identity fields. '
                    'Request a new build rather than entering these details manually.')
    if keyring is None:
        abort(500, 'keyring package not installed on this build — cannot store password securely')

    b        = request.get_json(force=True)
    password = b.get('password', '')
    if not password: abort(400, 'password is required')

    try:
        keyring.set_password(KEYRING_SERVICE, COGNITO_USERNAME, password)
    except Exception as e:
        abort(500, f'Failed to store password in OS keychain: {e}')
    logging.info(f'Setup wizard: stored Cognito password in OS keychain for {COGNITO_USERNAME}')

    return jsonify({'status': 'ok', 'custid': CUSTID})

# ── Config endpoint ───────────────────────────────────
@app.route('/api/config')
def get_config():
    return jsonify({'custid': CUSTID, 'email': EMAIL})

# ── Auth status ───────────────────────────────────────
# Exercises get_boto_session() (cheap once cached — only does real work when
# credentials are missing/expired) so the dashboard can show a persistent
# warning banner if Cognito auth is failing, rather than only surfacing as
# a confusing null TSU balance or a failed job submit.
@app.route('/api/auth/status')
def get_auth_status():
    try:
        get_boto_session()
        return jsonify({'ok': True, 'password_change_required': False})
    except PasswordChangeRequiredError as e:
        # Don't retry auth here — surface distinctly so the dashboard can show
        # a "set new password" form instead of a generic failure banner.
        return jsonify({'ok': False, 'password_change_required': True, 'error': str(e)})
    except Exception as e:
        logging.error(f'Auth status check failed: {e}')
        return jsonify({'ok': False, 'password_change_required': False, 'error': str(e)})


@app.route('/api/auth/change-password', methods=['POST'])
def change_password():
    """Complete a Cognito FORCE_CHANGE_PASSWORD challenge (admin-set default
    password, or an admin-triggered mass reset — e.g. after a security incident)
    using the customer's own chosen new password. Uses the still-valid old
    password from the keychain — the customer doesn't need to know or re-enter it."""
    global _password_change_required, _boto_session, _creds_expiry

    b = request.get_json(force=True)
    new_password = b.get('new_password', '')
    if not new_password:
        abort(400, 'new_password is required')
    if not (USER_POOL_ID and CLIENT_ID and COGNITO_USERNAME):
        abort(400, 'Cognito is not configured — run the setup wizard')

    old_password = _cognito_get_password()

    import boto3
    idp = boto3.client('cognito-idp', region_name=COGNITO_REGION)
    try:
        resp = idp.initiate_auth(
            ClientId=CLIENT_ID,
            AuthFlow='USER_PASSWORD_AUTH',
            AuthParameters={'USERNAME': COGNITO_USERNAME, 'PASSWORD': old_password},
        )
    except Exception as e:
        abort(502, f'Could not reach Cognito to start the password change: {e}')

    if resp.get('ChallengeName') != 'NEW_PASSWORD_REQUIRED':
        # Nothing pending — the account may have already been changed by another means.
        _password_change_required = False
        abort(409, 'No password change is currently required for this account.')

    try:
        idp.respond_to_auth_challenge(
            ClientId=CLIENT_ID,
            ChallengeName='NEW_PASSWORD_REQUIRED',
            Session=resp['Session'],
            ChallengeResponses={'USERNAME': COGNITO_USERNAME, 'NEW_PASSWORD': new_password},
        )
    except idp.exceptions.InvalidPasswordException as e:
        abort(400, f"Password doesn't meet the account's password policy: {e}")
    except Exception as e:
        abort(500, f'Failed to set new password: {e}')

    # New password is now permanent in Cognito — persist it locally and force
    # a clean re-authentication on the next AWS call.
    try:
        keyring.set_password(KEYRING_SERVICE, COGNITO_USERNAME, new_password)
    except Exception as e:
        # Cognito-side change already succeeded; a keychain write failure here
        # would otherwise leave the app authenticating with a password that no
        # longer works, with no way to recover except re-running setup.
        abort(500, f'Password was changed in Cognito but could not be saved locally: {e}. '
                    f'Re-run the setup wizard with the new password.')

    _password_change_required = False
    _cognito_obj_reset()
    _boto_session = None
    _creds_expiry = None
    logging.info(f'Password changed for {COGNITO_USERNAME}')
    return jsonify({'status': 'ok'})

# ── Trail progress ────────────────────────────────────
TRAIL_PROGRESS_FILE = DATA / 'trail_progress.json'

@app.route('/api/trail', methods=['GET'])
def get_trail():
    """Return current trail progress."""
    return jsonify(read_json(TRAIL_PROGRESS_FILE, {}))

@app.route('/api/trail', methods=['POST'])
def save_trail():
    """Save trail progress."""
    b = request.get_json(force=True)
    write_json(TRAIL_PROGRESS_FILE, b)
    logging.info(f'Trail progress saved: {b}')
    return jsonify({'status': 'ok'})

# ── TSU ───────────────────────────────────────────────
TSU_BALANCES_TABLE = 'tsu_balances'

def get_tsu_balance_from_dynamo():
    """Read current TSU balance from DynamoDB. Returns int or None.
    Lets PasswordChangeRequiredError propagate — the route surfaces that distinctly
    rather than folding it into a plain null balance."""
    if not CUSTID:
        return None
    try:
        dynamodb = get_boto_session().resource('dynamodb', region_name='us-east-1')
        response = dynamodb.Table(TSU_BALANCES_TABLE).get_item(Key={'custid': CUSTID})
        item     = response.get('Item')
        if item and 'balance' in item:
            return int(item['balance'])
        return None
    except PasswordChangeRequiredError:
        raise
    except Exception as e:
        logging.error(f'TSU balance lookup failed: {e}', exc_info=True)
        return None

@app.route('/api/tsu/balance')
def get_tsu_balance():
    try:
        balance = get_tsu_balance_from_dynamo()
        return jsonify({'balance': balance, 'email': EMAIL, 'password_change_required': False})
    except PasswordChangeRequiredError as e:
        # Still 200 — this is a passive display endpoint, not an action. The dashboard
        # shows the password-change prompt only if the customer then tries to act on it.
        return jsonify({'balance': None, 'email': EMAIL, 'password_change_required': True, 'error': str(e)})

@app.route('/api/tsu/request', methods=['POST'])
def request_tsu():
    """Upload a TSU request file to S3 OnDemand/ to trigger Stripe invoice."""
    b        = request.get_json(force=True)
    quantity = int(b.get('quantity', 0))
    if quantity <= 0: abort(400, 'quantity must be positive')
    if not CUSTID:    abort(400, 'custid not configured')
    if not EMAIL:     abort(400, 'email not configured in sml-app.config')
    timestr  = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    filename = f'TSURequest_{CUSTID}_{timestr}.txt'
    content  = (
        f'[Request]\n'
        f'custid   = {CUSTID}\n'
        f'quantity = {quantity}\n'
        f'email    = {EMAIL}\n\n'
        f'[Billing]\n'
        f'; Additional Stripe fields to be added\n'
    )
    try:
        s3 = get_boto_session().client('s3')
        s3.put_object(
            Bucket=INPUT_BUCKET,
            Key=f'OnDemand/{filename}',
            Body=content.encode('utf-8'),
            ACL='bucket-owner-full-control'
        )
    except PasswordChangeRequiredError as e:
        return jsonify({'error': str(e), 'password_change_required': True}), 401
    except Exception as e:
        logging.error(f'TSU request upload failed: {e}', exc_info=True)
        return jsonify({'error': f'S3 upload failed: {str(e)}'}), 500
    return jsonify({'filename': filename, 'quantity': quantity, 'email': EMAIL}), 200

# ── Upgrade check ──────────────────────────────────────
# dm-registrations is the same table the accept→fulfill registration pipeline
# already writes (sml_app_fulfilled_at, status, etc.) — see CLAUDE-architecture.md.
# upgrade_available is a plain per-custid boolean an operator flips on to
# target a rollout by region/platform; this app only ever reads and, on
# request, asks a Lambda to clear it and re-trigger fulfill.
REGISTRATIONS_TABLE = 'dm-registrations'

def get_upgrade_flag_from_dynamo():
    """Read this custid's upgrade_available flag from dm-registrations.
    Returns bool. Lets PasswordChangeRequiredError propagate, same pattern
    as get_tsu_balance_from_dynamo()."""
    if not CUSTID:
        return False
    try:
        dynamodb = get_boto_session().resource('dynamodb', region_name='us-east-1')
        response = dynamodb.Table(REGISTRATIONS_TABLE).get_item(Key={'custid': CUSTID})
        item     = response.get('Item')
        return bool(item and item.get('upgrade_available') is True)
    except PasswordChangeRequiredError:
        raise
    except Exception as e:
        logging.error(f'Upgrade flag lookup failed: {e}', exc_info=True)
        return False

@app.route('/api/upgrade/status')
def get_upgrade_status():
    try:
        available = get_upgrade_flag_from_dynamo()
        return jsonify({'upgrade_available': available, 'password_change_required': False})
    except PasswordChangeRequiredError as e:
        # Still 200 — passive display endpoint, same convention as /api/tsu/balance.
        return jsonify({'upgrade_available': False, 'password_change_required': True, 'error': str(e)})

@app.route('/api/upgrade/request', methods=['POST'])
def request_upgrade():
    """Ask the upgrade-trigger Lambda to re-emit the same EventBridge event
    accept already emits on registration, so fulfill rebuilds this custid's
    package unmodified. The Lambda re-validates upgrade_available itself —
    this route just gets a Cognito-authenticated request there and surfaces
    a clear error if the build isn't configured for it yet."""
    if not CUSTID:
        abort(400, 'custid not configured')
    if not UPGRADE_TRIGGER_URL:
        abort(500, 'Upgrade trigger endpoint not configured for this build.')

    try:
        get_boto_session()          # ensures a fresh Cognito session
        with _cognito_lock:
            access_token = getattr(_cognito_obj, 'access_token', None)
        if not access_token:
            raise RuntimeError('No active Cognito session — cannot authorize the upgrade request.')
    except PasswordChangeRequiredError as e:
        return jsonify({'error': str(e), 'password_change_required': True}), 401
    except Exception as e:
        abort(502, f'Could not reach Cognito to authorize the upgrade request: {e}')

    import urllib.request, urllib.error
    req = urllib.request.Request(
        UPGRADE_TRIGGER_URL,
        method='POST',
        headers={'Authorization': f'Bearer {access_token}', 'Content-Type': 'application/json'},
        data=json.dumps({'custid': CUSTID}).encode('utf-8'),
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', errors='ignore')
        try:
            detail = json.loads(detail).get('error', detail)
        except Exception:
            pass
        abort(e.code if e.code in app.aborter.mapping else 502, detail or 'Upgrade request failed')
    except Exception as e:
        abort(502, f'Could not reach the upgrade service: {e}')

    logging.info(f'Upgrade requested for custid={CUSTID}')
    return jsonify(body)


@app.route('/api/views', methods=['GET'])
def get_views():
    views = read_json(VIEWS_FILE, [])
    # Backfill slug for views created before slug field was added
    changed = False
    for v in views:
        if not v.get('slug'):
            v['slug'] = re.sub(r'[^a-z0-9]', '', v.get('title','').lower())
            changed = True
    if changed:
        write_json(VIEWS_FILE, views)
    return jsonify(views)

@app.route('/api/views', methods=['POST'])
def create_view():
    b = request.get_json(force=True)
    title, category = b.get('title','').strip(), b.get('category','').strip()
    if not title or not category: abort(400)
    slug = b.get('slug','').strip() or re.sub(r'[^a-z0-9]', '', title.lower())
    views = read_json(VIEWS_FILE, [])
    v = {'id':'view-'+uuid.uuid4().hex[:10], 'title':title, 'slug':slug,
         'category':category, 'notes':b.get('notes','').strip(),
         'createdAt':now(), 'series':[]}
    views.insert(0, v); write_json(VIEWS_FILE, views)
    return jsonify(v), 201

@app.route('/api/views/<vid>', methods=['PUT'])
def update_view(vid):
    b = request.get_json(force=True)
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    for f in ('title','category','notes','slug'): 
        if f in b: v[f] = b[f].strip()
    # Re-derive slug if title changed but no explicit slug provided
    if 'title' in b and 'slug' not in b:
        v['slug'] = re.sub(r'[^a-z0-9]', '', v['title'].lower())
    write_json(VIEWS_FILE, views); return jsonify(v)

@app.route('/api/views/<vid>', methods=['DELETE'])
def delete_view(vid):
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    for s in v.get('series',[]): 
        (INPUT / s.get('filename','')).unlink(missing_ok=True)
    write_json(VIEWS_FILE, [x for x in views if x['id'] != vid])
    return '', 204

# ── Series ────────────────────────────────────────────
# ── Units of measure ──────────────────────────────────
# Units belong to the uploaded dataset (one entry in views.json). Either the text the
# user typed, kept exactly as written, or "mixed" (the columns have different units).
# Used only inside SML-App to label plots; never sent to AWS or put in filenames.
def clean_units(units, mixed):
    mixed = str(mixed).strip().lower() in ('1', 'true', 'yes', 'on')
    units = '' if mixed else str(units or '').strip()[:60]
    return units, mixed

@app.route('/api/views/<vid>/series/<sid>/units', methods=['PUT'])
def set_series_units(vid, sid):
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    s = find(v['series'], sid)
    if not s: abort(404)
    b = request.get_json(silent=True) or {}
    s['units'], s['mixed'] = clean_units(b.get('units', ''), b.get('mixed', False))
    write_json(VIEWS_FILE, views)
    return jsonify({'units': s['units'], 'mixed': s['mixed']})

@app.route('/api/views/<vid>/series', methods=['POST'])
def upload_series(vid):
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    if 'file' not in request.files: abort(400)
    f = request.files['file']
    header = request.form.get('header','').strip()
    stored = uuid.uuid4().hex[:8] + '_' + Path(f.filename).name
    dest = INPUT / stored; f.save(str(dest))
    try: meta = parse_csv_meta(dest)
    except ValueError as e: dest.unlink(missing_ok=True); abort(400, str(e))
    if not header: header = ','.join(meta['headers'][1:])
    units, mixed = clean_units(request.form.get('units',''), request.form.get('mixed',''))
    s = {'id':'series-'+uuid.uuid4().hex[:10], 'name':Path(f.filename).name,
         'filename':stored, 'header':header, 'uploadedAt':now(),
         'headers':meta['headers'], 'dateRange':meta['dateRange'],
         'length':meta['length'], 'units':units, 'mixed':mixed}
    v['series'].append(s); write_json(VIEWS_FILE, views)
    resp = jsonify(s)
    if meta.get('warning'):
        resp.headers['X-Warning'] = meta['warning']
    return resp, 201

@app.route('/api/views/<vid>/series/<sid>', methods=['DELETE'])
def delete_series(vid, sid):
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    s = find(v['series'], sid)
    if not s: abort(404)
    (INPUT / s.get('filename','')).unlink(missing_ok=True)
    v['series'] = [x for x in v['series'] if x['id'] != sid]
    write_json(VIEWS_FILE, views); return '', 204

@app.route('/api/views/<vid>/series/<sid>/csv')
def get_series_csv(vid, sid):
    views = read_json(VIEWS_FILE, [])
    v = find(views, vid)
    if not v: abort(404)
    s = find(v['series'], sid)
    if not s: abort(404)
    p = INPUT / s['filename']
    if not p.exists(): abort(404)
    return send_file(str(p), mimetype='text/csv')

# ── Job files (direct directory scan) ────────────────
def parse_jobfile(filename):
    """Parse output filenames: {custid}_{slug}_{process}_{descriptor}.csv
    Returns dict with custid, slug, process, descriptor, is_pdfs, is_sml, parsed.
    """
    stem  = Path(filename).stem
    parts = stem.split('_')
    if len(parts) >= 3:
        custid     = parts[0]
        slug       = parts[1]
        process    = parts[2]
        descriptor = '_'.join(parts[3:]) if len(parts) > 3 else ''
        parsed     = True
    else:
        custid = slug = process = descriptor = ''
        parsed = False
    return {
        'custid':     custid,
        'slug':       slug,
        'process':    process,
        'descriptor': descriptor,
        'is_pdfs':    process in ('pdfs', 'interaction', 'corr', 'forecast', 'supply'),
        'is_sml':     process not in ('pdfs', 'interaction', 'corr', 'forecast', 'supply', '', 'unknown'),
        'parsed':     parsed,
    }

@app.route('/api/jobfiles')
def list_jobfiles():
    views     = read_json(VIEWS_FILE, [])
    # Backfill: views created before slug field use title-derived slug
    slug_map  = {}
    for v in views:
        slug = v.get('slug','').strip()
        if not slug:
            slug = re.sub(r'[^a-z0-9]', '', v.get('title','').lower())
        if slug:
            slug_map[slug] = v['id']
    views_by_id = {v['id']: v for v in views}
    def units_for(view_id, descriptor):
        # The output descriptor starts with the uploaded series' file name (without .csv);
        # take the longest such match.
        best = None
        for sr in (views_by_id.get(view_id) or {}).get('series', []):
            stem = Path(sr.get('name', '')).stem
            if stem and descriptor.startswith(stem) and (best is None or len(stem) > len(Path(best['name']).stem)):
                best = sr
        return ((best or {}).get('units', ''), bool((best or {}).get('mixed', False)))
    files = []
    for p in sorted(JOBS.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() == '.csv':
            info = parse_jobfile(p.name)
            _u, _m = units_for(slug_map.get(info['slug']), info['descriptor'])
            files.append({
                'units':         _u,
                'mixed':         _m,
                'filename':      p.name,
                'is_pdfs':       info['is_pdfs'],
                'is_sml':        info['is_sml'],
                'parsed':        info['parsed'],
                'slug':          info['slug'],
                'process':       info['process'],
                'descriptor':    info['descriptor'],
                'custid':        info['custid'],
                'view_id':       slug_map.get(info['slug'], None),
                'modifiedAt':    datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat()
            })
    return jsonify(files)

# Headers injected at serve time — Lambda output files have no header row
JOBFILE_HEADERS = {
    'binary': 'Symbol,TS,value,p+,p-,energy,power,resistance,noise,T,FE,therm_p+,therm_p-',
    'units':  'Symbol,TS,value,momentum,energy,free energy,free entropy,temperature,expected demand,expected E,delta demand',
    'supply': 'Symbol,TS,value,s1_actual,s1_optimal,s2_actual,s2_optimal',   # closed-circuit, 2 units (see get_jobfile_csv)
}

@app.route('/api/jobfiles/<filename>/csv')
def get_jobfile_csv(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    p = JOBS / filename
    if not p.exists() or not p.is_file(): abort(404)
    info   = parse_jobfile(filename)
    header = JOBFILE_HEADERS.get(info['process'])
    if info['process'] == 'supply':
        # Two layouts exist: closed circuit (7 columns: one actual/optimal pair per unit)
        # and the earlier open-circuit output (8 columns).
        with open(p, 'rb') as fh:
            ncols = fh.readline().count(b',') + 1
        if ncols == 8:
            header = 'Symbol,TS,value,momentum,energy,expected_demand,d_demand,suscep_demand'
        elif ncols >= 7 and ncols % 2 == 1:
            header = 'Symbol,TS,value,' + ','.join(f's{k//2+1}_{"actual" if k%2==0 else "optimal"}' for k in range(ncols-3))
    if header:
        raw  = p.read_bytes()
        data = (header + '\n').encode('utf-8') + raw
        return data, 200, {'Content-Type': 'text/csv'}
    return send_file(str(p), mimetype='text/csv')

@app.route('/api/jobfiles/<filename>/meta')
def serve_jobfile_meta(filename):
    """Serve companion .meta file for a job CSV — key=value plot overlay data."""
    if any(c in filename for c in ('/', '\\', '..')):
        abort(400, 'invalid filename')
    meta_name = re.sub(r'\.csv$', '.meta', filename, flags=re.IGNORECASE)
    if not meta_name.endswith('.meta'):
        meta_name = filename + '.meta'
    p = JOBS / meta_name
    if not p.exists():
        abort(404, f'Meta file not found: {meta_name}')
    return send_from_directory(str(JOBS), meta_name, mimetype='text/plain')


@app.route('/api/jobfiles/<filename>/delete', methods=['POST'])
def delete_jobfile(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    p = JOBS / filename
    if not p.exists(): abort(404)
    p.unlink()
    # Also remove from watch_path so the S3 agent never re-copies it
    if WATCH_PATH:
        wp = Path(WATCH_PATH) / filename
        wp.unlink(missing_ok=True)
    return '', 204

@app.route('/api/jobfiles/<filename>/archive', methods=['POST'])
def archive_jobfile(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    src = JOBS / filename
    if not src.exists(): abort(404)
    shutil.move(str(src), str(ARCHIVE / filename))
    if WATCH_PATH:
        (Path(WATCH_PATH) / filename).unlink(missing_ok=True)
    return '', 204

@app.route('/api/jobfiles/archive-all', methods=['POST'])
def archive_all_jobfiles():
    b = request.get_json(force=True)
    filenames = b.get('filenames', [])
    for filename in filenames:
        if '/' in filename or '\\' in filename or '..' in filename: continue
        src = JOBS / filename
        if src.exists():
            shutil.move(str(src), str(ARCHIVE / filename))
        if WATCH_PATH:
            (Path(WATCH_PATH) / filename).unlink(missing_ok=True)
    return '', 204

@app.route('/api/archivedfiles')
def list_archivedfiles():
    views    = read_json(VIEWS_FILE, [])
    slug_map = {}
    for v in views:
        slug = v.get('slug','').strip()
        if not slug:
            slug = re.sub(r'[^a-z0-9]', '', v.get('title','').lower())
        if slug:
            slug_map[slug] = v['id']
    files = []
    for p in sorted(ARCHIVE.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() == '.csv':
            info = parse_jobfile(p.name)
            files.append({
                'filename':   p.name,
                'is_pdfs':    info['is_pdfs'],
                'is_sml':     info['is_sml'],
                'parsed':     info['parsed'],
                'slug':       info['slug'],
                'process':    info['process'],
                'descriptor': info['descriptor'],
                'custid':     info['custid'],
                'view_id':    slug_map.get(info['slug'], None),
                'modifiedAt': datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat()
            })
    return jsonify(files)

@app.route('/api/archivedfiles/<filename>/delete', methods=['POST'])
def delete_archivedfile(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    p = ARCHIVE / filename
    if not p.exists(): abort(404)
    p.unlink()
    return '', 204

@app.route('/api/archivedfiles/<filename>/restore', methods=['POST'])
def restore_jobfile(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    # Compressed files are archival records — cannot be restored
    if (ARCHIVE / (filename + '.gz')).exists():
        abort(409, 'This file has been compressed for archival and cannot be restored.')
    src = ARCHIVE / filename
    if not src.exists(): abort(404)
    shutil.move(str(src), str(JOBS / filename))
    return '', 204

# ── Error files ───────────────────────────────────────
@app.route('/api/errorfiles')
def list_errorfiles():
    files = []
    for p in sorted(ERRORS.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() == '.txt' and p.name.startswith('ERROR_'):
            try:
                message = p.read_text(encoding='utf-8').strip()
            except Exception:
                message = ''
            files.append({
                'filename':   p.name,
                'message':    message,
                'modifiedAt': datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat()
            })
    return jsonify(files)

@app.route('/api/errorfiles/<filename>/delete', methods=['POST'])
def delete_errorfile(filename):
    if '/' in filename or '\\' in filename or '..' in filename: abort(400)
    p = ERRORS / filename
    if not p.exists(): abort(404)
    p.unlink()
    return '', 204

@app.route('/api/errorfiles/dismiss-all', methods=['POST'])
def dismiss_all_errorfiles():
    for p in ERRORS.iterdir():
        if p.is_file() and p.suffix.lower() == '.txt' and p.name.startswith('ERROR_'):
            p.unlink(missing_ok=True)
    return '', 204

# ── CSV validation ────────────────────────────────────
_INVALID_VALUES  = {'nan', 'inf', '-inf', '+inf'}
_NUM_RE = re.compile(r'^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$')   # same pattern as NUM_RE in index.html
_VALID_HEADER_RE = re.compile(r'^[A-Za-z0-9_ \-\.]+$')

# Timestamps are UTC. Accepted: YYYY-MM-DD, or YYYY-MM-DD[ T]H:MM[:SS] with optional trailing Z.
_TS_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?Z?)?$')

def _valid_timestamp(s):
    m = _TS_RE.match(s)
    if not m: return False
    y, mo, d, h, mi, sec = m.groups()
    try:
        datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0))
    except ValueError:
        return False
    return True

def parse_csv_meta(path):
    # NOTE: keep these rules identical to parseAndValidateCSV() in index.html.
    with open(path, newline='', encoding='utf-8-sig') as fh:
        rows = [r for r in csv.reader(fh) if any(c.strip() for c in r)]
    if len(rows) < 2: raise ValueError('Need header + at least one data row.')
    headers = [h.strip() for h in rows[0]]
    while headers and not headers[-1]: headers.pop()
    if len(headers) < 2: raise ValueError('Need at least date + one numeric column.')
    # Headers (skip col 0 — the date column): non-empty, plain characters only, no duplicates.
    # Units go in the Units field, not in the header.
    for n, h in enumerate(headers[1:], 2):
        if not h:
            raise ValueError(f'Column {n} has an empty header. Every column needs a name.')
        if not _VALID_HEADER_RE.match(h):
            bad_chars = ', '.join(sorted({c for c in h if not re.match(r'[A-Za-z0-9_ \-\.]', c)}))
            raise ValueError(f'Column header "{h}" contains characters that are not allowed: {bad_chars}. '
                             f'Use only letters, numbers, spaces, hyphens, underscores and dots. '
                             f'Put units in the Units field instead.')
    seen = set()
    for h in headers:
        if h in seen:
            raise ValueError(f'Duplicate column header "{h}". Each column needs a unique name.')
        seen.add(h)
    dates = []
    for i, row in enumerate(rows[1:], 2):
        d = row[0].strip() if row else ''
        if any(c.strip() for c in row[len(headers):]):
            raise ValueError(f'Row {i}: has more columns than the header ({len(headers)}). Remove the extra values or add headers.')
        if not _valid_timestamp(d):
            raise ValueError(f'Row {i}: invalid timestamp "{d}". Use YYYY-MM-DD or YYYY-MM-DD HH:MM:SS (UTC).')
        dates.append(d)
        # Check numeric columns for NaN, inf, and empty cells
        for j, col_name in enumerate(headers[1:], 1):
            val = row[j].strip() if j < len(row) else ''
            if val == '':
                raise ValueError(f'Row {i}, column "{col_name}": missing value. Fill or remove before uploading.')
            if val.lower() in _INVALID_VALUES or not _NUM_RE.match(val):
                raise ValueError(f'Row {i}, column "{col_name}": "{val}" is not a number. Fix or remove before uploading.')
    length = len(dates)
    warning = ''
    if length < 30:
        warning = f'This series has {length} timestamps. Units process requires a minimum of 30 for reliable results.'
    elif length < 100:
        warning = f'This series has {length} timestamps. Binary process requires a minimum of 100 for reliable results.'
    return {'headers': headers, 'dateRange': [dates[0], dates[-1]], 'length': length, 'warning': warning}


# ── Client-side encryption of uploads ──────────────────
# Time-series are encrypted before they leave this machine. A fresh AES-256-GCM key
# is made for every upload; that key is wrapped with the RSA public key below, and
# the wrapped key travels inside the file. Only the KMS key's private half (held by
# the processing Lambda's role) can unwrap it. The public key is not secret.
# Blob layout: b'SMLE1' | u16 wrapped_len | wrapped_key | 12-byte nonce | ciphertext+tag
# The upload's filename is bound in as authenticated data, so a blob cannot be
# renamed or swapped without failing decryption.
SML_UPLOAD_PUBLIC_KEY_PEM = b"""-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAjMYpCiWmvac76P49OgVY
1EJN1JZEM2A7IAFcmfkJX6jvzdui1OgZoRFVgp91AOWnE3H9A+yzJkajRL0A3auU
awb2bSFezdcUU4yi7IpwjhYnSm684Z64dz4lNi5qgZjmPcAuvu97rihFvodTfJhT
/HF47n67VDjnggSg7zOgzbx81oyW+YSFEFFp813L2jt096iccS0YlcRdZR9HAscR
RgnnHqlHk0CCfEevLhxcohnlXkRihFV5ZcOE4Eu9aS6uiVwsc1HJEpKVcNKX7Pv3
jGNMAh6itSpcfSXQztCBpl46jCdbJBDnvV6tQR7Dx0WvgR0l665fonvrrm7Ov/0C
twIDAQAB
-----END PUBLIC KEY-----
"""
SML_BLOB_MAGIC = b'SMLE1'

# Only these processes upload an encrypted data file. Everything else (binary/config_,
# units/measure_, pdfs_, interaction_, corr_, forecast_) uploads plaintext exactly as
# before, because their Lambdas have no decryption step. Add a process here only after
# its Lambda can decrypt (cryptography layer + DECRYPT_KEY_ID + key policy + decrypt_blob).
ENCRYPTED_PROCESSES = {'supply'}

def encrypt_blob(plaintext: bytes, aad: bytes) -> bytes:
    """Encrypt for upload. Raises on any problem — callers must never fall back to plaintext."""
    import struct
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    pub     = serialization.load_pem_public_key(SML_UPLOAD_PUBLIC_KEY_PEM)
    key     = AESGCM.generate_key(bit_length=256)
    nonce   = os.urandom(12)
    ct      = AESGCM(key).encrypt(nonce, plaintext, aad)
    wrapped = pub.encrypt(key, padding.OAEP(
        mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return SML_BLOB_MAGIC + struct.pack('>H', len(wrapped)) + wrapped + nonce + ct


# ── SML Job Submit ────────────────────────────────────────
@app.route('/api/submit-sml', methods=['POST'])
def submit_sml():
    """
    Accepts a job submission from the dashboard.
    Reads the data file from input/, generates the .ini, uploads both to S3.
    Data file first, .ini second (triggers Lambda).
    """
    try:
        pass  # boto3 available via get_boto_session()
    except ImportError:
        abort(500, 'boto3 not installed. Run: pip install boto3')

    b = request.get_json(force=True)
    series_filename = b.get('series_filename', '').strip()
    descriptor      = b.get('descriptor', '').strip()
    process         = b.get('process', '').strip()
    measurements    = b.get('measurements', '')
    slug            = b.get('slug', '').strip()
    custid          = CUSTID or b.get('custid', '').strip()

    if not series_filename: abort(400, 'series_filename required')
    if not descriptor:      abort(400, 'descriptor required')
    if process not in ('binary', 'units', 'pdfs', 'interaction', 'corr', 'forecast', 'supply'):
        abort(400, 'process must be binary, units, pdfs, interaction, corr, forecast, or supply')
    if not custid:          abort(400, 'custid not configured')

    # TSU balance guards
    try:
        balance = get_tsu_balance_from_dynamo()
    except PasswordChangeRequiredError as e:
        return jsonify({'error': str(e), 'password_change_required': True}), 401
    if balance is None:
        abort(402, 'No TSUs funded. Request TSUs before submitting jobs.')
    if balance < -100:
        abort(402, f'Account overdrawn by {abs(balance)} TSUs. Contact support to restore access.')

    # Locate data file
    data_path = None
    views = read_json(VIEWS_FILE, [])
    for v in views:
        for s in v.get('series', []):
            if s.get('filename') == series_filename:
                data_path = INPUT / series_filename
                if process == 'supply' and s.get('mixed'):
                    abort(400, 'Supply & Demand needs one set of units for every column; this series is marked Mixed.')
                break

    if not data_path or not data_path.exists():
        abort(404, f'Data file not found: {series_filename}')

    data_filename = f'{descriptor}.csv'

    horizon      = b.get('horizon', 18)

    # Build .ini content
    file_output = f'{OUTPUT_BUCKET}/{custid}'
    user_output = f'{custid}_{slug}_{process}' if slug else f'{custid}_{process}'
    if process == 'binary':
        ini_filename = f'config_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n\n'
        )
    elif process == 'units':
        ini_filename = f'measure_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n\n'
        )
    elif process == 'pdfs':
        ini_filename = f'pdfs_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n'
            f'ConfidenceLevel = 0.95\n\n'
        )
    elif process == 'interaction':
        ini_filename = f'interaction_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n\n'
        )
    elif process == 'corr':
        ini_filename = f'corr_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n\n'
        )
    elif process == 'supply':
        # Crumbs are required so SML Views can match supply outputs to their view.
        ini_filename = f'supply_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n\n'
        )
    else:  # forecast
        ini_filename = f'forecast_{descriptor}.ini'
        ini_content  = (
            f'[Default]\n'
            f'FileOutput = {file_output}\n'
            f'Measurements = {measurements}\n'
            f'Crumbs = {user_output}\n'
            f'Horizon = {horizon}\n\n'
        )

    # Verify custid against Cognito before anything touches S3. get_boto_session()
    # guarantees a fresh, valid _cognito_obj/access_token; _verify_custid_matches_cognito()
    # then confirms sml-app.config's custid matches the account's custom:custid attribute.
    try:
        get_boto_session()
        _verify_custid_matches_cognito()
    except PasswordChangeRequiredError as e:
        return jsonify({'error': str(e), 'password_change_required': True}), 401
    except CustidMismatchError as e:
        return jsonify({'error': str(e), 'custid_mismatch': True}), 403
    except Exception as e:
        abort(502, f'Could not reach Cognito to verify custid: {e}')

    # Upload to S3 — data file first (header stripped), .ini second
    try:
        s3 = get_boto_session().client('s3')

        # Step 1: data file — read local file, strip header row, upload
        with open(data_path, 'rb') as fh:
            raw = fh.read()
        # Strip BOM if present
        if raw[:3] == b'\xef\xbb\xbf':
            raw = raw[3:]
        # Drop first line (header)
        first_newline = raw.find(b'\n')
        data_no_header = raw[first_newline + 1:] if first_newline != -1 else raw

        # Encrypt only for processes whose Lambda can decrypt (ENCRYPTED_PROCESSES).
        # Fail closed for those: if encryption is unavailable the job is NOT
        # submitted — never send an encrypted-process time-series as plaintext.
        if process in ENCRYPTED_PROCESSES:
            try:
                upload_body = encrypt_blob(data_no_header, data_filename.encode('utf-8'))
            except Exception as e:
                logging.error(f'Upload encryption failed: {e}', exc_info=True)
                abort(500, 'Could not encrypt the data file, so the job was not submitted. '
                           'Please reinstall or upgrade SML-App.')
        else:
            upload_body = data_no_header

        s3.put_object(
            Bucket=INPUT_BUCKET,
            Key=f'OnDemand/{data_filename}',
            Body=upload_body,
            ACL='bucket-owner-full-control'
        )

        # Step 2: .ini file (triggers Lambda)
        s3.put_object(
            Bucket=INPUT_BUCKET,
            Key=f'OnDemand/{ini_filename}',
            Body=ini_content.encode('utf-8'),
            ACL='bucket-owner-full-control'
        )

    except PasswordChangeRequiredError as e:
        return jsonify({'error': str(e), 'password_change_required': True}), 401
    except HTTPException:
        raise        # keep deliberate aborts (e.g. encryption failure) intact
    except Exception as e:
        abort(500, f'S3 upload failed: {str(e)}')

    return jsonify({
        'data_file': data_filename,
        'ini_file':  ini_filename,
        'bucket':    INPUT_BUCKET,
    }), 200


# ── S3 Download Agent ─────────────────────────────────
def s3_download_agent(downloaded_this_session):
    """
    Background thread. Polls output S3 bucket for new files belonging to this
    custid and downloads them to WATCH_PATH. Only downloads files not already
    present on disk. Runs every AGENT_INTERVAL seconds.
    """
    if not CUSTID:
        logging.warning('S3 agent: custid not configured — agent disabled.')
        return
    if not WATCH_PATH:
        logging.warning('S3 agent: watch_path not configured — agent disabled.')
        return

    watch_dir = Path(WATCH_PATH)
    try:
        watch_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logging.error(f'S3 agent: cannot create watch_path {watch_dir}: {e}')
        return

    logging.info(f'S3 agent started — polling s3://{OUTPUT_BUCKET}/{CUSTID}/ every {AGENT_INTERVAL}s')

    while True:
        try:
            s3 = get_boto_session().client('s3')
            prefix = f'{CUSTID}/'

            # List all objects in custid prefix
            paginator = s3.get_paginator('list_objects_v2')
            pages = paginator.paginate(Bucket=OUTPUT_BUCKET, Prefix=prefix)

            # What's already on disk
            existing_csv = {f.name for f in watch_dir.iterdir() if f.suffix.lower() == '.csv'}
            errors_dir   = watch_dir / 'errors'
            errors_dir.mkdir(exist_ok=True)
            existing_err = {f.name for f in errors_dir.iterdir() if f.suffix.lower() == '.txt'}

            downloaded = 0
            for page in pages:
                for obj in page.get('Contents', []):
                    key      = obj['Key']
                    filename = Path(key).name

                    # Error files — ERROR_*.txt
                    if filename.startswith('ERROR_') and filename.endswith('.txt'):
                        if filename in existing_err:
                            continue
                        dest = errors_dir / filename
                        try:
                            s3.download_file(OUTPUT_BUCKET, key, str(dest))
                            logging.info(f'S3 agent: downloaded error file {filename}')
                            existing_err.add(filename)
                            downloaded_this_session.add('errors/' + filename)
                            downloaded += 1
                            logging.info(f'S3 agent: attempting delete_object bucket={OUTPUT_BUCKET!r} key={key!r}')
                            try:
                                resp = s3.delete_object(Bucket=OUTPUT_BUCKET, Key=key)
                                logging.info(f'S3 agent: deleted {key} from S3 — response={resp}')
                            except Exception as de:
                                logging.error(f'S3 agent: DELETE FAILED for {filename}: {type(de).__name__}: {de}', exc_info=True)
                        except Exception as e:
                            logging.error(f'S3 agent: failed to download {key}: {e}')
                        continue

                    # Output CSV files
                    if not filename.endswith('.csv'):
                        continue
                    if not filename.startswith(CUSTID + '_'):
                        logging.debug(f'S3 agent: skipping {filename} — custid mismatch')
                        continue
                    if filename in existing_csv:
                        continue
                    dest = watch_dir / filename
                    try:
                        s3.download_file(OUTPUT_BUCKET, key, str(dest))
                        logging.info(f'S3 agent: downloaded {filename}')
                        existing_csv.add(filename)
                        downloaded_this_session.add(filename)
                        downloaded += 1
                        logging.info(f'S3 agent: attempting delete_object bucket={OUTPUT_BUCKET!r} key={key!r}')
                        try:
                            resp = s3.delete_object(Bucket=OUTPUT_BUCKET, Key=key)
                            logging.info(f'S3 agent: deleted {key} from S3 — response={resp}')
                        except Exception as de:
                            logging.error(f'S3 agent: DELETE FAILED for {filename}: {type(de).__name__}: {de}', exc_info=True)
                    except Exception as e:
                        logging.error(f'S3 agent: failed to download {key}: {e}')

            if downloaded:
                logging.info(f'S3 agent: {downloaded} new file(s) downloaded to {watch_dir}')

        except Exception as e:
            logging.error(f'S3 agent: poll error: {e}')

        time.sleep(AGENT_INTERVAL)


# ── File Watcher ──────────────────────────────────────
def file_watcher(downloaded_this_session):
    """
    Background thread. Polls WATCH_PATH for new files downloaded this session.
    Copies custid_*.csv to jobs/ and ERROR_*.txt to errors/.
    """
    if not WATCH_PATH:
        logging.warning('File watcher: watch_path not configured — watcher disabled.')
        return

    watch_dir = Path(WATCH_PATH)
    logging.info(f'File watcher started — polling {watch_dir} every {WATCH_INTERVAL}s')

    while True:
        try:
            if watch_dir.exists():
                existing_jobs = {f.name for f in JOBS.iterdir()   if f.suffix.lower() == '.csv'}
                existing_errs = {f.name for f in ERRORS.iterdir() if f.suffix.lower() == '.txt'}

                for entry in list(downloaded_this_session):
                    # Error files are prefixed with 'errors/' in the session set
                    if entry.startswith('errors/'):
                        filename = entry[len('errors/'):]
                        src = watch_dir / 'errors' / filename
                        if not src.exists() or filename in existing_errs:
                            continue
                        try:
                            shutil.copy2(str(src), str(ERRORS / filename))
                            logging.info(f'File watcher: copied {filename} → errors/')
                            existing_errs.add(filename)
                            src.unlink(missing_ok=True)
                            logging.info(f'File watcher: deleted {filename} from downloads/errors/')
                        except Exception as e:
                            logging.error(f'File watcher: failed to copy error {filename}: {e}')
                    else:
                        filename = entry
                        src = watch_dir / filename
                        if not src.exists() or filename in existing_jobs:
                            continue
                        try:
                            shutil.copy2(str(src), str(JOBS / filename))
                            logging.info(f'File watcher: copied {filename} → jobs/')
                            existing_jobs.add(filename)
                            src.unlink(missing_ok=True)
                            logging.info(f'File watcher: deleted {filename} from downloads/')
                        except Exception as e:
                            logging.error(f'File watcher: failed to copy {filename}: {e}')
        except Exception as e:
            logging.error(f'File watcher: poll error: {e}')

        time.sleep(WATCH_INTERVAL)


# ── Archive Compression Sweep ─────────────────────────
ARCHIVE_COMPRESS_DAYS = 14

def compress_old_archives():
    """Compress .csv files in archive/ older than 14 days to .csv.gz in place."""
    cutoff = time.time() - (ARCHIVE_COMPRESS_DAYS * 86400)
    compressed = 0
    for p in list(ARCHIVE.iterdir()):
        if not p.is_file() or p.suffix.lower() != '.csv':
            continue
        if p.stat().st_mtime > cutoff:
            continue
        gz_path = p.with_suffix('.csv.gz')
        try:
            with open(p, 'rb') as f_in, gzip.open(gz_path, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
            p.unlink()
            compressed += 1
            logging.info(f'Archive sweep: compressed {p.name} → {gz_path.name}')
        except Exception as e:
            logging.error(f'Archive sweep: failed to compress {p.name}: {e}')
            gz_path.unlink(missing_ok=True)
    if compressed:
        logging.info(f'Archive sweep: {compressed} file(s) compressed')

def archive_compression_thread():
    """Daily background sweep to compress old archive files."""
    while True:
        time.sleep(86400)
        compress_old_archives()


# ── Built-in starter views ────────────────────────────
# The Energy view (Belews Creek, Feb 2025) ships inside the exe under seed/energy/ and is
# created on first launch, so a new install has data to try right away. It is created
# once only: a marker in data/seeded.json stops it coming back if the user deletes it,
# and an existing view with the same slug is never touched. Files are copied into input/
# like any upload and validated with the same parse_csv_meta().
SEED_DIR = (Path(sys._MEIPASS) if getattr(sys, 'frozen', False) else Path(__file__).parent) / 'seed'
SEED_VIEWS = {
    'energy': {
        'title': 'Energy', 'slug': 'energy', 'category': 'Energy',
        'notes': 'Belews Creek, Feb 2025. Hourly, UTC: demand, cost, NOx, CO2.',
        'series': [  # (file, units, mixed)
            ('duke_plant_8042_units_Demand_Feb2025.csv',    'MWh',    False),
            ('duke_plant_8042_units_Cost_Feb2025.csv',      '$/MWh',  False),
            ('duke_plant_8042_units_nox_Feb2025.csv',       'g/MWh',  False),
            ('duke_plant_8042_units_co2_Feb2025.csv',       'kg/MWh', False),
            ('duke_plant_8042_units_Emissions_Feb2025.csv', '',       True),
        ],
    },
}

def seed_builtin_views():
    try:
        done = read_json(DATA / 'seeded.json', {})
        views = read_json(VIEWS_FILE, [])
        for key, spec in SEED_VIEWS.items():
            if key in done or any(v.get('slug') == spec['slug'] for v in views):
                continue
            series = []
            for fname, units, mixed in spec['series']:
                src = SEED_DIR / key / fname
                if not src.exists():
                    logging.warning(f'Seed: {src} missing, skipped'); continue
                try: meta = parse_csv_meta(src)
                except ValueError as e:
                    logging.warning(f'Seed: {fname} failed validation ({e}), skipped'); continue
                stored = f'seed_{fname}'
                shutil.copy2(str(src), str(INPUT / stored))
                series.append({'id': 'series-' + uuid.uuid4().hex[:10], 'name': fname, 'filename': stored,
                               'header': ','.join(meta['headers'][1:]), 'uploadedAt': now(),
                               'headers': meta['headers'], 'dateRange': meta['dateRange'],
                               'length': meta['length'], 'units': units, 'mixed': mixed})
            if not series: continue
            views.insert(0, {'id': 'view-' + uuid.uuid4().hex[:10], 'title': spec['title'], 'slug': spec['slug'],
                             'category': spec['category'], 'notes': spec['notes'], 'createdAt': now(), 'series': series})
            done[key] = now()
            write_json(VIEWS_FILE, views); write_json(DATA / 'seeded.json', done)
            logging.info(f"Seed: created view '{spec['title']}' with {len(series)} series")
    except Exception as e:                      # never block startup on seeding
        logging.warning(f'Seed: skipped ({e})')


# ── Start background threads ──────────────────────────
# Frozen build (launcher.py, debug=False): no Werkzeug reloader is ever
# involved, so this is the only process — always start.
# Unfrozen dev run (python server.py, debug=True): Werkzeug's reloader forks
# a child (WERKZEUG_RUN_MAIN='true') and keeps the original process alive as
# an unrelated file-watching monitor. Both processes execute this module
# top-to-bottom, so without this check both would start their own S3 agent /
# file watcher / archive-compressor threads — start only in the child.
if getattr(sys, 'frozen', False) or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
    seed_builtin_views()
    _downloaded_this_session = set()

    # Pre-populate with any files already in watch_path that haven't
    # made it to jobs/ or errors/ yet — handles Flask crash/restart edge case
    if WATCH_PATH and CUSTID:
        _watch_dir = Path(WATCH_PATH)
        if _watch_dir.exists():
            _existing_jobs    = {f.name for f in JOBS.iterdir()    if f.suffix.lower() == '.csv'}
            _existing_errs    = {f.name for f in ERRORS.iterdir()  if f.suffix.lower() == '.txt'}
            _existing_archive = {f.name for f in ARCHIVE.iterdir() if f.suffix.lower() == '.csv'}
            # Orphaned CSVs — not in jobs/ and not already archived
            for _f in _watch_dir.iterdir():
                if _f.suffix.lower() == '.csv' and _f.name.startswith(CUSTID + '_'):
                    if _f.name not in _existing_jobs and _f.name not in _existing_archive:
                        _downloaded_this_session.add(_f.name)
                        logging.info(f'Startup: queued orphaned file {_f.name}')
            # Orphaned error files
            _errors_dir = _watch_dir / 'errors'
            if _errors_dir.exists():
                for _f in _errors_dir.iterdir():
                    if _f.suffix.lower() == '.txt' and _f.name.startswith('ERROR_'):
                        if _f.name not in _existing_errs:
                            _downloaded_this_session.add('errors/' + _f.name)
                            logging.info(f'Startup: queued orphaned error file {_f.name}')

    threading.Thread(target=s3_download_agent,
                     args=(_downloaded_this_session,),
                     daemon=True, name='s3-agent').start()
    threading.Thread(target=file_watcher,
                     args=(_downloaded_this_session,),
                     daemon=True, name='file-watcher').start()

    # Compress archive files older than 14 days — run once at startup then daily
    compress_old_archives()
    threading.Thread(target=archive_compression_thread,
                     daemon=True, name='archive-compressor').start()

if __name__ == '__main__':
    print('SML-App running at http://localhost:5000')
    app.run(debug=True, port=5000)
