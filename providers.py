"""Jellyfin, Navidrome/Subsonic and Seerr adapters. Credentials remain server-side."""
from __future__ import annotations
import hashlib, html as _html, json, os, re, threading, time, urllib.parse, urllib.request, urllib.error, uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
import auth
import stream_clock
import subtitle_sync
from content_policy import ContentPolicy, is_explicit, policy_from_profile
from schemas import MediaPage, ProviderConnectionsResponse
router=APIRouter(prefix='/api/v1',tags=['media'])


def provider_status(name: str):
    """Return a safe, actionable connectivity result without exposing secrets."""
    configs = {
        'jellyfin': (env('JELLYFIN_URL'), env('JELLYFIN_API_KEY'), env('JELLYFIN_USERNAME'), os.getenv('JELLYFIN_PASSWORD', '')),
        'seerr': (env('SEERR_URL'), os.getenv('SEERR_API_KEY', '').strip()),
        'navidrome': (env('NAVIDROME_URL'), env('NAVIDROME_USERNAME'), os.getenv('NAVIDROME_PASSWORD', '')),
    }
    values = configs[name]
    configured = (bool(values[0]) and bool(values[1] or (values[2] and values[3]))) if name == 'jellyfin' else all(values)
    if not configured:
        return {'name': name, 'status': 'not_configured', 'message': {
            'jellyfin': 'Set JELLYFIN_URL and either JELLYFIN_API_KEY or both JELLYFIN_USERNAME and JELLYFIN_PASSWORD.',
            'seerr': 'Set SEERR_URL and SEERR_API_KEY. Seerr can use Jellyfin sign-in for users, but server-side API requests still require a Seerr API key.',
            'navidrome': 'Set NAVIDROME_URL, NAVIDROME_USERNAME and NAVIDROME_PASSWORD.',
        }[name]}
    try:
        if name == 'jellyfin':
            jellyfin('/System/Info')
        elif name == 'seerr':
            http_json(values[0] + '/api/v1/status', {'X-Api-Key': values[1], 'Accept': 'application/json'})
        else:
            subsonic('ping')
        return {'name': name, 'status': 'connected', 'message': 'Connection and authentication successful.'}
    except HTTPException as exc:
        if exc.status_code == 503:
            return {'name': name, 'status': 'not_configured', 'message': exc.detail}
        if exc.status_code == 404:
            return {'name': name, 'status': 'error', 'message': 'Server responded, but the expected API endpoint was not found. Check the base URL and any reverse-proxy subpath.'}
        return {'name': name, 'status': 'error', 'message': exc.detail}
    except Exception:
        return {'name': name, 'status': 'error', 'message': 'Connection check failed. Verify the base URL, API credentials and Docker network access.'}

@router.get('/providers/status', response_model=ProviderConnectionsResponse)
def provider_connections(user=Depends(auth.get_current_user)):
    """Check each configured provider from inside the HomeAV container."""
    import radio  # imported here: radio builds on this module
    def _audiomuse():
        try:
            return radio.audiomuse_status_payload()
        except Exception:
            return {'name': 'audiomuse', 'status': 'error', 'message': 'AudioMuse-AI status check failed.'}
    checks = [
        lambda: provider_status('jellyfin'),
        lambda: provider_status('seerr'),
        lambda: provider_status('navidrome'),
        _audiomuse,
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(fn) for fn in checks]
        rows = [f.result() for f in futures]
    return {'providers': rows}

def env(name):
    aliases={'JELLYFIN_URL':'JELLYFIN_BASE_URL','NAVIDROME_URL':'NAVIDROME_BASE_URL','SEERR_URL':'SEERR_BASE_URL'}
    value=os.getenv(name,'').strip() or os.getenv(aliases.get(name,''),'').strip()
    return value.rstrip('/') if name.endswith('_URL') else value
class ProviderAuthError(HTTPException):
    """The provider answered 401/403 (bad key, or an expired cached login token)."""


def http_json(url, headers=None, data=None, method=None):
    req=urllib.request.Request(url,data=data,headers=headers or {},method=method)
    try:
        with urllib.request.urlopen(req,timeout=15) as r:
            raw=r.read()
            return json.loads(raw.decode('utf-8')) if r.status != 204 and raw else {}
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if code in (401,403): raise ProviderAuthError(502,'Media provider rejected its configured credentials')
        if code==404: raise HTTPException(404,'Media item not found by provider')
        raise HTTPException(502,f'Media provider returned HTTP {code}')
    except (urllib.error.URLError,TimeoutError, OSError): raise HTTPException(502,'Media provider is unreachable; check its URL and network access')
    except (ValueError, UnicodeDecodeError): raise HTTPException(502,'Media provider returned an invalid response')

_jf_lock = threading.Lock()
_jf_auth_lock = threading.Lock()
_jf_session = {'token': None, 'user_id': None, 'at': 0.0}
JF_SESSION_TTL = 6 * 60 * 60


def _jf_invalidate():
    with _jf_lock:
        _jf_session.update(token=None, at=0.0)


def jellyfin_auth_headers():
    """Prefer the server API key; optionally authenticate a dedicated Jellyfin account.

    Username/password fallback is useful when an API key was not created. The login
    token is cached (it used to be re-created on EVERY request, which made each poster
    and every stream segment trigger a fresh Jellyfin login). Credentials are only sent
    to the configured Jellyfin origin and are never returned to clients.
    """
    key = env('JELLYFIN_API_KEY')
    if key:
        return {'Authorization': f'MediaBrowser Token="{key}"', 'X-Emby-Token': key, 'Accept': 'application/json'}
    username, password = env('JELLYFIN_USERNAME'), os.getenv('JELLYFIN_PASSWORD', '')
    if not username or not password:
        raise HTTPException(503, 'Jellyfin is not configured: set JELLYFIN_URL and JELLYFIN_API_KEY, or JELLYFIN_USERNAME and JELLYFIN_PASSWORD')
    with _jf_lock:
        if _jf_session['token'] and time.time() - _jf_session['at'] < JF_SESSION_TTL:
            return {'Authorization': f'MediaBrowser Token="{_jf_session["token"]}"', 'X-Emby-Token': _jf_session['token'], 'Accept': 'application/json'}
    with _jf_auth_lock:
        with _jf_lock:
            if _jf_session['token'] and time.time() - _jf_session['at'] < JF_SESSION_TTL:
                return {'Authorization': f'MediaBrowser Token="{_jf_session["token"]}"', 'X-Emby-Token': _jf_session['token'], 'Accept': 'application/json'}
        base = env('JELLYFIN_URL')
        body = json.dumps({'Username': username, 'Pw': password}).encode()
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Authorization': 'MediaBrowser Client="HomeAV", Device="HomeAV Backend", DeviceId="homeav-backend", Version="1.0.0"',
        }
        try:
            result = http_json(base + '/Users/AuthenticateByName', headers, body, 'POST')
        except HTTPException as exc:
            if exc.status_code in (401, 403, 502):
                raise HTTPException(502, 'Jellyfin rejected the configured account credentials. Check JELLYFIN_USERNAME and JELLYFIN_PASSWORD, or configure a valid JELLYFIN_API_KEY.')
            raise
        token = result.get('AccessToken')
        if not token:
            raise HTTPException(502, 'Jellyfin login did not return an access token; check the configured account and server URL.')
        with _jf_lock:
            _jf_session.update(token=token, user_id=(result.get('User') or {}).get('Id'), at=time.time())
        return {'Authorization': f'MediaBrowser Token="{token}"', 'X-Emby-Token': token, 'Accept': 'application/json'}


def jellyfin(path, params=None):
    base=env('JELLYFIN_URL')
    if not base: raise HTTPException(503,'Jellyfin is not configured: set JELLYFIN_URL')
    query=urllib.parse.urlencode(params or {})
    url=base+path+('?'+query if query else '')
    try:
        return http_json(url,jellyfin_auth_headers())
    except ProviderAuthError:
        if env('JELLYFIN_API_KEY'): raise
        _jf_invalidate()  # cached login expired or was revoked: log in again once
        return http_json(url,jellyfin_auth_headers())


def jellyfin_open(path, params=None, extra_headers=None, timeout=30, method="GET"):
    """Open a raw upstream response (images, HLS playlists/segments) with auth + one re-login retry."""
    base=env('JELLYFIN_URL')
    if not base: raise HTTPException(503,'Jellyfin is not configured: set JELLYFIN_URL')
    query=urllib.parse.urlencode(params or {}) if isinstance(params,dict) else (params or '')
    url=base+path+('?'+query if query else '')
    for attempt in (0,1):
        headers={**jellyfin_auth_headers(),'Accept':'*/*',**(extra_headers or {})}
        try:
            return urllib.request.urlopen(urllib.request.Request(url,headers=headers,method=method),timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code in (401,403) and attempt==0 and not env('JELLYFIN_API_KEY'):
                e.close()
                _jf_invalidate(); continue
            raise
    raise HTTPException(502,'Jellyfin request failed')


def jellyfin_user_id():
    """A Jellyfin user to scope lookups to. JELLYFIN_USER_ID wins; otherwise the first administrator."""
    configured=env('JELLYFIN_USER_ID')
    if configured: return configured
    with _jf_lock:
        known=_jf_session.get('user_id')
        if known: return known
        if 'uid' in _jf_session and time.time()-_jf_session.get('uid_at',0)<3600:
            return _jf_session['uid'] or None
    pick=None
    try:
        users=jellyfin('/Users')
        if isinstance(users,list) and users:
            policy=lambda u: u.get('Policy') or {}
            pick=next((u for u in users if policy(u).get('IsAdministrator') and not policy(u).get('IsDisabled')),None) or users[0]
    except HTTPException:
        pick=None  # remembered below so a failing lookup is not retried on every request
    with _jf_lock:
        _jf_session.update(uid=(pick or {}).get('Id') or '',uid_at=time.time())
    return (pick or {}).get('Id')


def jellyfin_item(item_id, fields=None):
    """Fetch one item. `GET /Items/{id}` is not available on every Jellyfin release (it 404s even for
    items that exist), so look the item up through the user-scoped route first."""
    quoted=urllib.parse.quote(str(item_id),safe='')
    params={'Fields':fields} if fields else None
    uid=jellyfin_user_id()
    if uid:
        try:
            return jellyfin(f'/Users/{urllib.parse.quote(str(uid),safe="")}/Items/{quoted}',params)
        except HTTPException as exc:
            if exc.status_code not in (404,502): raise
    return jellyfin('/Items/'+quoted,params)



# ---------------------------------------------------------------- Profile content limits
# A viewing profile (see profiles.py) can carry a maturity limit, block unrated titles, and switch off
# music or requests. The limits are enforced here, on the server, for every list, detail, playback and
# download route, so a kids profile stays a kids profile whichever client is used.

_BLOCKED_TITLE = "This title isn't available on this profile."


def policy_for(user) -> ContentPolicy:
    return policy_from_profile(getattr(user, 'profile', None))


def music_user(user=Depends(auth.get_current_user)):
    if not policy_for(user).allow_music:
        raise HTTPException(403, "Music isn't available on this profile.")
    return user


def requests_user(user=Depends(auth.get_current_user)):
    if not policy_for(user).allow_requests:
        raise HTTPException(403, "Requests aren't available on this profile.")
    return user


_rating_lock = threading.Lock()
_rating_cache: dict[str, tuple[float, str | None]] = {}
_RATING_TTL = 600


def _ratings_for(ids):
    """OfficialRating for some item ids (the series behind episodes), cached briefly; one call per 100 misses."""
    wanted = list(dict.fromkeys(str(x) for x in ids if x))
    now = time.time(); out = {}; missing = []
    with _rating_lock:
        for i in wanted:
            hit = _rating_cache.get(i)
            if hit and now - hit[0] < _RATING_TTL: out[i] = hit[1]
            else: missing.append(i)
    uid = jellyfin_user_id() if missing else None
    for start in range(0, len(missing), 100):
        chunk = missing[start:start + 100]
        params = {'Ids': ','.join(chunk), 'Fields': 'OfficialRating', 'EnableImages': 'false', 'EnableUserData': 'false'}
        if uid: params['UserId'] = uid
        found = {str(x.get('Id')): x.get('OfficialRating') for x in jellyfin('/Items', params).get('Items', [])}
        with _rating_lock:
            if len(_rating_cache) > 20000: _rating_cache.clear()
            for i in chunk:
                out[i] = found.get(i)
                _rating_cache[i] = (time.time(), found.get(i))
    return out


def _inherited_ids(item):
    return [item['SeriesId']] if item.get('Type') in ('Episode', 'Season') and item.get('SeriesId') else []


def _allowed_items(items, policy):
    """The Jellyfin DTOs a profile may see. Episodes and seasons are judged by the stricter of their own
    rating and their series' rating (episode files are rarely rated on their own)."""
    items = list(items)
    if not policy.restricts_video: return items
    parents_needed = [sid for x in items for sid in _inherited_ids(x)]
    parents = _ratings_for(parents_needed) if parents_needed else {}
    return [x for x in items
            if policy.allows_rating(x.get('OfficialRating'), *(parents.get(str(s)) for s in _inherited_ids(x)))]


def require_item_allowed(item, user):
    policy = policy_for(user)
    if policy.restricts_video and not _allowed_items([item], policy):
        raise HTTPException(403, _BLOCKED_TITLE)


def require_item_id_allowed(item_id, user):
    if policy_for(user).restricts_video:
        require_item_allowed(jellyfin_item(item_id), user)


_SCAN_MAX = 20000
_SCAN_TTL = 180
_scan_lock = threading.Lock()
_library_scans: dict[str, tuple[float, list]] = {}


def _library_scan(base_params):
    """Every (id, rating) for one library query in server order, so a restricted profile can be paged
    exactly: the allowed titles are counted and sliced here instead of hiding items from Jellyfin's pages
    (which would leave gaps and wrong totals). Shared across profiles and cached for a few minutes."""
    key = json.dumps(base_params, sort_keys=True, default=str)
    now = time.time()
    with _scan_lock:
        hit = _library_scans.get(key)
        if hit and now - hit[0] < _SCAN_TTL: return hit[1]
    rows = []; start = 0
    while start < _SCAN_MAX:
        page = jellyfin('/Items', {**base_params, 'StartIndex': start, 'Limit': 500, 'Fields': 'OfficialRating',
                                   'EnableImages': 'false', 'EnableUserData': 'false'})
        batch = page.get('Items', []) or []
        rows.extend({'Id': str(x.get('Id')), 'Type': x.get('Type'), 'OfficialRating': x.get('OfficialRating'),
                     'SeriesId': x.get('SeriesId')} for x in batch if x.get('Id'))
        start += len(batch)
        if not batch or start >= int(page.get('TotalRecordCount') or 0): break
    with _scan_lock:
        if len(_library_scans) > 64: _library_scans.clear()
        _library_scans[key] = (time.time(), rows)
    return rows


def _items_in_order(ids, uid):
    if not ids: return []
    params = {'Ids': ','.join(ids), 'Fields': _LIBRARY_FIELDS, 'EnableImageTypes': 'Primary,Backdrop,Thumb', 'ImageTypeLimit': 1}
    if uid: params['UserId'] = uid
    found = {str(x.get('Id')): x for x in jellyfin('/Items', params).get('Items', [])}
    return [found[i] for i in ids if i in found]


def _clean_music(user, entries):
    """Kids and teen profiles never see tracks or albums tagged explicit (OpenSubsonic `explicitStatus`)."""
    if not policy_for(user).block_explicit_music: return entries
    return [e for e in entries if not e.get('explicit')]


def subsonic(path,params=None):
    base=env('NAVIDROME_URL'); user=env('NAVIDROME_USERNAME'); password=os.getenv('NAVIDROME_PASSWORD','')
    if not base or not user or not password: raise HTTPException(503,'Navidrome is not configured: set NAVIDROME_URL, NAVIDROME_USERNAME and NAVIDROME_PASSWORD')
    salt=os.urandom(12).hex(); token=hashlib.md5((password+salt).encode()).hexdigest()
    q={'u':user,'t':token,'s':salt,'v':'1.16.1','c':'HomeAV','f':'json',**(params or {})}
    data=http_json(base+'/rest/'+path+'.view?'+urllib.parse.urlencode(q),{'Accept':'application/json'})
    result=data.get('subsonic-response',{})
    if result.get('status')!='ok': raise HTTPException(502,'Navidrome/Subsonic request failed; check credentials and API access')
    return result

@router.get('/media/jellyfin')
def jellyfin_library(user=Depends(auth.get_current_user), search:str|None=None, limit:int=30):
    limit=max(1,min(limit,100)); params={'Recursive':'true','IncludeItemTypes':'Movie,Series,Episode','Limit':limit,'Fields':'Overview,Genres,ProductionYear,RunTimeTicks,ImageTags'}
    if search: params['SearchTerm']=search[:100]
    result=jellyfin('/Items',params)
    policy=policy_for(user)
    raw=_allowed_items(result.get('Items',[]),policy)
    total=len(raw) if policy.restricts_video else result.get('TotalRecordCount',0)
    return {'items':[{'id':x.get('Id'),'name':x.get('Name'),'type':x.get('Type'),'year':x.get('ProductionYear'),'overview':x.get('Overview'),'image_url':None} for x in raw], 'total':total}

@router.get('/media/navidrome')
def navidrome_library(user=Depends(music_user), search:str|None=None, limit:int=30):
    limit=max(1,min(limit,100))
    if search:
        result=subsonic('search3',{'query':search[:100],'songCount':limit,'albumCount':0,'artistCount':0})
        songs=result.get('searchResult3',{}).get('song',[])
    else:
        result=subsonic('getRandomSongs',{'size':limit})
        songs=result.get('randomSongs',{}).get('song',[])
    policy=policy_for(user)
    songs=[x for x in songs if policy.allows_song(x)]
    return {'items':[{'id':x.get('id'),'name':x.get('title'),'artist':x.get('artist'),'album':x.get('album'),'duration':x.get('duration'),'type':'Song'} for x in songs]}

@router.get('/requests/search')
def search_request_media(query: str, user=Depends(requests_user)):
    """Search Seerr's catalogue by title; TMDB IDs stay an internal provider detail."""
    query = query.strip()
    if len(query) < 2:
        raise HTTPException(400, 'Enter at least two characters to search for a title')
    if len(query) > 100:
        raise HTTPException(400, 'Search text must be 100 characters or fewer')
    base = env('SEERR_URL')
    key = os.getenv('SEERR_API_KEY', '').strip()
    if not base or not key:
        raise HTTPException(503, 'Seerr is not configured: set SEERR_URL and SEERR_API_KEY')
    url = base + '/api/v1/search?' + urllib.parse.urlencode({'query': query, 'page': 1})
    try:
        payload = http_json(url, {'X-Api-Key': key, 'Accept': 'application/json'})
    except HTTPException as exc:
        if exc.status_code == 502:
            raise HTTPException(502, 'Could not search Seerr. Verify its API key and server connectivity.')
        raise
    return {'results': _seerr_results(payload)}


def _seerr_results(payload, default_type=None, limit=20):
    """Normalise Seerr search/discover entries. Discover endpoints for one media type omit
    `mediaType`, so callers pass the type they asked for."""
    results = []
    for item in (payload.get('results') or [])[:limit]:
        media_type = item.get('mediaType') or default_type
        media_id = item.get('id')
        if media_type not in ('movie', 'tv') or not isinstance(media_id, int):
            continue
        title = item.get('title') if media_type == 'movie' else item.get('name')
        if not title:
            title = item.get('name') or item.get('title')
        if not title:
            continue
        date = item.get('releaseDate') if media_type == 'movie' else item.get('firstAirDate')
        results.append({
            'id': media_id, 'media_type': media_type, 'title': str(title)[:200],
            'year': str(date)[:4] if date else None,
            'overview': str(item.get('overview') or '')[:500],
            'poster_url': ('https://image.tmdb.org/t/p/w185' + str(item['posterPath'])
                           if item.get('posterPath') and str(item['posterPath']).startswith('/') else None),
            'media_status': (item.get('mediaInfo') or {}).get('status'),
        })
    return results

class RequestBody(BaseModel):
    model_config={'extra':'forbid'}
    media_id:str=Field(min_length=1,max_length=128)
    media_type:str=Field(default='movie',pattern='^(movie|tv)$')

# Seerr media status codes (mediaInfo.status): 2 pending, 3 processing, 4 partially available, 5 available.
_SEERR_REQUESTED={2,3}
_SEERR_AVAILABLE=5


def _seerr_error_message(error):
    """Seerr's own explanation from an error response body, if it sent one."""
    try:
        body=error.read(4096).decode('utf-8','replace')
    except Exception:
        return ''
    try:
        payload=json.loads(body)
        message=payload.get('message') or payload.get('error') or ''
        if isinstance(payload.get('errors'),list) and not message:
            message='; '.join(str(x.get('message',x)) if isinstance(x,dict) else str(x) for x in payload['errors'][:3])
    except Exception:
        message=body
    return re.sub(r'\s+',' ',str(message)).strip()[:200]


def _seerr_media_details(base, key, media_type, media_id):
    """Seerr's view of a title (status, seasons, TVDB id). None if it cannot be read: the request is
    still attempted, exactly as before."""
    try:
        return http_json(f'{base}/api/v1/{media_type}/{media_id}',{'X-Api-Key':key,'Accept':'application/json'})
    except Exception:
        return None


def _requestable_seasons(details):
    """Season numbers of a series that are neither available nor already requested. None when unknown."""
    if not isinstance(details,dict) or not isinstance(details.get('seasons'),list): return None
    numbers=[s.get('seasonNumber') for s in details['seasons']
             if isinstance(s,dict) and isinstance(s.get('seasonNumber'),int) and s['seasonNumber']>0]
    if not numbers: return None
    info=details.get('mediaInfo') or {}
    taken=set()
    for season in info.get('seasons') or []:
        if isinstance(season,dict) and season.get('status') in (_SEERR_AVAILABLE,4,*_SEERR_REQUESTED):
            taken.add(season.get('seasonNumber'))
    for req in info.get('requests') or []:
        if not isinstance(req,dict) or req.get('status')==3:   # 3 = declined: may be asked for again
            continue
        for season in req.get('seasons') or []:
            if isinstance(season,dict): taken.add(season.get('seasonNumber'))
    return [n for n in sorted(set(numbers)) if n not in taken]


def _map_seerr_failure(code, message):
    """Turns a Seerr failure into an answer the app can show. Older Seerr versions report a duplicate
    request, a series with nothing left to request or a used-up quota as a bare HTTP 500, so the message
    is read as well as the status."""
    text=(message or '').lower()
    if code==409 or 'already' in text or 'duplicate' in text:
        return HTTPException(409,'This title has already been requested or is already available.')
    if code==202 or 'no seasons' in text or 'seasons available' in text:
        return HTTPException(409,'Every season of this series has already been requested or is available.')
    if 'quota' in text:
        return HTTPException(429,'The request limit on the Seerr account has been reached. Try again later.')
    if 'blacklist' in text or 'blocklist' in text:
        return HTTPException(403,'This title is blocked from being requested on the Seerr server.')
    if code in (401,403):
        if 'permission' in text:
            return HTTPException(403,'The Seerr account used by HomeAV is not allowed to make this request.')
        return HTTPException(502,'Seerr rejected its API key; verify the key in Seerr Settings and update SEERR_API_KEY')
    if code==400: return HTTPException(400,'Seerr rejected the media request; verify the TMDB ID and media type')
    if code==404: return HTTPException(502,'Seerr request endpoint was not found; check SEERR_URL')
    if message:
        return HTTPException(502,f'Seerr could not take the request: {message}')
    return HTTPException(502,f'Seerr request endpoint returned HTTP {code}')


def seerr_request(media_type: str, media_id: str):
    """Submit a request to Seerr using its server-side API key.

    This works with Seerr accounts authenticated through Jellyfin and avoids
    attempting a separate local username/password login. The API key never
    leaves the backend.

    Series are sent with the seasons still to request (and their TVDB id): without `seasons` Seerr
    fails with HTTP 500. Titles Seerr already lists as requested or available are answered with 409
    without asking it to request them again.
    """
    base=env('SEERR_URL')
    key=os.getenv('SEERR_API_KEY','').strip()
    if not base or not key:
        raise HTTPException(503,'Seerr is not configured: set SEERR_URL and SEERR_API_KEY')
    if media_type not in ('movie','tv'):
        raise HTTPException(400,'media_type must be movie or tv')
    try:
        media_id_int=int(media_id)
    except (TypeError,ValueError):
        raise HTTPException(400,'Media ID must be a valid TMDB numeric ID')
    if media_id_int<=0:
        raise HTTPException(400,'Media ID must be a valid TMDB numeric ID')

    payload={'mediaType':media_type,'mediaId':media_id_int,'is4k':False}
    details=_seerr_media_details(base,key,media_type,media_id_int)
    status=((details or {}).get('mediaInfo') or {}).get('status')
    if media_type=='movie' and status in (_SEERR_AVAILABLE,*_SEERR_REQUESTED):
        raise HTTPException(409,'This title has already been requested or is already available.')
    if media_type=='tv':
        if status==_SEERR_AVAILABLE:
            raise HTTPException(409,'This series is already available.')
        seasons=_requestable_seasons(details)
        if seasons==[]:
            raise HTTPException(409,'Every season of this series has already been requested or is available.')
        payload['seasons']=seasons if seasons else 'all'
        tvdb=((details or {}).get('externalIds') or {}).get('tvdbId')
        if isinstance(tvdb,int) and tvdb>0: payload['tvdbId']=tvdb

    request=urllib.request.Request(
        base+'/api/v1/request', data=json.dumps(payload).encode(), method='POST',
        headers={'Content-Type':'application/json','Accept':'application/json','X-Api-Key':key}
    )
    try:
        with urllib.request.urlopen(request,timeout=20) as response:
            raw=response.read()
            if response.status==202:
                # Seerr accepted the call but had nothing new to request (all seasons already covered).
                raise HTTPException(409,'Every season of this series has already been requested or is available.')
            if response.status==204 or not raw: return {}
            try:
                return json.loads(raw.decode('utf-8'))
            except ValueError:
                return {}
    except urllib.error.HTTPError as e:
        raise _map_seerr_failure(e.code,_seerr_error_message(e))
    except (urllib.error.URLError,TimeoutError,OSError):
        raise HTTPException(502,'Seerr is unreachable; check SEERR_URL and container network access')

@router.post('/requests/seerr',status_code=201)
def request_media(body:RequestBody,user=Depends(requests_user)):
    return seerr_request(body.media_type,body.media_id)

# Native client API contract, shared by the Apple TV app and the iPhone/iPad app. These paths match
# APIClient.swift in both apps; where the two apps expect different shapes, the route says how it tells
# them apart. Keep provider credentials server-side and return same-origin URLs.
def _jf_image_url(item_id, tag=None, kind='Primary'):
    url = f"/api/v1/providers/jellyfin/items/{urllib.parse.quote(str(item_id), safe='')}/image"
    params = {}
    if kind != 'Primary': params['type'] = kind
    if tag: params['tag'] = tag
    return url + ('?' + urllib.parse.urlencode(params) if params else '')


def _pick_image(item):
    """Choose the best artwork reference for an item as (kind, tag, owner_id) or None.

    Movies and series use their own Primary poster. Episodes without a still fall back to the
    series poster. If Jellyfin omitted ImageTags entirely we still offer the Primary URL and let
    the image route answer 404, instead of silently hiding every thumbnail.
    """
    item_id = item.get('Id')
    if not item_id: return None
    tags = item.get('ImageTags')
    if tags is None: return ('Primary', None, item_id)
    if tags.get('Primary'): return ('Primary', tags['Primary'], item_id)
    if item.get('SeriesId') and item.get('SeriesPrimaryImageTag'):
        return ('Primary', item['SeriesPrimaryImageTag'], item['SeriesId'])
    if tags.get('Thumb'): return ('Thumb', tags['Thumb'], item_id)
    backdrops = item.get('BackdropImageTags') or []
    if backdrops: return ('Backdrop', backdrops[0], item_id)
    return None


def _media_item(item):
    pick = _pick_image(item)
    runtime = item.get('RunTimeTicks')
    return {
        'id': str(item.get('Id') or ''), 'name': item.get('Name') or 'Untitled',
        'type': item.get('Type'), 'overview': item.get('Overview'),
        'year': item.get('ProductionYear'), 'genres': item.get('Genres') or [],
        'image_url': _jf_image_url(pick[2], pick[1], pick[0]) if pick else None,
        'stream_url': None,
        'runtime_minutes': int(runtime // 600_000_000) if runtime else None,
        'rating': item.get('CommunityRating'),
        'official_rating': item.get('OfficialRating'),
        # Episode context so Next Up / Continue Watching can say "Series · S2 · E5" and the player
        # can find the following episode. Jellyfin includes these on episode DTOs by default.
        'series_name': item.get('SeriesName'),
        'series_id': str(item['SeriesId']) if item.get('SeriesId') else None,
        'season_number': item.get('ParentIndexNumber') if item.get('Type') == 'Episode' else None,
        'episode_number': item.get('IndexNumber') if item.get('Type') == 'Episode' else None,
    }


_LIBRARY_FIELDS = 'Overview,Genres,ProductionYear,RunTimeTicks,ImageTags,BackdropImageTags,CommunityRating,OfficialRating,SeriesPrimaryImageTag'


@router.get('/providers/jellyfin/items', response_model=MediaPage)
def native_jellyfin_items(user=Depends(auth.get_current_user), search: str | None = None, limit: int = 50,
                       start_index: int = 0, type: str | None = None, sort: str = 'name'):
    """Library page. `type=movie|series` filters on the server so pagination covers the whole library
    (client-side filtering of one page used to hide most titles)."""
    limit=max(1,min(limit,100)); start_index=max(0,start_index)
    kinds={'movie':'Movie','movies':'Movie','series':'Series','show':'Series','shows':'Series'}.get((type or '').lower(),'Movie,Series')
    params={'Recursive':'true','IncludeItemTypes':kinds,'Limit':limit,'StartIndex':start_index,
            'Fields':_LIBRARY_FIELDS,'EnableImageTypes':'Primary,Backdrop,Thumb','ImageTypeLimit':1}
    if search and search.strip():
        params['SearchTerm']=search.strip()[:100]
    else:
        # Stable, server-side ordering so paging covers the whole library without repeats or gaps.
        by,order={'newest':('PremiereDate,SortName','Descending'),'oldest':('PremiereDate,SortName','Ascending'),
                  'added':('DateCreated,SortName','Descending'),'rating':('CommunityRating,SortName','Descending')}.get(sort,('SortName','Ascending'))
        params['SortBy']=by; params['SortOrder']=order
    uid=jellyfin_user_id()
    if uid: params['UserId']=uid
    policy=policy_for(user)
    if policy.restricts_video:
        base={k:v for k,v in params.items() if k not in ('Limit','StartIndex','Fields','EnableImageTypes','ImageTypeLimit')}
        if not policy.allow_unrated: base['HasOfficialRating']='true'
        allowed=[r['Id'] for r in _allowed_items(_library_scan(base),policy)]
        raw=_allowed_items(_items_in_order(allowed[start_index:start_index+limit],uid),policy)
        return {'items':[_media_item(x) for x in raw],'total':len(allowed),'start_index':start_index}
    payload=jellyfin('/Items',params)
    items=[_media_item(x) for x in payload.get('Items',[])]
    return {'items':items,'total':int(payload.get('TotalRecordCount',len(items)) or 0),'start_index':start_index}


@router.get('/providers/jellyfin/watch-history', response_model=MediaPage)
def native_jellyfin_watch_history(user=Depends(auth.get_current_user), limit: int = 30):
    """Return recently played films/episodes for opt-in, on-device AI recommendations."""
    limit=max(1,min(limit,50))
    uid=jellyfin_user_id()
    if not uid:
        return {'items': [], 'total': 0, 'start_index': 0}
    payload=jellyfin('/Users/'+urllib.parse.quote(uid, safe='')+'/Items', {
        'Recursive':'true', 'Filters':'IsPlayed', 'IncludeItemTypes':'Movie,Episode,Series',
        'SortBy':'DatePlayed', 'SortOrder':'Descending', 'Limit':limit,
        'Fields':_LIBRARY_FIELDS, 'EnableImageTypes':'Primary,Backdrop,Thumb', 'ImageTypeLimit':1,
    })
    policy=policy_for(user)
    items=[_media_item(x) for x in _allowed_items(payload.get('Items',[]),policy)]
    total=len(items) if policy.restricts_video else int(payload.get('TotalRecordCount',len(items)) or 0)
    return {'items':items,'total':total,'start_index':0}


@router.get('/providers/jellyfin/next-up')
def native_jellyfin_next_up(user=Depends(auth.get_current_user)):
    # The configured service account's resume queue is used until per-user Jellyfin
    # identity mapping is available. Empty results are valid when nothing is in progress.
    params={'Limit':20,'Fields':_LIBRARY_FIELDS}
    uid=jellyfin_user_id()
    if uid: params['UserId']=uid
    try:
        payload=jellyfin('/Shows/NextUp',params)
    except HTTPException as exc:
        if exc.status_code == 404: return {'items':[],'total':0,'start_index':0}
        raise
    policy=policy_for(user)
    items=[_media_item(x) for x in _allowed_items(payload.get('Items',[]),policy)]
    total=len(items) if policy.restricts_video else int(payload.get('TotalRecordCount',len(items)) or 0)
    return {'items':items,'total':total,'start_index':0}


@router.get('/providers/jellyfin/items/{series_id}/seasons')
def native_jellyfin_seasons(series_id: str, user=Depends(auth.get_current_user)):
    require_item_id_allowed(series_id,user)
    # ParentId listing needs no user context and no extra "which series?" lookup.
    payload=jellyfin('/Items',{'ParentId':series_id,'IncludeItemTypes':'Season','SortBy':'IndexNumber','SortOrder':'Ascending',
                               'Fields':'ImageTags,SeriesPrimaryImageTag'})
    out=[]
    for x in payload.get('Items',[]):
        pick=_pick_image(x)
        out.append({'id':str(x.get('Id') or ''),'name':x.get('Name') or 'Season','indexNumber':x.get('IndexNumber'),
                    'image_url':_jf_image_url(pick[2],pick[1],pick[0]) if pick else None})
    return out


@router.get('/providers/jellyfin/seasons/{season_id}/episodes')
def native_jellyfin_episodes(season_id: str, user=Depends(auth.get_current_user)):
    require_item_id_allowed(season_id,user)  # a season is judged by its series' rating
    payload=jellyfin('/Items',{'ParentId':season_id,'IncludeItemTypes':'Episode','SortBy':'IndexNumber','SortOrder':'Ascending',
                               'Fields':'Overview,ImageTags,RunTimeTicks,SeriesPrimaryImageTag,OfficialRating','Limit':500})
    out=[]
    for x in _allowed_items(payload.get('Items',[]),policy_for(user)):
        pick=_pick_image(x)
        out.append({'id':str(x.get('Id') or ''),'name':x.get('Name') or 'Episode','overview':x.get('Overview'),
                    'indexNumber':x.get('IndexNumber'),'runTimeTicks':x.get('RunTimeTicks'),
                    'image_url':_jf_image_url(pick[2],pick[1],pick[0]) if pick else None})
    return out


# ---------------------------------------------------------------- Jellyfin details: cast, crew, extras

_DETAIL_FIELDS = ('Overview,Genres,Taglines,People,Studios,Tags,ProviderIds,ProductionLocations,RemoteTrailers,'
                  'OriginalTitle,ChildCount,RecursiveItemCount,MediaSources,MediaStreams,'
                  'ProductionYear,PremiereDate,EndDate,RunTimeTicks,ImageTags,BackdropImageTags,'
                  'CommunityRating,CriticRating,OfficialRating,SeriesPrimaryImageTag')
_CAST_TYPES = {'Actor', 'GuestStar'}
_CAST_LIMIT = 30


def _date_only(value):
    """Jellyfin dates are ISO timestamps; clients only need YYYY-MM-DD."""
    return str(value)[:10] if value else None


def _person_json(person):
    pid = person.get('Id')
    tag = person.get('PrimaryImageTag')
    return {
        'id': str(pid or ''), 'name': person.get('Name') or 'Unknown',
        'role': person.get('Role') or None, 'type': person.get('Type') or 'Actor',
        'image_url': _jf_image_url(pid, tag) if pid and tag else None,
    }


def _crew_names(people, kind, limit=6):
    seen = []
    for p in people:
        if p['type'] == kind and p['name'] not in seen: seen.append(p['name'])
    return seen[:limit]


def _external_ids(provider_ids):
    ids = {str(k).lower(): str(v) for k, v in (provider_ids or {}).items() if v}
    out = {}
    if ids.get('imdb'): out['imdb'] = ids['imdb']
    if ids.get('tmdb'): out['tmdb'] = ids['tmdb']
    if ids.get('tvdb'): out['tvdb'] = ids['tvdb']
    return out


def _media_details(item):
    """Everything the detail screen shows beyond the library card: cast, crew, studios, status, IDs."""
    base = _media_item(item)
    people = [_person_json(p) for p in (item.get('People') or []) if p.get('Name')]
    cast = [p for p in people if p['type'] in _CAST_TYPES][:_CAST_LIMIT]
    trailers = item.get('RemoteTrailers') or []
    try: summary = source_summary(item) if item.get('MediaSources') else ''
    except Exception: summary = ''
    taglines = item.get('Taglines') or []
    is_series = item.get('Type') == 'Series'
    base.update({
        'original_title': item.get('OriginalTitle') if item.get('OriginalTitle') != item.get('Name') else None,
        'tagline': taglines[0] if taglines else None,
        'premiere_date': _date_only(item.get('PremiereDate')),
        'end_date': _date_only(item.get('EndDate')),
        'status': item.get('Status') if is_series else None,
        'critic_rating': item.get('CriticRating'),
        'studios': [x.get('Name') for x in (item.get('Studios') or []) if x.get('Name')][:6],
        'countries': [c for c in (item.get('ProductionLocations') or []) if c][:4],
        'tags': [t for t in (item.get('Tags') or []) if t][:12],
        'cast': cast,
        'directors': _crew_names(people, 'Director'),
        'writers': _crew_names(people, 'Writer'),
        'producers': _crew_names(people, 'Producer'),
        'external_ids': _external_ids(item.get('ProviderIds')),
        'trailer_url': next((t.get('Url') for t in trailers if t.get('Url')), None),
        'season_count': item.get('ChildCount') if is_series else None,
        'episode_count': item.get('RecursiveItemCount') if is_series else None,
        'media_summary': summary or None,
    })
    return base


@router.get('/providers/jellyfin/items/{item_id}/details')
def native_jellyfin_details(item_id: str, user=Depends(auth.get_current_user)):
    """Full detail record for one film or programme, including cast and crew."""
    item = jellyfin_item(item_id, _DETAIL_FIELDS)
    require_item_allowed(item, user)
    return _media_details(item)


@router.get('/providers/jellyfin/items/{item_id}/similar', response_model=MediaPage)
def native_jellyfin_similar(item_id: str, user=Depends(auth.get_current_user), limit: int = 12):
    """"More like this" from the Jellyfin library itself."""
    limit = max(1, min(limit, 30))
    params = {'Limit': limit, 'Fields': _LIBRARY_FIELDS, 'EnableImageTypes': 'Primary,Backdrop,Thumb', 'ImageTypeLimit': 1}
    uid = jellyfin_user_id()
    if uid: params['UserId'] = uid
    try:
        payload = jellyfin('/Items/' + urllib.parse.quote(str(item_id), safe='') + '/Similar', params)
    except HTTPException as exc:
        if exc.status_code == 404: return {'items': [], 'total': 0, 'start_index': 0}
        raise
    kept = _allowed_items([x for x in payload.get('Items', []) if x.get('Type') in ('Movie', 'Series')], policy_for(user))
    items = [_media_item(x) for x in kept]
    return {'items': items, 'total': len(items), 'start_index': 0}


@router.get('/providers/jellyfin/people/{person_id}')
def native_jellyfin_person(person_id: str, user=Depends(auth.get_current_user), limit: int = 40):
    """Biography plus the films and programmes in this library that feature the person."""
    limit = max(1, min(limit, 100))
    person = jellyfin_item(person_id, 'Overview,PremiereDate,ProductionLocations,ImageTags')
    tag = (person.get('ImageTags') or {}).get('Primary')
    params = {'Recursive': 'true', 'PersonIds': person_id, 'IncludeItemTypes': 'Movie,Series', 'Limit': limit,
              'SortBy': 'PremiereDate,SortName', 'SortOrder': 'Descending', 'Fields': _LIBRARY_FIELDS,
              'EnableImageTypes': 'Primary,Backdrop,Thumb', 'ImageTypeLimit': 1}
    uid = jellyfin_user_id()
    if uid: params['UserId'] = uid
    credits = jellyfin('/Items', params)
    places = person.get('ProductionLocations') or []
    return {
        'id': str(person.get('Id') or person_id), 'name': person.get('Name') or 'Unknown',
        'overview': person.get('Overview') or None,
        'birth_date': _date_only(person.get('PremiereDate')),
        'birth_place': places[0] if places else None,
        'image_url': _jf_image_url(person.get('Id') or person_id, tag) if tag else None,
        'filmography': [_media_item(x) for x in _allowed_items(credits.get('Items', []), policy_for(user))],
    }


_IMAGE_KINDS={'Primary','Thumb','Backdrop','Logo','Banner'}
_IMAGE_FALLBACKS={'Primary':('Thumb','Backdrop'),'Thumb':('Primary',),'Backdrop':('Primary',)}


@router.get('/providers/jellyfin/items/{item_id}/image')
def native_jellyfin_image(item_id: str, user=Depends(auth.get_current_user), type: str='Primary', tag: str|None=None, w: int=600):
    """Proxy artwork. Fetches the image directly (the previous version first looked the item up through
    `/Items/{id}`, which many Jellyfin releases answer with 404 - so every poster 404'd)."""
    kind=type if type in _IMAGE_KINDS else 'Primary'
    # 1920 keeps full-screen Apple TV 4K heroes sharp; smaller callers still ask for less.
    width=max(80,min(w,1920))
    quoted=urllib.parse.quote(item_id,safe='')
    last_error=404
    for candidate in (kind,)+_IMAGE_FALLBACKS.get(kind,()):
        params={'maxWidth':width,'quality':85}
        if tag and candidate==kind: params['tag']=tag
        try:
            r=jellyfin_open(f'/Items/{quoted}/Images/{candidate}',params,{'Accept':'image/*'},timeout=20)
            with r:
                body=r.read()
                ctype=r.headers.get('Content-Type','image/jpeg')
        except urllib.error.HTTPError as e:
            last_error=e.code
            if e.code==404: continue
            raise HTTPException(502,'Jellyfin artwork could not be loaded')
        except HTTPException:
            raise
        except (urllib.error.URLError,TimeoutError,OSError):
            raise HTTPException(502,'Jellyfin artwork service is unreachable')
        cache='private, max-age=2592000, immutable' if tag else 'private, max-age=3600'
        return Response(content=body,media_type=ctype,headers={'Cache-Control':cache,'X-Content-Type-Options':'nosniff'})
    raise HTTPException(404,'Artwork not available')


# ---------------------------------------------------------------- Navidrome / Subsonic

class _TTLCache:
    """Tiny thread-safe cache with per-key single-flight loading. Serves stale data if a refresh fails."""
    def __init__(self, ttl, max_entries=512):
        self.ttl = ttl
        self.max_entries = max_entries
        self._data = {}
        self._lock = threading.Lock()
        self._key_locks = {}
    def get(self, key, loader):
        now = time.time()
        with self._lock:
            hit = self._data.get(key)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            now = time.time()
            with self._lock:
                hit = self._data.get(key)
                if hit and now - hit[0] < self.ttl:
                    return hit[1]
            try:
                value = loader()
            except HTTPException as exc:
                if hit and exc.status_code >= 500:
                    return hit[1]
                raise
            with self._lock:
                if len(self._data) >= self.max_entries:
                    cutoff = time.time() - self.ttl
                    expired = [k for k, v in self._data.items() if v[0] < cutoff]
                    for k in expired:
                        self._data.pop(k, None)
                        self._key_locks.pop(k, None)
                    while len(self._data) >= self.max_entries:
                        oldest = next(iter(self._data))
                        self._data.pop(oldest, None)
                        self._key_locks.pop(oldest, None)
                self._data[key] = (time.time(), value)
            return value
    def clear(self):
        with self._lock:
            self._data.clear()
            self._key_locks.clear()


_music_cache=_TTLCache(120)
_catalog_cache=_TTLCache(600)


def _jellyfin_catalog_rows():
    """Every film and series in one pass of 1,000-item pages: the fields the recommender scores on plus
    the viewer's own play state, and no images or overviews, so even a large library stays small."""
    uid=jellyfin_user_id(); rows=[]; start=0
    while start<_SCAN_MAX:
        params={'Recursive':'true','IncludeItemTypes':'Movie,Series','StartIndex':start,'Limit':1000,
                'Fields':'Genres,ProductionYear,CommunityRating,OfficialRating','EnableImages':'false',
                'SortBy':'SortName','SortOrder':'Ascending'}
        if uid: params['UserId']=uid
        page=jellyfin('/Items',params); batch=page.get('Items',[]) or []
        rows.extend(batch); start+=len(batch)
        if not batch or start>=int(page.get('TotalRecordCount') or 0): break
    return rows


def _jellyfin_catalog_cards():
    """The same library as full cards (artwork, overview, runtime, date added) for clients that show the
    catalogue rows directly, such as the iPhone and iPad app."""
    uid=jellyfin_user_id(); rows=[]; start=0
    params={'Recursive':'true','IncludeItemTypes':'Movie,Series','SortBy':'SortName','SortOrder':'Ascending',
            'Fields':_LIBRARY_FIELDS+',DateCreated,Studios,SortName','EnableImageTypes':'Primary,Backdrop,Thumb',
            'ImageTypeLimit':1,'EnableUserData':'true'}
    if uid: params['UserId']=uid
    while start<_SCAN_MAX:
        page=jellyfin('/Items',{**params,'StartIndex':start,'Limit':500}); batch=page.get('Items',[]) or []
        rows.extend(batch); start+=len(batch)
        if not batch or start>=int(page.get('TotalRecordCount') or 0): break
    return rows


def _catalog_state(x):
    data=x.get('UserData') or {}
    try: plays=max(0,int(data.get('PlayCount') or 0))
    except (TypeError,ValueError): plays=0
    return {'played':bool(data.get('Played')),'favorite':bool(data.get('IsFavorite')),'play_count':plays}


@router.get('/providers/jellyfin/catalog')
def native_jellyfin_catalog(user=Depends(auth.get_current_user), offset: int|None=None, limit: int|None=None):
    """The WHOLE film and series library, for AI recommendations that consider every title rather than one
    loaded page. Restricted profiles only receive titles they may watch.

    Two shapes from one route, so both apps work against the same server:
    * no `offset`/`limit` (Apple TV): every title in one response as compact rows, no artwork;
    * `offset` and/or `limit` (iPhone/iPad): pages of up to 5,000 full cards with artwork, overview and
      date added, plus the same play state. Both shapes share id, name, type, year, genres and rating."""
    policy=policy_for(user)
    if offset is None and limit is None:
        raw=_allowed_items(_catalog_cache.get('jellyfin-catalog',_jellyfin_catalog_rows),policy)
        items=[{'id':str(x.get('Id')),'name':x.get('Name') or 'Untitled','type':x.get('Type'),
                'year':x.get('ProductionYear'),'genres':(x.get('Genres') or [])[:4],
                'rating':x.get('CommunityRating'),**_catalog_state(x)} for x in raw]
        return {'items':items,'total':len(items)}
    raw=_allowed_items(_catalog_cache.get('jellyfin-catalog-cards',_jellyfin_catalog_cards),policy)
    offset=max(0,int(offset or 0)); limit=max(1,min(5000,int(limit or 2000)))
    items=[]
    for x in raw[offset:offset+limit]:
        row=_media_item(x)
        row['overview']=(row.get('overview') or '')[:400] or None
        row['added']=(x.get('DateCreated') or '')[:10] or None
        items.append({**row,**_catalog_state(x)})
    return {'items':items,'total':len(raw),'start_index':offset}


_STUDIO_KINDS={'movie':'Movie','movies':'Movie','film':'Movie','films':'Movie','studio':'Movie','studios':'Movie',
               'series':'Series','show':'Series','shows':'Series','network':'Series','networks':'Series'}


def _studio_names(x):
    """Studio (films) or network (series) names on one Jellyfin DTO, de-duplicated, first three only:
    later entries are usually co-producers and would scatter a title across many small groups."""
    out=[]; seen=set()
    for s in (x.get('Studios') or []):
        name=((s.get('Name') if isinstance(s,dict) else s) or '').strip()
        if name and name.lower() not in seen:
            seen.add(name.lower()); out.append(name)
    return out[:3]


def _studio_groups(user, kind):
    raw=_allowed_items(_catalog_cache.get('jellyfin-catalog-cards',_jellyfin_catalog_cards),policy_for(user))
    groups={}
    for x in raw:
        if x.get('Type')!=kind: continue
        for name in _studio_names(x):
            group=groups.setdefault(name.lower(),{'name':name,'items':[]})
            group['items'].append(x)
    return groups


def _newest_first(items):
    return sorted(items,key=lambda x:(x.get('DateCreated') or '',x.get('Name') or ''),reverse=True)


@router.get('/providers/jellyfin/studios')
def native_jellyfin_studios(user=Depends(auth.get_current_user), type: str='movie', limit: int=24, preview: int=6):
    """Studios (type=movie) or networks (type=series) with the most titles in the library, each with a few
    titles for its artwork. Built from the cached catalogue, so it costs no extra Jellyfin calls."""
    kind=_STUDIO_KINDS.get((type or '').lower(),'Movie')
    limit=max(1,min(limit,60)); preview=max(0,min(preview,12))
    groups=[g for g in _studio_groups(user,kind).values() if len(g['items'])>=2]
    groups.sort(key=lambda g:(-len(g['items']),g['name'].lower()))
    rows=[]
    for g in groups[:limit]:
        # Titles with artwork lead, so the tile always has a picture when one exists.
        with_art=[x for x in _newest_first(g['items']) if _pick_image(x)]
        rows.append({'name':g['name'],'count':len(g['items']),'items':[_media_item(x) for x in with_art[:preview]]})
    return {'studios':rows,'kind':'network' if kind=='Series' else 'studio'}


@router.get('/providers/jellyfin/studios/items',response_model=MediaPage)
def native_jellyfin_studio_items(name: str, user=Depends(auth.get_current_user), type: str='movie',
                                 sort: str='added', start_index: int=0, limit: int=200):
    """Every film from one studio, or every series from one network."""
    kind=_STUDIO_KINDS.get((type or '').lower(),'Movie')
    group=_studio_groups(user,kind).get((name or '').strip().lower())
    items=group['items'] if group else []
    if sort=='name': items=sorted(items,key=lambda x:(x.get('SortName') or x.get('Name') or '').lower())
    elif sort=='rating': items=sorted(items,key=lambda x:-(x.get('CommunityRating') or 0))
    elif sort=='newest': items=sorted(items,key=lambda x:-(x.get('ProductionYear') or 0))
    else: items=_newest_first(items)
    start_index=max(0,start_index); limit=max(1,min(limit,500))
    page=items[start_index:start_index+limit]
    return {'items':[_media_item(x) for x in page],'total':len(items),'start_index':start_index}


@router.get('/providers/jellyfin/items-by-ids',response_model=MediaPage)
def native_jellyfin_items_by_ids(ids: str, user=Depends(auth.get_current_user)):
    """Full cards for up to 60 titles in the order given (AI picks chosen from the catalog)."""
    wanted=list(dict.fromkeys(i.strip() for i in ids.split(',') if re.fullmatch(r'[A-Za-z0-9_-]{1,64}',i.strip())))[:60]
    raw=_allowed_items(_items_in_order(wanted,jellyfin_user_id()),policy_for(user))
    return {'items':[_media_item(x) for x in raw],'total':len(raw),'start_index':0}
_ALBUM_PAGE=500          # Subsonic's maximum page size for getAlbumList2
_ALBUM_CAP=50000         # safety valve against runaway loops


def _genre_names(x):
    """Genres as a clean list. OpenSubsonic servers (Navidrome) send `genres: [{name}]`; older Subsonic
    servers only send one `genre` string, which some taggers join with ';'."""
    names=[g.get('name').strip() for g in (x.get('genres') or []) if isinstance(g,dict) and (g.get('name') or '').strip()]
    if not names and x.get('genre'):
        names=[g.strip() for g in str(x['genre']).split(';') if g.strip()]
    seen=[]
    for n in names:
        if n not in seen: seen.append(n)
    return seen


def _album_json(x):
    genres=_genre_names(x)
    return {'id':str(x.get('id')),'name':x.get('name') or x.get('title') or 'Untitled','artist':x.get('artist'),
            'artistId':str(x['artistId']) if x.get('artistId') else None,'coverArt':x.get('coverArt'),
            'year':x.get('year'),'songCount':x.get('songCount'),
            'genre':genres[0] if genres else None,'genres':genres,'duration':x.get('duration'),
            'explicit':is_explicit(x)}


def _all_albums(order):
    """Walk EVERY page. The old route fetched one page of 100, so larger libraries looked partially loaded."""
    albums=[]; offset=0
    while offset<_ALBUM_CAP:
        params={'type':order,'size':_ALBUM_PAGE,'offset':offset}
        if order=='byYear':
            params['fromYear']=9999
            params['toYear']=0
        page=subsonic('getAlbumList2',params).get('albumList2',{}).get('album',[]) or []
        albums.extend(_album_json(x) for x in page)
        if len(page)<_ALBUM_PAGE: break
        offset+=_ALBUM_PAGE
    return albums


_ALBUM_ORDERS={'name':'alphabeticalByName','artist':'alphabeticalByArtist','newest':'newest','recent':'recent','frequent':'frequent','random':'random','year':'byYear'}


@router.get('/providers/navidrome/search')
def native_navidrome_search(query: str, user=Depends(music_user)):
    query=query.strip()
    if len(query)<1: return {'songs':[]}
    result=subsonic('search3',{'query':query[:100],'songCount':100,'albumCount':0,'artistCount':0})
    return {'songs':_clean_music(user,[_song_json(x) for x in result.get('searchResult3',{}).get('song',[])])}


def _song_json(x):
    genres=_genre_names(x)
    return {'id':str(x.get('id')),'title':x.get('title') or 'Untitled','artist':x.get('artist'),'album':x.get('album'),
            'coverArt':x.get('coverArt'),'duration':x.get('duration'),'track':x.get('track'),
            'discNumber':x.get('discNumber'),
            'artistId':str(x['artistId']) if x.get('artistId') else None,
            'albumId':str(x['albumId']) if x.get('albumId') else None,
            'year':x.get('year'),'genre':genres[0] if genres else None,'explicit':is_explicit(x)}


@router.get('/providers/navidrome/albums')
def native_navidrome_albums(user=Depends(music_user), sort: str='name', offset: int=0, limit: int|None=None):
    order=_ALBUM_ORDERS.get(sort,'alphabeticalByName')
    if limit is not None:
        limit=max(1,min(limit,_ALBUM_PAGE))
    if order=='random': albums=_all_albums_limited(order,limit or 60)
    else: albums=_music_cache.get('albums:'+order,lambda: _all_albums(order))
    albums=_clean_music(user,albums)
    total=len(albums)
    if order!='random' and (offset or limit is not None):
        start=max(0,offset)
        albums=albums[start:start+(limit if limit is not None else total)]
    return {'albums':albums,'total':total}


def _all_albums_limited(order,size):
    page=subsonic('getAlbumList2',{'type':order,'size':min(size,_ALBUM_PAGE)}).get('albumList2',{}).get('album',[]) or []
    return [_album_json(x) for x in page]


def _all_artists():
    result=subsonic('getArtists')
    artists=[]
    for group in result.get('artists',{}).get('index',[]) or []:
        artists.extend(group.get('artist',[]) or [])
    return [{'id':str(x.get('id')),'name':x.get('name') or 'Unknown artist','coverArt':x.get('coverArt'),
             'albumCount':x.get('albumCount')} for x in artists]


@router.get('/providers/navidrome/artists')
def native_navidrome_artists(user=Depends(music_user)):
    artists=_music_cache.get('artists',_all_artists)  # no 200-artist cap any more
    return {'artists':artists,'total':len(artists)}


@router.get('/providers/navidrome/artists/{artist_id}/albums')
def native_navidrome_artist_albums(artist_id: str, user=Depends(music_user)):
    """Exact artist -> albums mapping (the app used to guess by matching artist *names*)."""
    result=subsonic('getArtist',{'id':artist_id})
    albums=(result.get('artist') or {}).get('album',[]) or []
    return {'albums':_clean_music(user,[_album_json(x) for x in albums])}


@router.get('/providers/navidrome/albums/{album_id}/songs')
def native_navidrome_album_songs(album_id: str, user=Depends(music_user)):
    result=subsonic('getAlbum',{'id':album_id})
    songs=(result.get('album') or {}).get('song',[]) or []
    songs=sorted(songs,key=lambda x:(x.get('discNumber') or 1,x.get('track') or 0))
    return {'songs':_clean_music(user,[_song_json(x) for x in songs])}


# Playlists, genres and artist profiles (all read from the Navidrome/Subsonic server).

def _playlist_json(x):
    return {'id':str(x.get('id')),'name':x.get('name') or 'Untitled playlist','songCount':x.get('songCount'),
            'coverArt':x.get('coverArt'),'owner':x.get('owner'),'comment':x.get('comment') or None,
            'duration':x.get('duration'),'public':bool(x.get('public')),'changed':x.get('changed')}


@router.get('/providers/navidrome/playlists')
def native_navidrome_playlists(user=Depends(music_user)):
    def load():
        raw=subsonic('getPlaylists').get('playlists',{}).get('playlist',[]) or []
        return sorted((_playlist_json(x) for x in raw),key=lambda p:(p['name'] or '').lower())
    playlists=_music_cache.get('playlists',load)
    return {'playlists':playlists,'total':len(playlists)}


@router.get('/providers/navidrome/playlists/{playlist_id}/songs')
def native_navidrome_playlist_songs(playlist_id: str, user=Depends(music_user)):
    """Tracks in server order (playlist order is meaningful, so it is never re-sorted)."""
    playlist=subsonic('getPlaylist',{'id':playlist_id}).get('playlist') or {}
    return {'playlist':_playlist_json(playlist) if playlist else None,
            'songs':_clean_music(user,[_song_json(x) for x in playlist.get('entry',[]) or []])}


@router.get('/providers/navidrome/genres')
def native_navidrome_genres(user=Depends(music_user)):
    def load():
        raw=subsonic('getGenres').get('genres',{}).get('genre',[]) or []
        out=[]
        for x in raw:
            name=(x.get('value') or x.get('name') or '').strip()
            if name: out.append({'name':name,'albumCount':x.get('albumCount') or 0,'songCount':x.get('songCount') or 0})
        return sorted(out,key=lambda g:(-g['albumCount'],g['name'].lower()))
    genres=_music_cache.get('genres',load)
    return {'genres':genres,'total':len(genres)}


@router.get('/providers/navidrome/genres/albums')
def native_navidrome_genre_albums(name: str, user=Depends(music_user), offset: int=0, limit: int=200):
    """Albums for one genre. The name travels as a query parameter because genres such as
    "Hip-Hop/Rap" contain characters that are not safe in a path segment."""
    name=name.strip()
    if not name: raise HTTPException(400,'Genre name is required')
    limit=max(1,min(limit,_ALBUM_PAGE)); offset=max(0,offset)
    page=subsonic('getAlbumList2',{'type':'byGenre','genre':name[:100],'size':limit,'offset':offset}).get('albumList2',{}).get('album',[]) or []
    albums=_clean_music(user,[_album_json(x) for x in page])
    return {'genre':name,'albums':albums,'total':len(albums)}


_artist_cache=_TTLCache(600)
_TAG_RE=re.compile(r'<[^>]+>')


def _clean_biography(text):
    """Last.fm-style biographies arrive as HTML with a trailing "Read more" link."""
    if not text: return None
    cleaned=_html.unescape(_TAG_RE.sub('',str(text))).strip()
    cleaned=re.sub(r'\s*Read more on Last\.fm\.?\s*$','',cleaned,flags=re.I).strip()
    return cleaned or None


def _artist_profile(artist_id):
    artist=subsonic('getArtist',{'id':artist_id}).get('artist') or {}
    if not artist: raise HTTPException(404,'Artist not found')
    info={}; top=[]
    try: info=subsonic('getArtistInfo2',{'id':artist_id,'count':10,'includeNotPresent':'false'}).get('artistInfo2') or {}
    except HTTPException: pass  # profile extras are optional; the albums are not
    if artist.get('name'):
        try: top=subsonic('getTopSongs',{'artist':artist['name'],'count':10}).get('topSongs',{}).get('song',[]) or []
        except HTTPException: pass
    albums=[_album_json(x) for x in artist.get('album',[]) or []]
    tally={}
    for a in albums:
        for g in a['genres']: tally[g]=tally.get(g,0)+1
    genres=[g for g,_ in sorted(tally.items(),key=lambda kv:(-kv[1],kv[0].lower()))]
    similar=[{'id':str(x.get('id')),'name':x.get('name') or 'Unknown artist','coverArt':x.get('coverArt'),
              'albumCount':x.get('albumCount')} for x in info.get('similarArtist',[]) or [] if x.get('id')]
    return {'id':str(artist.get('id') or artist_id),'name':artist.get('name') or 'Unknown artist',
            'coverArt':artist.get('coverArt'),'albumCount':artist.get('albumCount') or len(albums),
            'songCount':sum(a.get('songCount') or 0 for a in albums),
            'biography':_clean_biography(info.get('biography')),'musicBrainzId':info.get('musicBrainzId') or None,
            'lastFmUrl':info.get('lastFmUrl') or None,'genres':genres,'similarArtists':similar[:10],
            'topSongs':[_song_json(x) for x in top[:10]],'albums':albums}


def _names(entries):
    """OpenSubsonic lists ([{"name": ...}] or plain strings) as a list of names."""
    out=[]
    for entry in entries or []:
        name=entry.get('name') if isinstance(entry,dict) else entry
        if name and str(name).strip() and str(name).strip() not in out: out.append(str(name).strip())
    return out


def _album_profile(album_id):
    album=subsonic('getAlbum',{'id':album_id}).get('album') or {}
    if not album: raise HTTPException(404,'Album not found')
    info={}
    try: info=subsonic('getAlbumInfo2',{'id':album_id}).get('albumInfo') or {}
    except HTTPException: pass  # notes are optional (they come from Last.fm through Navidrome)
    songs=album.get('song') or []
    discs=sorted({s.get('discNumber') for s in songs if isinstance(s.get('discNumber'),int)})
    original=album.get('originalReleaseDate') or {}
    return {
        'id':str(album.get('id') or album_id),'name':album.get('name') or 'Untitled',
        'artist':album.get('artist'),'artistId':str(album['artistId']) if album.get('artistId') else None,
        'year':album.get('year'),'originalYear':original.get('year') if isinstance(original,dict) else None,
        'genres':_genre_names(album),'songCount':album.get('songCount') or len(songs),
        'duration':album.get('duration'),'playCount':album.get('playCount'),
        'discCount':len(discs) or 1,
        'recordLabels':_names(album.get('recordLabels')),
        'releaseTypes':_names(album.get('releaseTypes')),
        'isCompilation':bool(album.get('isCompilation')),
        'notes':_clean_biography(info.get('notes')),
        'lastFmUrl':info.get('lastFmUrl') or None,'musicBrainzId':info.get('musicBrainzId') or album.get('musicBrainzId') or None,
        'explicit':is_explicit(album),
    }


@router.get('/providers/navidrome/albums/{album_id}/info')
def native_navidrome_album_info(album_id: str, user=Depends(music_user)):
    """Album details for the album page: notes, label, release type, original year, play count, discs."""
    profile=_artist_cache.get('album:'+album_id,lambda: _album_profile(album_id))
    if policy_for(user).block_explicit_music and profile.get('explicit'):
        raise HTTPException(404,'Album not found')
    return profile


@router.get('/providers/navidrome/artists/{artist_id}')
def native_navidrome_artist(artist_id: str, user=Depends(music_user)):
    """Artist profile: biography, genres, top songs, similar artists and discography."""
    profile=_artist_cache.get('artist:'+artist_id,lambda: _artist_profile(artist_id))
    if policy_for(user).block_explicit_music:
        profile={**profile,'topSongs':_clean_music(user,profile.get('topSongs') or []),
                 'albums':_clean_music(user,profile.get('albums') or [])}
    return profile


def _format_lrc_stamp(ms):
    ms=max(0,int(ms)); minutes,rest=divmod(ms,60000); seconds,millis=divmod(rest,1000)
    return f'[{minutes:02d}:{seconds:02d}.{millis//10:02d}]'


def _lyrics_payload(result):
    """Normalise an OpenSubsonic getLyricsBySongId response to {found, synced, plain}. Prefers synced lyrics."""
    entries=((result or {}).get('lyricsList') or {}).get('structuredLyrics') or []
    synced=next((e for e in entries if e.get('synced') and e.get('line')),None)
    plain=next((e for e in entries if not e.get('synced') and e.get('line')),None)
    out={'found':False,'synced':None,'plain':None,'instrumental':False,'source':'library'}
    if synced:
        offset=int(synced.get('offset') or 0)
        out['synced']='\n'.join(f"{_format_lrc_stamp((l.get('start') or 0)+offset)}{(l.get('value') or '').strip()}" for l in synced['line'])
    if plain:
        out['plain']='\n'.join((l.get('value') or '').rstrip() for l in plain['line'])
    elif synced:
        out['plain']='\n'.join((l.get('value') or '').strip() for l in synced['line'])
    out['found']=bool((out['synced'] or '').strip() or (out['plain'] or '').strip())
    return out


@router.get('/providers/navidrome/songs/{song_id}/lyrics')
def native_navidrome_song_lyrics(song_id: str, user=Depends(music_user)):
    """Lyrics stored with the track (embedded tags or .lrc sidecars) via the OpenSubsonic lyrics extension.
    Servers without that extension, or tracks without lyrics, answer `found: false` so apps can fall back
    to a public lookup instead of showing an error."""
    if not song_id or len(song_id)>256: raise HTTPException(400,'Invalid song ID')
    if policy_for(user).block_explicit_music:
        song=subsonic('getSong',{'id':song_id}).get('song')
        if song: _require_song_allowed(song, user)
    try:
        return _lyrics_payload(subsonic('getLyricsBySongId',{'id':song_id}))
    except HTTPException:
        return {'found':False,'synced':None,'plain':None,'instrumental':False,'source':'library'}


@router.post('/providers/navidrome/refresh')
def native_navidrome_refresh(user=Depends(music_user)):
    """Drop cached album/artist lists (used by pull-to-refresh after a library scan)."""
    _music_cache.clear(); _artist_cache.clear()
    try:
        import radio
        radio._song_index_cache.clear()
        radio._status_cache.clear()
    except Exception:
        pass
    return {'status':'ok'}


def _subsonic_url(endpoint, extra):
    base=env('NAVIDROME_URL'); username=env('NAVIDROME_USERNAME'); password=os.getenv('NAVIDROME_PASSWORD','')
    if not base or not username or not password: raise HTTPException(503,'Navidrome is not configured')
    salt=os.urandom(12).hex(); token=hashlib.md5((password+salt).encode()).hexdigest()
    q={'u':username,'t':token,'s':salt,'v':'1.16.1','c':'HomeAV',**extra}
    return base+'/rest/'+endpoint+'.view?'+urllib.parse.urlencode(q)


@router.get('/providers/navidrome/cover-art/{cover_art}')
def native_navidrome_cover_art(cover_art: str, user=Depends(music_user), size: int=600):
    # Subsonic coverArt IDs are opaque provider IDs, never URLs or filesystem paths.
    if not cover_art or len(cover_art)>256 or any(c in cover_art for c in '/\\?#'):
        raise HTTPException(400,'Invalid cover art identifier')
    url=_subsonic_url('getCoverArt',{'id':cover_art,'size':max(80,min(size,1600))})
    try:
        with urllib.request.urlopen(urllib.request.Request(url),timeout=20) as r:
            ctype=r.headers.get('Content-Type','image/jpeg')
            body=r.read()
            if ctype.startswith('application/json') or ctype.startswith('text/'):
                # Subsonic reports errors (e.g. unknown art) as HTTP 200 + a JSON/XML body.
                raise HTTPException(404,'Cover art not available')
            return Response(content=body,media_type=ctype,headers={'Cache-Control':'private, max-age=604800','X-Content-Type-Options':'nosniff'})
    except urllib.error.HTTPError as e: raise HTTPException(404 if e.code==404 else 502,'Navidrome cover art could not be loaded')
    except (urllib.error.URLError,TimeoutError,OSError): raise HTTPException(502,'Navidrome cover art service is unreachable')


@router.get('/providers/seerr/search')
def native_seerr_search(query: str, user=Depends(requests_user)):
    result=search_request_media(query,user)
    # Map Seerr catalogue response to the established Swift model field names.
    return {'results':_native_seerr_shape(result['results'])}

def _native_seerr_shape(results):
    """Map catalogue entries to the field names the Swift `SeerrResult` model decodes."""
    return [{'id':x['id'],'media_type':x['media_type'],'title':x['title'],'name':x['title'],
        'overview':x.get('overview'),'release_date':(x.get('year')+'-01-01') if x.get('year') else None,
        'first_air_date':(x.get('year')+'-01-01') if x.get('year') else None,
        'poster_path':None,'mediaInfo':({'status':x.get('media_status')} if x.get('media_status') is not None else None),
        # Apple TV posters are drawn ~520 px wide; w342 is TMDB's closest size above w185.
        'poster_url':x['poster_url'].replace('/t/p/w185/','/t/p/w342/') if x.get('poster_url') else None} for x in results]


_SEERR_DISCOVER={'trending':('/api/v1/discover/trending',None),
                 'movies':('/api/v1/discover/movies','movie'),
                 'tv':('/api/v1/discover/tv','tv'),
                 'upcoming':('/api/v1/discover/movies/upcoming','movie')}


@router.get('/providers/seerr/discover')
def native_seerr_discover(category: str='trending', user=Depends(requests_user)):
    """Browse rows for the Requests home (Trending, Popular Films, Popular Series, Upcoming)."""
    if category not in _SEERR_DISCOVER:
        raise HTTPException(400,'category must be one of: '+', '.join(sorted(_SEERR_DISCOVER)))
    base=env('SEERR_URL'); key=os.getenv('SEERR_API_KEY','').strip()
    if not base or not key:
        raise HTTPException(503,'Seerr is not configured: set SEERR_URL and SEERR_API_KEY')
    path,media_type=_SEERR_DISCOVER[category]
    try:
        payload=http_json(base+path+'?'+urllib.parse.urlencode({'page':1}),{'X-Api-Key':key,'Accept':'application/json'})
    except HTTPException as exc:
        if exc.status_code==502:
            raise HTTPException(502,'Could not load Seerr discovery. Verify its API key and server connectivity.')
        raise
    return {'results':_native_seerr_shape(_seerr_results(payload,default_type=media_type,limit=20))}


@router.post('/providers/seerr/requests',status_code=201)
def native_seerr_request(body: dict, user=Depends(requests_user)):
    media_type=body.get('media_type'); media_id=body.get('media_id')
    if media_type not in ('movie','tv'): raise HTTPException(400,'media_type must be movie or tv')
    if isinstance(media_id,bool) or not str(media_id or '').isdigit(): raise HTTPException(400,'media_id must be a numeric TMDB ID')
    return seerr_request(media_type,str(media_id))


# ---------------------------------------------------------------- Playback tickets

class PlaybackTicket(BaseModel):
    playback_token: str
    expires_in: int
    stream_url: str
    plan: str | None = None   # e.g. "Direct stream" or "Transcoding video" - shown by the player
    mode: str | None = None   # "direct" (progressive file) or "hls" (Jellyfin remux/transcode)
    audio_index: int | None = None   # audio stream the server chose (language preference or file default)


_PLAYABLE_TYPES={'Movie','Episode','Video','MusicVideo','Trailer'}


@router.post('/providers/jellyfin/items/{item_id}/playback-token',response_model=PlaybackTicket)
def native_jellyfin_playback_ticket(item_id: str, user=Depends(auth.get_current_user), quality: str='auto',
                                 audio: int|None=None, subtitle: int|None=None, burn: bool=False, compatibility: bool=False,
                                 fallback: int=0, direct: bool=True, audio_language: str|None=None,
                                 start: float=0, warm: bool=False, clock: bool=False, captions: bool=False):
    """Issue a long-lived capability for one title and point the app at the HLS stream.

    AVPlayer cannot play Matroska/most raw files, and the old route handed it the original file with a
    120-second token - so playback either never started or died after two minutes. HLS is remuxed or
    transcoded by Jellyfin into something every Apple device can decode.

    `warm=true` starts Jellyfin's HLS session in the background while this response travels back to the
    app, at `start` seconds (the resume point), so the first segment is already there when AVPlayer asks.

    `clock=true` adds the film-clock track the app uses to keep captions on the picture (see stream_clock);
    `captions=true` adds the title's text subtitles beside it, for Picture in Picture and AirPlay.
    """
    from backend_downloads import tickets, PLAYBACK_TTL_SECONDS
    if not item_id or len(item_id)>256: raise HTTPException(400,'Invalid media ID')
    item=jellyfin_item(item_id,'MediaSources')
    require_item_allowed(item,user)
    kind=item.get('Type')
    if kind and kind not in _PLAYABLE_TYPES:
        raise HTTPException(400,'This item cannot be played directly; choose a film or an episode')
    token=tickets.issue(user.id,item_id,ttl=PLAYBACK_TTL_SECONDS)
    quoted=urllib.parse.quote(item_id,safe='')
    prefs={'quality':quality if quality in QUALITY_PRESETS else 'auto'}
    if audio is None and audio_language:
        audio=_audio_for_language(item,audio_language)
    if audio is not None: prefs['audio']=audio
    # Fallback ladder: 0 = pass-through where Apple decoders allow it, 1 = full H.264/AAC transcode at high
    # quality, 2 = strict 720p stereo MPEG-TS. `compatibility=true` is the original spelling of tier 2.
    tier=2 if compatibility else max(0,min(2,fallback))
    if tier==2: prefs['compatibility']=1
    elif tier==1: prefs['fallback']=1
    if subtitle is not None and burn: prefs['subtitle']=subtitle; prefs['burn']=1
    if clock and tier==0:
        prefs['clock']=1
        if captions: prefs['captions']=1
    chosen_audio=(_selected_audio(item,audio) or {}).get('Index')
    # Direct play: an MP4/M4V/MOV file whose video and audio Apple decoders take as-is is handed to AVPlayer
    # as the original file (byte ranges through the capability proxy). No ffmpeg session has to start, so
    # the picture appears almost at once and seeking is a plain range request. Everything else is left to
    # Jellyfin's HLS remux/transcode below.
    if direct and tier==0 and not (subtitle is not None and burn) and _direct_play_enabled():
        if direct_play_blocker(item,prefs['quality'],audio) is None:
            ext=_remember_direct_source(item_id,item)
            _remember_stream_session(token,item)
            return PlaybackTicket(playback_token=token,expires_in=PLAYBACK_TTL_SECONDS,
                                  stream_url=f'/api/v1/providers/stream/{token}/{quoted}/stream.{ext}',
                                  plan='Direct play',mode='direct',audio_index=chosen_audio)
    # The HLS session is fixed when the ticket is issued: the playlist request reuses these parameters
    # (no second item lookup, one PlaySessionId for the ticket's life) and the session can be warmed and
    # later stopped by token.
    prefs_query=urllib.parse.urlencode(prefs)
    try:
        params=_hls_params_from_prefs(item,str(user.id),prefs)
        _remember_stream_session(token,item,prefs_query,params)
        if warm: _warm_hls_async(item_id,params,start)
    except Exception:
        pass   # the playlist request builds its own parameters, exactly as before
    return PlaybackTicket(playback_token=token,expires_in=PLAYBACK_TTL_SECONDS,
                          stream_url=f'/api/v1/providers/stream/{token}/{quoted}/master.m3u8?'+prefs_query,
                          plan=stream_plan(item,prefs['quality'],audio,tier),mode='hls',audio_index=chosen_audio)


@router.post('/providers/navidrome/songs/{song_id}/playback-token',response_model=PlaybackTicket)
def native_navidrome_playback_ticket(song_id: str, user=Depends(music_user)):
    from backend_downloads import tickets, PLAYBACK_TTL_SECONDS
    if not song_id or len(song_id)>256: raise HTTPException(400,'Invalid song ID')
    get_navidrome_playback_source(song_id,user)
    token=tickets.issue(user.id,'music-'+song_id,ttl=PLAYBACK_TTL_SECONDS)
    return PlaybackTicket(playback_token=token,expires_in=PLAYBACK_TTL_SECONDS,stream_url='/api/v1/providers/playback/music-'+urllib.parse.quote(song_id,safe=''))


# ---------------------------------------------------------------- Stream sessions (instant start)
# What a playback ticket resolved to, kept per token: the item's media sources (so playlist, subtitle and
# range requests do not each cost a Jellyfin lookup) and, for HLS, the exact Jellyfin parameters including
# the PlaySessionId. In-process and best effort: a miss simply falls back to a fresh lookup.

_stream_sessions={}
_stream_sessions_lock=threading.Lock()
_STREAM_SESSION_LIMIT=256
_STREAM_SESSION_TTL=6*60*60
_warm_slots=threading.BoundedSemaphore(4)
_item_sources_cache={}
_item_sources_lock=threading.Lock()
_ITEM_SOURCES_TTL=15


def _cached_item_sources(item_id, refresh=False):
    """Short-lived cache for `jellyfin_item(item_id, 'MediaSources')` so playback-token, playback-options
    and direct-play range setup do not each trigger duplicate Jellyfin metadata lookups."""
    now=time.time()
    if not refresh:
        with _item_sources_lock:
            hit=_item_sources_cache.get(item_id)
        if hit and hit[0]>now: return hit[1]
    item=jellyfin_item(item_id,'MediaSources')
    with _item_sources_lock:
        if len(_item_sources_cache)>256: _item_sources_cache.clear()
        _item_sources_cache[item_id]=(now+_ITEM_SOURCES_TTL,item)
    return item


def _invalidate_item_caches(item_id):
    """Clear cached MediaSources for `item_id` (e.g. after downloading a new remote subtitle)."""
    with _item_sources_lock:
        _item_sources_cache.pop(item_id,None)
    with _stream_sessions_lock:
        for entry in _stream_sessions.values():
            cached=entry.get('item')
            if isinstance(cached,dict) and str(cached.get('Id') or '')==str(item_id):
                entry['item']=None


def _session_key(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def _remember_stream_session(token, item, prefs_query=None, params=None):
    entry={'expires':time.time()+_STREAM_SESSION_TTL,'item':item,'prefs_query':prefs_query,'params':params,'warm_cache':{}}
    with _stream_sessions_lock:
        if len(_stream_sessions)>=_STREAM_SESSION_LIMIT:
            now=time.time()
            for key in [k for k,v in _stream_sessions.items() if v['expires']<now]: _stream_sessions.pop(key,None)
            while len(_stream_sessions)>=_STREAM_SESSION_LIMIT:
                _stream_sessions.pop(next(iter(_stream_sessions)))   # oldest first (insertion order)
        _stream_sessions[_session_key(token)]=entry


def _stream_session(token):
    with _stream_sessions_lock:
        entry=_stream_sessions.get(_session_key(token))
        if not entry or entry['expires']<=time.time():
            return None
        return dict(entry)


def _store_warm_cache(play_session_id, path, body, ctype):
    if not play_session_id: return
    with _stream_sessions_lock:
        for entry in _stream_sessions.values():
            if (entry.get('params') or {}).get('PlaySessionId')==play_session_id:
                cache=entry.setdefault('warm_cache',{})
                if len(cache)<6: cache[path]=(body,ctype)
                break


def _take_warm_cache(token, path):
    with _stream_sessions_lock:
        entry=_stream_sessions.get(_session_key(token))
        if not entry or entry['expires']<=time.time(): return None
        cache=entry.get('warm_cache')
        return cache.pop(path,None) if cache else None


def _session_item(token, item_id):
    """The item a ticket was issued for, from the session when known, otherwise from Jellyfin."""
    entry=_stream_session(token)
    if entry and entry.get('item'): return entry['item']
    return jellyfin_item(item_id,'MediaSources')


def _stream_device(user_id):
    return 'homeav-'+hashlib.sha256(str(user_id).encode()).hexdigest()[:16]


def _hls_params_from_prefs(item, user_id, prefs):
    """Jellyfin master-playlist parameters for the preferences carried in a ticket's stream URL."""
    quality=str(prefs.get('quality','auto'))
    return hls_master_params(
        item,_stream_device(user_id),quality if quality in QUALITY_PRESETS else 'auto',
        audio=_int_or_none(prefs.get('audio')),subtitle=_int_or_none(prefs.get('subtitle')),
        burn=str(prefs.get('burn'))=='1',force_transcode=str(prefs.get('compatibility'))=='1',
        fallback=_int_or_none(prefs.get('fallback')) or 0)


def _strip_jf_prefix(url, jf_base=''):
    """Strip scheme/host and any reverse-proxy subpath from a Jellyfin playlist URI."""
    cleaned = re.sub(r'^https?://[^/]+', '', url or '')
    base_path = urllib.parse.urlsplit(jf_base).path.rstrip('/') if jf_base else ''
    if base_path and cleaned.startswith(base_path + '/'):
        cleaned = cleaned[len(base_path):]
    return cleaned


def _first_variant(master, jf_base=''):
    """(path, query) of the first variant playlist in a Jellyfin master playlist, relative to /Videos/{id}/."""
    variant=next((l.strip() for l in master.splitlines() if l.strip() and not l.startswith('#')),None)
    if not variant: return None
    variant=_strip_jf_prefix(variant, jf_base)
    variant=re.sub(r'^/?Videos/[^/]+/','',variant)
    path,_,query=variant.partition('?')
    return path,query


def _segment_at(playlist, start=0.0):
    """URI of the media segment that contains `start` seconds (the first one for a fresh start)."""
    elapsed=0.0; duration=None; last=None
    for line in playlist.splitlines():
        line=line.strip()
        if line.startswith('#EXTINF:'):
            try: duration=float(line[8:].split(',')[0])
            except ValueError: duration=0.0
        elif line and not line.startswith('#'):
            last=line
            if duration is None: continue
            elapsed+=duration; duration=None
            if elapsed>max(0.0,start or 0.0): return line
    return last


def _warm_hls(item_id, params, start=0.0):
    """Walk master playlist -> stream playlist -> the segment at `start`, exactly as AVPlayer is about to.
    Jellyfin answers a segment request once ffmpeg has written it, so when this returns the session is
    running at the right position. Rewritten playlists are stored in the stream session so AVPlayer gets
    master.m3u8 and the variant playlist in <1 ms without repeating those upstream round-trips."""
    quoted=urllib.parse.quote(item_id,safe='')
    play_session_id=params.get('PlaySessionId') if isinstance(params,dict) else None
    jf_base=env('JELLYFIN_URL')
    try:
        with jellyfin_open(f'/Videos/{quoted}/master.m3u8',params,{'Accept':'*/*'},timeout=20) as r:
            master=r.read().decode('utf-8','replace')
        if play_session_id:
            _store_warm_cache(play_session_id,'master.m3u8',rewrite_playlist(master,item_id,jf_base),'application/vnd.apple.mpegurl')
        variant=_first_variant(master, jf_base)
        if not variant: return False
        path,query=variant
        with jellyfin_open(f'/Videos/{quoted}/{path}',query,{'Accept':'*/*'},timeout=30) as r:
            playlist=r.read().decode('utf-8','replace')
        if play_session_id:
            _store_warm_cache(play_session_id,path,rewrite_playlist(playlist,item_id,jf_base),'application/vnd.apple.mpegurl')
        segment=_segment_at(playlist,start)
        if not segment: return False
        segment=_strip_jf_prefix(segment, jf_base)
        seg_path,_,seg_query=segment.partition('?')
        if seg_path.startswith('/'):
            if not seg_path.startswith('/Videos/'): return False
            full=seg_path
        else:
            folder=path.rsplit('/',1)[0]+'/' if '/' in path else ''
            full=f'/Videos/{quoted}/{folder}{seg_path}'
        with jellyfin_open(full,seg_query,{'Accept':'*/*'},timeout=45) as r:
            r.read(1)
        return True
    except Exception:
        return False


def _warm_hls_async(item_id, params, start=0.0):
    if not _warm_slots.acquire(blocking=False): return
    def run():
        try: _warm_hls(item_id,dict(params),start)
        finally: _warm_slots.release()
    threading.Thread(target=run,name='homeav-hls-warm',daemon=True).start()


def _stop_hls_session(params):
    """Ask Jellyfin to end one HLS session now instead of leaving ffmpeg running until its idle timeout."""
    try:
        jellyfin_open('/Videos/ActiveEncodings',{'deviceId':params['DeviceId'],'playSessionId':params['PlaySessionId']},
                      timeout=8,method='DELETE').close()
        return True
    except Exception:
        return False


def _relay(upstream, size):
    """Stream an upstream body. The first chunk is passed on as soon as any bytes arrive (AVPlayer starts
    parsing headers and the first frames straight away); the rest goes in large chunks for throughput."""
    try:
        read_now=getattr(upstream,'read1',None)
        chunk=read_now(64*1024) if read_now else upstream.read(size)
        while chunk:
            yield chunk
            chunk=upstream.read(size)
    finally: upstream.close()


# ---------------------------------------------------------------- HLS proxy

_SAFE_STREAM_PATH=re.compile(r'^[A-Za-z0-9_\-./]+$')
_STRIP_QUERY_KEYS={'api_key','apikey','x-emby-token','x-mediabrowser-token','token'}
_PLAYLIST_TYPES=('mpegurl',)


# Streaming quality presets: id -> (label, max bitrate in bit/s, max height). `auto` uses the server default
# (HOMEAV_MAX_STREAMING_BITRATE, 120 Mbps so UHD remuxes are passed through untouched on a home network);
# apps pick a preset per user. `compat` always transcodes to H.264/AAC and is the manual escape hatch for
# files whose pass-through looks wrong on a particular TV or server version.
QUALITY_PRESETS = {
    'auto': ('Auto', None, None),
    'original': ('Original (direct if possible)', 120_000_000, None),
    '4k': ('4K · up to 120 Mbps', 120_000_000, 2160),
    '4khdr': ('4K HDR10 · source/device dependent', 120_000_000, 2160),
    '4kdv': ('4K Dolby Vision · direct-play dependent', 120_000_000, 2160),
    '1080p': ('1080p · 12 Mbps', 12_000_000, 1080),
    '720p': ('720p · 4 Mbps', 4_000_000, 720),
    '480p': ('480p · 1.5 Mbps', 1_500_000, 480),
    'compat': ('Compatibility · H.264 1080p', 20_000_000, 1080),
}

_DEFAULT_MAX_BITRATE = 120_000_000


def _default_max_bitrate():
    return _int_or_none(os.getenv('HOMEAV_MAX_STREAMING_BITRATE')) or _DEFAULT_MAX_BITRATE


def _audio_copy_codecs():
    """Audio codecs passed through untouched. MP3 is deliberately absent: it is not a valid Apple HLS
    fragmented-MP4 audio format, so MP3 tracks are re-encoded to AAC instead of failing on the device."""
    raw=os.getenv('HOMEAV_HLS_AUDIO_CODECS','aac,ac3,eac3')
    return [c.strip().lower() for c in raw.split(',') if c.strip()]


# ---- Source analysis -------------------------------------------------------------------------------------
# Decide up front what Apple decoders cannot take as-is, instead of waiting for AVPlayer to fail.

def _media_streams(item):
    sources=(item or {}).get('MediaSources') or []
    return (sources[0].get('MediaStreams') if sources else None) or []


def _primary_video(item):
    """First real video stream (embedded cover art is reported as a video stream too)."""
    art={'mjpeg','png','bmp','gif','webp'}
    return next((s for s in _media_streams(item) if s.get('Type')=='Video' and (s.get('Codec') or '').lower() not in art),None)


def _selected_audio(item, index=None):
    audios=[s for s in _media_streams(item) if s.get('Type')=='Audio']
    if index is not None:
        hit=next((s for s in audios if s.get('Index')==index),None)
        if hit: return hit
    sources=(item or {}).get('MediaSources') or []
    default=sources[0].get('DefaultAudioStreamIndex') if sources else None
    return next((s for s in audios if s.get('Index')==default),None) or (audios[0] if audios else None)


def video_copy_blockers(item):
    """Reasons the source video cannot be handed to an Apple decoder unchanged (empty list = safe to copy)."""
    video=_primary_video(item)
    if not video: return []
    codec=(video.get('Codec') or '').lower()
    profile=(video.get('Profile') or '').lower()
    depth=_int_or_none(video.get('BitDepth'))
    reasons=[]
    if codec=='h264':
        if (depth or 8)>8 or any(x in profile for x in ('high 10','high 4:2:2','high 4:4:4','hi10','hi422','hi444')):
            reasons.append('10-bit or 4:2:2 H.264 is not supported by Apple decoders')
        level=_int_or_none(video.get('Level'))
        if level and level>52: reasons.append(f'H.264 level {level/10:g} is above what Apple decoders support')
    elif codec in ('hevc','h265'):
        if any(x in profile for x in ('rext','4:4:4','4:2:2','scc')) or (depth or 8)>10:
            reasons.append('This HEVC profile is not supported by Apple decoders')
    elif codec and codec not in ('av1',):
        reasons.append(f'{codec.upper()} video is not supported by Apple decoders')
    elif codec=='av1':
        reasons.append('AV1 is only supported on the newest Apple hardware')
    range_type=str(video.get('VideoRangeType') or '').lower()
    if _int_or_none(video.get('DvProfile'))==7 or 'withel' in range_type:
        reasons.append('Dolby Vision profile 7 (dual layer) cannot be decoded by Apple devices')
    return reasons


def audio_needs_transcode(audio):
    return bool(audio) and (audio.get('Codec') or '').lower() not in _audio_copy_codecs()


# ---- Direct play ----------------------------------------------------------------------------------------

_DIRECT_CONTAINERS={'mp4':'mp4','m4v':'m4v','mov':'mov'}
_DIRECT_AUDIO={'aac','ac3','eac3','alac','mp3'}
_LANGUAGE_ALIASES={'en':{'en','eng'},'fr':{'fr','fre','fra'},'de':{'de','ger','deu'},'es':{'es','spa'},
                   'it':{'it','ita'},'pt':{'pt','por'},'nl':{'nl','dut','nld'},'ja':{'ja','jpn'},'ko':{'ko','kor'},
                   'zh':{'zh','chi','zho'},'ar':{'ar','ara'},'hi':{'hi','hin'}}


def _direct_play_enabled():
    return os.getenv('HOMEAV_DIRECT_PLAY','true').strip().lower() not in ('0','false','no','off')


def _direct_container(item):
    """'mp4' / 'm4v' / 'mov' when the source is an MP4-family file AVPlayer can open progressively."""
    sources=(item or {}).get('MediaSources') or []
    if not sources: return None
    names=[p.strip().lower() for p in str(sources[0].get('Container') or '').split(',') if p.strip()]
    path=str(sources[0].get('Path') or '').lower()
    ext=path.rsplit('.',1)[-1] if '.' in path else ''
    if ext in _DIRECT_CONTAINERS: return _DIRECT_CONTAINERS[ext]
    if any(n in ('matroska','webm','avi','mpegts','asf','flv','ogg') for n in names): return None
    for name in names:
        if name in _DIRECT_CONTAINERS: return _DIRECT_CONTAINERS[name]
    return None


def direct_play_blocker(item, quality='auto', audio=None):
    """Why this title cannot be played as the original file (None = it can). Conservative on purpose:
    anything doubtful goes to Jellyfin's HLS path, which handles it."""
    if not _direct_container(item): return 'container is not MP4/M4V/MOV'
    video=_primary_video(item)
    if not video: return 'no video stream'
    codec=(video.get('Codec') or '').lower()
    if codec not in ('h264','hevc','h265'): return f'{codec or "unknown"} video'
    if video_copy_blockers(item): return 'video profile needs conversion'
    # AVPlayer only plays HEVC in MP4 when it is tagged hvc1 (dvh1 for Dolby Vision); hev1 needs a remux.
    # An untagged HEVC stream is treated as hev1: AVPlayer then plays the sound over a black picture, so
    # only a confirmed hvc1/dvh1 tag is handed over as the original file (same AVFoundation on iOS and tvOS).
    tag=(video.get('CodecTag') or '').lower()
    if codec in ('hevc','h265') and tag not in ('hvc1','dvh1'): return f'HEVC tagged {tag or "unknown"}'
    # MP4 files written by older tools can carry interlaced or anamorphic H.264 that AVPlayer opens but
    # renders without a picture; Jellyfin's HLS path deinterlaces and normalises those.
    if video.get('IsInterlaced'): return 'interlaced video'
    selected=_selected_audio(item,audio)
    if selected and (selected.get('Codec') or '').lower() not in _DIRECT_AUDIO:
        return f'{(selected.get("Codec") or "unknown").upper()} audio'
    # A non-default audio track cannot be selected inside a progressive file reliably; Jellyfin remuxes it.
    sources=(item or {}).get('MediaSources') or []
    default_audio=sources[0].get('DefaultAudioStreamIndex') if sources else None
    if default_audio is None:
        default_audio=(_selected_audio(item,None) or {}).get('Index')
    if audio is not None and selected and default_audio is not None and selected.get('Index')!=default_audio:
        return 'alternate audio track'
    _, bitrate, height = QUALITY_PRESETS.get(quality,QUALITY_PRESETS['auto'])
    if quality=='compat': return 'compatibility preset'
    source_rate=_int_or_none(sources[0].get('Bitrate')) if sources else None
    if source_rate and source_rate>(bitrate or _default_max_bitrate()): return 'above the quality limit'
    if height and (_int_or_none(video.get('Height')) or 0)>height: return 'above the resolution limit'
    return None


def _audio_for_language(item, code):
    """Index of the first audio track in the preferred language, or None for the file default."""
    code=(code or '').strip().lower()
    if not code: return None
    wanted=_LANGUAGE_ALIASES.get(code,{code})
    hit=next((s for s in _media_streams(item) if s.get('Type')=='Audio' and str(s.get('Language') or '').lower() in wanted),None)
    return hit.get('Index') if hit else None


# Media source per directly played item, so the many range requests AVPlayer makes while starting and
# seeking do not each cost a Jellyfin item lookup.
_direct_sources={}
_direct_sources_lock=threading.Lock()
_DIRECT_SOURCE_TTL=600


def _remember_direct_source(item_id, item):
    sources=(item or {}).get('MediaSources') or []
    source_id=str((sources[0].get('Id') if sources else None) or item_id)
    ext=_direct_container(item) or 'mp4'
    with _direct_sources_lock:
        if len(_direct_sources)>512: _direct_sources.clear()
        _direct_sources[item_id]=(time.time()+_DIRECT_SOURCE_TTL,source_id,ext)
    return ext


def _direct_source_id(item_id):
    with _direct_sources_lock:
        hit=_direct_sources.get(item_id)
    if hit and hit[0]>time.time(): return hit[1]
    item=jellyfin_item(item_id,'MediaSources')
    sources=(item or {}).get('MediaSources') or []
    source_id=str((sources[0].get('Id') if sources else None) or item_id)
    _remember_direct_source(item_id,item)
    return source_id


def stream_plan(item, quality='auto', audio=None, tier=0):
    """Short, human-readable description of what the server will do with this title."""
    if quality=='compat': tier=max(tier,1)
    if tier>=2: return 'Compatibility mode · 720p H.264 stereo'
    if tier==1: return 'Compatibility mode · H.264 / AAC'
    _, bitrate, height = QUALITY_PRESETS.get(quality,QUALITY_PRESETS['auto'])
    video=_primary_video(item)
    sources=(item or {}).get('MediaSources') or []
    source_rate=_int_or_none(sources[0].get('Bitrate')) if sources else None
    video_tx=bool(video_copy_blockers(item))
    if height and video and (_int_or_none(video.get('Height')) or 0)>height: video_tx=True
    if source_rate and source_rate>(bitrate or _default_max_bitrate()): video_tx=True
    audio_tx=audio_needs_transcode(_selected_audio(item,audio))
    if video_tx and audio_tx: return 'Transcoding video and audio'
    if video_tx: return 'Transcoding video'
    if audio_tx: return 'Direct video · converting audio'
    return 'Direct stream'


_AUDIO_NAMES={'eac3':'Dolby Digital+','ac3':'Dolby Digital','dts':'DTS','truehd':'Dolby TrueHD','aac':'AAC','flac':'FLAC','mp3':'MP3','opus':'Opus'}
_VIDEO_NAMES={'h264':'H.264','hevc':'HEVC','h265':'HEVC','av1':'AV1','vp9':'VP9','mpeg2video':'MPEG-2','vc1':'VC-1'}


def source_summary(item):
    """e.g. "4K · HEVC · HDR10 · Dolby Digital+ 5.1" - what the file actually is."""
    parts=[]
    video=_primary_video(item)
    if video:
        h=_int_or_none(video.get('Height')) or 0; w=_int_or_none(video.get('Width')) or 0
        if h or w: parts.append('4K' if (h>=1800 or w>=3400) else f'{h}p' if h else f'{w}w')
        codec=(video.get('Codec') or '').lower()
        if codec: parts.append(_VIDEO_NAMES.get(codec,codec.upper()))
        rng=str(video.get('VideoRangeType') or '').lower()
        if rng.startswith('dovi'): parts.append('Dolby Vision')
        elif 'hdr10plus' in rng: parts.append('HDR10+')
        elif 'hdr10' in rng or rng=='hdr': parts.append('HDR10')
        elif 'hlg' in rng: parts.append('HLG')
    audio=_selected_audio(item)
    if audio:
        codec=(audio.get('Codec') or '').lower()
        ch={1:'Mono',2:'Stereo',6:'5.1',8:'7.1'}.get(_int_or_none(audio.get('Channels')) or 0)
        parts.append(' '.join(x for x in (_AUDIO_NAMES.get(codec,codec.upper()) if codec else '',ch or '') if x))
    return ' · '.join(p for p in parts if p)


def hls_master_params(item, device_id, quality='auto', audio=None, subtitle=None, burn=False, force_transcode=False, fallback=0):
    """Query for Jellyfin's HLS master playlist.

    Tier 0 (default) passes H.264/HEVC and AAC/AC-3/E-AC-3 through untouched (HDR and Dolby Vision keep their
    metadata) and re-encodes only what Apple devices cannot decode: DTS/TrueHD/FLAC/MP3 audio, 10-bit H.264,
    HEVC Rext, dual-layer Dolby Vision, VC-1, MPEG-2 and so on. Surround tracks that need re-encoding become
    Dolby Digital+ 5.1 rather than being squeezed into AAC.
    Tier 1 (`fallback=1`, or the `compat` preset) is a full H.264/AAC transcode at up to 1080p / 20 Mbps.
    Tier 2 (`force_transcode`) is the strict 720p stereo MPEG-TS profile for anything that still fails.

    `audio` / `subtitle` are Jellyfin stream indexes. Subtitles are only passed to Jellyfin when `burn` is set
    (burned into the picture - the only option for image subtitles such as PGS); text subtitles are normally
    delivered as sidecar WebVTT through `subtitles/{index}.vtt` and rendered by the client."""
    tier=2 if force_transcode else max(0,min(2,int(fallback or 0)))
    if quality=='compat': tier=max(tier,1)
    sources=item.get('MediaSources') or []
    source_id=(sources[0].get('Id') if sources else None) or item.get('Id')
    _, bitrate, height = QUALITY_PRESETS.get(quality, QUALITY_PRESETS['auto'])
    bitrate = bitrate or _default_max_bitrate()
    selected_audio=_selected_audio(item,audio)
    params = {
        'MediaSourceId':source_id,'DeviceId':device_id,'PlaySessionId':uuid.uuid4().hex,
        'VideoCodec':os.getenv('HOMEAV_HLS_VIDEO_CODECS','h264,hevc'),
        'AudioCodec':','.join(_audio_copy_codecs()),
        'SegmentContainer':os.getenv('HOMEAV_HLS_SEGMENT_CONTAINER','mp4'),
        'SegmentLength':os.getenv('HOMEAV_HLS_SEGMENT_LENGTH','3'),
        'MaxStreamingBitrate':str(bitrate),
        'TranscodingMaxAudioChannels':'6','MinSegments':'1','BreakOnNonKeyFrames':'true',
        'AllowVideoStreamCopy':'true','AllowAudioStreamCopy':'true','EnableAutoStreamCopy':'true',
    }
    video=_primary_video(item)
    if video:
        # Without this Jellyfin copies 10-bit H.264 straight through to a decoder that cannot play it.
        params['MaxVideoBitDepth']='8' if (video.get('Codec') or '').lower()=='h264' else '10'
    blockers=video_copy_blockers(item)
    if tier==0:
        if blockers: params['AllowVideoStreamCopy']='false'
        if audio_needs_transcode(selected_audio):
            channels=_int_or_none(selected_audio.get('Channels')) or 2
            if channels>2:
                params['AudioCodec']='eac3,ac3,aac'   # first entry is the encode target
                params['AudioBitRate']='640000'
            else:
                params['AudioBitRate']='256000'
    else:
        params.update({
            'VideoCodec':'h264','AudioCodec':'aac','MaxVideoBitDepth':'8',
            'AllowVideoStreamCopy':'false','AllowAudioStreamCopy':'false','EnableAutoStreamCopy':'false',
            # MPEG-TS HLS is the most broadly compatible path for AVPlayer/tvOS, including simulator
            # runtimes that can fail on fragmented-MP4 segments.
            'SegmentContainer':'ts',
        })
        if tier==1:
            bitrate=min(bitrate,20_000_000); height=min(height or 1080,1080)
            params.update({'VideoProfile':'high','Profile':'high','Level':'41','TranscodingMaxAudioChannels':'6','AudioBitRate':'384000'})
        else:
            bitrate=min(bitrate,8_000_000); height=min(height or 720,720)
            params.update({'VideoProfile':'main','Profile':'main','Level':'40','TranscodingMaxAudioChannels':'2','AudioBitRate':'160000'})
        params['MaxStreamingBitrate']=str(bitrate)
    if height: params['MaxHeight']=str(height)
    # Anything Jellyfin may have to encode needs an explicit video bitrate, as official clients send. Left
    # unset, an encode can default to the 120 Mbps ceiling and the server cannot keep up in real time.
    if tier>=1 or blockers or bitrate<60_000_000:
        cap=bitrate
        if tier==0 and blockers:
            src_height=_int_or_none((video or {}).get('Height')) or 0
            cap=min(bitrate,40_000_000 if src_height>1440 else 20_000_000)
        audio_rate=_int_or_none(params.get('AudioBitRate')) or 192_000
        params['VideoBitRate']=str(max(cap-audio_rate,500_000))
        params['MaxStreamingBitrate']=str(cap)
    # Ask Jellyfin to retain an HDR video range for the HDR preset. Actual HDR10/Dolby Vision
    # passthrough still depends on source profile, Jellyfin/FFmpeg, client and display support.
    if quality == '4khdr': params['VideoRange']='HDR'
    elif quality == '4kdv': params['VideoRange']='DOVI'
    if audio is not None: params['AudioStreamIndex']=str(audio)
    if burn and subtitle is not None:
        params['SubtitleStreamIndex']=str(subtitle); params['SubtitleMethod']='Encode'
    return params


def _int_or_none(value):
    try: return int(value)
    except (TypeError, ValueError): return None


_TEXT_SUBTITLE_CODECS = {
    'srt', 'subrip', 'vtt', 'webvtt', 'ass', 'ssa', 'mov_text', 'tx3g',
    'ttml', 'dfxp', 'smi', 'sami', 'microdvd', 'mpl2', 'jacosub', 'text', 'utf8', 'sub',
}
_IMAGE_SUBTITLE_CODECS = {
    'pgs', 'pgssub', 'hdmv_pgs_subtitle', 'dvdsub', 'dvd_subtitle', 'vobsub', 'dvbsub', 'dvb_subtitle', 'xsub',
}


def _is_text_subtitle(stream):
    codec = str(stream.get('Codec') or '').strip().lower()
    if codec in _IMAGE_SUBTITLE_CODECS:
        return False
    if stream.get('IsTextSubtitleStream') is True:
        return True
    if codec in _TEXT_SUBTITLE_CODECS:
        return True
    # Downloaded external sidecars without a probed codec yet are almost always text (SRT/ASS/VTT).
    if stream.get('IsExternal') and not codec:
        return True
    return False


def _track_json(stream):
    language = stream.get('Language')
    label = stream.get('DisplayTitle') or ' · '.join(x for x in [(language or '').upper() or None, stream.get('Codec')] if x) or f"Track {stream.get('Index')}"
    return {'index': stream.get('Index'), 'label': label, 'language': language, 'codec': stream.get('Codec'),
            'default': bool(stream.get('IsDefault')), 'forced': bool(stream.get('IsForced')),
            'channels': stream.get('Channels'), 'text_based': _is_text_subtitle(stream),
            'external': bool(stream.get('IsExternal'))}


@router.get('/providers/jellyfin/items/{item_id}/remote-subtitles')
def native_jellyfin_remote_subtitles(item_id: str, language: str = 'eng', user=Depends(auth.get_current_user)):
    """Search subtitle providers configured in Jellyfin (for example its OpenSubtitles plugin).

    Provider credentials remain in Jellyfin; this endpoint never exposes upstream URLs or API keys.
    """
    require_item_id_allowed(item_id,user)
    if not re.fullmatch(r'[A-Za-z]{2,3}', language or ''):
        raise HTTPException(400, 'language must be a 2- or 3-letter language code')
    jellyfin_item(item_id)  # enforce that the target exists before querying remote providers
    quoted = urllib.parse.quote(str(item_id), safe='')
    try:
        result = jellyfin(f'/Items/{quoted}/RemoteSearch/Subtitles/{urllib.parse.quote(language.lower(), safe="")}')
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(503, 'No remote subtitle provider is available. Configure a subtitle provider plugin in Jellyfin.')
        raise
    rows = result if isinstance(result, list) else (result.get('Items') or result.get('items') or []) if isinstance(result, dict) else []
    subtitles = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        subtitle_id = row.get('Id') or row.get('id')
        if not subtitle_id or len(str(subtitle_id)) > 512:
            continue
        subtitles.append({
            'id': str(subtitle_id),
            'name': str(row.get('Name') or row.get('name') or row.get('ProviderName') or 'Subtitle'),
            'language': str(row.get('ThreeLetterISOLanguageName') or row.get('Language') or language).lower(),
            'format': str(row.get('Format') or row.get('format') or 'subtitle').upper(),
            'provider': str(row.get('ProviderName') or row.get('providerName') or 'Jellyfin provider'),
            'download_count': row.get('DownloadCount') or row.get('downloadCount') or 0,
            'is_hash_match': bool(row.get('IsHashMatch') or row.get('isHashMatch')),
            'community_rating': row.get('CommunityRating') or row.get('communityRating'),
        })
    return {'subtitles': subtitles, 'language': language.lower()}


@router.post('/providers/jellyfin/items/{item_id}/remote-subtitles/{subtitle_id:path}/download')
def native_jellyfin_download_remote_subtitle(item_id: str, subtitle_id: str, user=Depends(auth.get_current_user)):
    """Ask Jellyfin to download a selected remote subtitle beside the media and refresh its tracks."""
    require_item_id_allowed(item_id,user)
    if not subtitle_id or len(subtitle_id) > 512 or any(c in subtitle_id for c in '\r\n'):
        raise HTTPException(400, 'Invalid subtitle identifier')
    jellyfin_item(item_id, 'MediaSources')
    quoted_item = urllib.parse.quote(str(item_id), safe='')
    quoted_subtitle = urllib.parse.quote(str(subtitle_id), safe='')
    path = f'/Items/{quoted_item}/RemoteSearch/Subtitles/{quoted_subtitle}'
    try:
        with jellyfin_open(path, extra_headers={'Content-Length': '0'}, timeout=90, method='POST') as response:
            response.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404, 409, 422):
            raise HTTPException(502, 'Jellyfin could not download this subtitle. Check the subtitle provider configuration and media-folder write permissions.')
        raise HTTPException(502, f'Jellyfin subtitle download failed (HTTP {exc.code})')
    except (urllib.error.URLError, TimeoutError, OSError):
        raise HTTPException(502, 'Jellyfin is unreachable while downloading the subtitle')

    # A remote download may be saved as an external sidecar; refresh only this item so
    # Jellyfin exposes the new stream without restarting playback or replacing metadata.
    _invalidate_item_caches(item_id)
    try:
        refresh_path = f'/Items/{quoted_item}/Refresh'
        with jellyfin_open(refresh_path, params={
            'Recursive': 'false', 'MetadataRefreshMode': 'Default',
            'ImageRefreshMode': 'Default', 'ReplaceAllMetadata': 'false'
        }, extra_headers={'Content-Length': '0'}, timeout=60, method='POST') as response:
            response.read()
    except urllib.error.HTTPError:
        # Download already succeeded. Report success with a refresh hint rather than
        # encouraging the client to repeat a download and create duplicate sidecars.
        return {'success': True, 'refreshed': False, 'message': 'Subtitle downloaded; reopen the subtitle menu or refresh this item in Jellyfin.'}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {'success': True, 'refreshed': False, 'message': 'Subtitle downloaded; Jellyfin could not refresh tracks automatically.'}
    _invalidate_item_caches(item_id)
    return {'success': True, 'refreshed': True, 'message': 'Subtitle downloaded and media tracks refreshed.'}


@router.get('/providers/jellyfin/items/{item_id}/playback-segments')
def native_jellyfin_playback_segments(item_id: str, user=Depends(auth.get_current_user)):
    """Return intro/credits markers from Jellyfin's MediaSegments API when a segment provider is installed."""
    require_item_id_allowed(item_id,user)
    jellyfin_item(item_id)  # enforce existence and access before querying plugin metadata
    quoted = urllib.parse.quote(str(item_id), safe='')
    try:
        result = jellyfin(f'/MediaSegments/{quoted}')
    except HTTPException as exc:
        # Segment detection is optional; older Jellyfin installs can play without it.
        if exc.status_code in (404, 405, 501):
            return {'segments': []}
        raise
    rows = result if isinstance(result, list) else (result.get('Items') or result.get('items') or result.get('MediaSegments') or result.get('mediaSegments') or []) if isinstance(result, dict) else []
    segments = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_type = str(row.get('Type') or row.get('type') or row.get('SegmentType') or '').lower()
        if raw_type not in ('intro', 'outro', 'credits', 'endcredits', 'end-credits'):
            continue
        start = row.get('StartTicks', row.get('startTicks', row.get('StartTime', row.get('start'))))
        end = row.get('EndTicks', row.get('endTicks', row.get('EndTime', row.get('end'))))
        try:
            start, end = float(start), float(end)
        except (TypeError, ValueError):
            continue
        # Jellyfin ticks are 100 ns units; ordinary seconds fields remain seconds.
        if start > 100000: start /= 10_000_000
        if end > 100000: end /= 10_000_000
        if start < 0 or end <= start or end > 24 * 3600:
            continue
        kind = 'intro' if raw_type == 'intro' else 'outro'
        segments.append({'kind': kind, 'start': start, 'end': end})
    return {'segments': sorted(segments, key=lambda x: x['start'])}


@router.get('/providers/jellyfin/items/{item_id}/playback-diagnostics')
def native_jellyfin_playback_diagnostics(item_id: str, user=Depends(auth.get_current_user), quality: str='auto'):
    """Server-side self-test for a title that will not play: tries pass-through, full transcode and the strict
    720p profile against Jellyfin in parallel and says which work and why the others failed."""
    require_item_id_allowed(item_id,user)
    from concurrent.futures import ThreadPoolExecutor
    item=jellyfin_item(item_id,'MediaSources')
    quality=quality if quality in QUALITY_PRESETS else 'auto'
    base='homeav-diag-'+hashlib.sha256(str(user.id).encode()).hexdigest()[:12]
    plans=[('Pass-through',0),('Full transcode',1),('Strict 720p',2)]
    def run(entry):
        label,tier=entry
        params=hls_master_params(item,f'{base}-{tier}',quality,force_transcode=tier==2,fallback=tier if tier<2 else 0)
        return f'{label}: '+_probe_transcode(item_id,params)
    with ThreadPoolExecutor(max_workers=3) as pool:
        lines=list(pool.map(run,plans))
    blocker=direct_play_blocker(item,quality)
    lines.insert(0,'Direct play: '+('available (original file)' if blocker is None and _direct_play_enabled() else f'not used - {blocker or "disabled by HOMEAV_DIRECT_PLAY"}'))
    reasons=video_copy_blockers(item)
    if reasons: lines.append('Source: '+'; '.join(reasons))
    if not any(': OK' in l for l in lines[1:4]):
        lines.append('Every mode failed on the server. Check Jellyfin Dashboard > Playback (FFmpeg path, hardware acceleration) and that the Jellyfin account used by HomeAV may play media that needs transcoding.')
    elif ': OK' in lines[1] and all('FAILED' in l for l in lines[2:4]):
        lines.append('Only pass-through works: Jellyfin cannot transcode. Check its FFmpeg path and hardware acceleration settings (try turning acceleration off), and its logs under Dashboard > Logs.')
    return {'summary':'\n'.join(lines)}


@router.get('/providers/jellyfin/items/{item_id}/playback-options')
def native_jellyfin_playback_options(item_id: str, user=Depends(auth.get_current_user)):
    """Audio tracks, subtitle tracks and quality presets for the player's track menu."""
    require_item_id_allowed(item_id,user)
    item=jellyfin_item(item_id,'MediaSources')
    sources=item.get('MediaSources') or [{}]
    streams=sources[0].get('MediaStreams') or []
    audio=[_track_json(x) for x in streams if x.get('Type')=='Audio']
    subtitles=[_track_json(x) for x in streams if x.get('Type')=='Subtitle']
    return {'audio':audio,'subtitles':subtitles,
            'default_audio':sources[0].get('DefaultAudioStreamIndex'),'default_subtitle':sources[0].get('DefaultSubtitleStreamIndex'),
            'qualities':[{'id':k,'label':v[0]} for k,v in QUALITY_PRESETS.items()],
            'source_summary':source_summary(item),
            'has_video':_primary_video(item) is not None,
            'plan':'Direct play' if _direct_play_enabled() and direct_play_blocker(item) is None else stream_plan(item)}


def rewrite_playlist(text, item_id, jellyfin_base):
    """Make an upstream playlist safe to hand to the app: URLs become relative to this proxy and any
    provider api_key that Jellyfin echoes back is removed (credentials must never reach the client)."""
    quoted=urllib.parse.quote(item_id,safe='')
    base_path=urllib.parse.urlsplit(jellyfin_base).path.rstrip('/')
    prefixes=[f'{jellyfin_base}/Videos/{item_id}/',f'{jellyfin_base}/Videos/{quoted}/',f'/Videos/{item_id}/',f'/Videos/{quoted}/']
    if base_path:
        prefixes.extend([f'{base_path}/Videos/{item_id}/',f'{base_path}/Videos/{quoted}/'])
    def fix(url):
        for prefix in prefixes:
            if url.startswith(prefix): url=url[len(prefix):]; break
        parts=urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        kept=[(k,v) for k,v in urllib.parse.parse_qsl(parts.query,keep_blank_values=True) if k.lower() not in _STRIP_QUERY_KEYS]
        return urllib.parse.urlunsplit((parts.scheme,parts.netloc,parts.path,urllib.parse.urlencode(kept),parts.fragment))
    out=[]
    for line in text.splitlines():
        if not line.strip(): out.append(line)
        elif line.startswith('#'):
            out.append(re.sub(r'URI="([^"]*)"',lambda m:'URI="'+fix(m.group(1))+'"',line))
        else: out.append(fix(line.strip()))
    return '\n'.join(out)+'\n'


def _decode_subtitle_bytes(raw: bytes) -> str:
    """Decode downloaded subtitle bytes without mangling UTF-16 BOM or Windows-1252/Latin-1 SRTs."""
    if not raw:
        return ''
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        try: return raw.decode('utf-16')
        except UnicodeDecodeError: pass
    if raw.startswith(b'\xef\xbb\xbf'):
        try: return raw.decode('utf-8-sig')
        except UnicodeDecodeError: pass
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        for enc in ('cp1252', 'latin-1'):
            try: return raw.decode(enc)
            except UnicodeDecodeError: continue
        return raw.decode('utf-8', 'replace')


_SRT_TIMING_RE = re.compile(
    r'^(\d{1,2}:\d{2}(?::\d{2})?)[,.](\d{1,3})\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?)[,.](\d{1,3})(.*)$'
)
_ASS_DIALOGUE_RE = re.compile(r'^Dialogue:\s*[^,]*,(\d+:\d{2}:\d{2}\.\d+),(\d+:\d{2}:\d{2}\.\d+),[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,[^,]*,(.*)$')


def _pad_vtt_ts(hms: str, frac: str) -> str:
    parts = hms.split(':')
    if len(parts) == 2:
        hms = f'{int(parts[0]):02d}:{int(parts[1]):02d}'
    elif len(parts) == 3:
        hms = f'{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d}'
    ms = (frac + '000')[:3]
    return f'{hms}.{ms}'


def _normalize_to_webvtt(text: str) -> str:
    """Ensure SRT, ASS/SSA, BOM-prefixed, or CRLF subtitle responses become valid WebVTT."""
    if not text:
        return ''
    clean = text.lstrip('\ufeff')
    # Already clean WebVTT with Unix newlines and no SRT commas: preserve verbatim.
    if clean.startswith('WEBVTT') and '\r' not in clean and not re.search(r'\d,\d{3}\s*-->', clean):
        return clean
    lines = clean.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    # Handle raw ASS/SSA subtitle text if Jellyfin returned it directly (even with >80 header/style lines).
    is_ass = (
        any(l.strip() == '[Script Info]' for l in lines[:40])
        or (not clean.startswith('WEBVTT') and '-->' not in clean and any(l.startswith('Dialogue:') for l in lines))
    )
    if is_ass:
        parsed_cues = []
        for line in lines:
            m = _ASS_DIALOGUE_RE.match(line.strip())
            if not m: continue
            start_hms, _, start_cs = m.group(1).partition('.')
            end_hms, _, end_cs = m.group(2).partition('.')
            body = (
                re.sub(r'\{\\[^}]*\}', '', m.group(3))
                .replace('\\N', '\n')
                .replace('\\n', '\n')
                .replace('\\h', ' ')
                .strip()
            )
            if not body: continue
            start_ts = _pad_vtt_ts(start_hms, start_cs + '0')
            end_ts = _pad_vtt_ts(end_hms, end_cs + '0')
            parsed_cues.append((start_ts, end_ts, body))
        parsed_cues.sort(key=lambda c: (c[0], c[1]))
        cues = ['WEBVTT', '']
        for start_ts, end_ts, body in parsed_cues:
            cues.append(f'{start_ts} --> {end_ts}')
            cues.append(body)
            cues.append('')
        return '\n'.join(cues)
    out = []
    has_header = False
    for line in lines:
        if not has_header and line.strip().startswith('WEBVTT'):
            has_header = True
            out.append('WEBVTT')
            continue
        m = _SRT_TIMING_RE.match(line.strip())
        if m:
            rest = m.group(5) or ''
            out.append(f'{_pad_vtt_ts(m.group(1), m.group(2))} --> {_pad_vtt_ts(m.group(3), m.group(4))}{rest}')
        else:
            out.append(line)
    if not has_header:
        out = ['WEBVTT', ''] + out
    return '\n'.join(out) + ('\n' if out and not out[-1].endswith('\n') else '')


def _subtitle_candidate_paths(item_id, source_id, index, item=None):
    quoted_item = urllib.parse.quote(str(item_id), safe='')
    quoted_source = urllib.parse.quote(str(source_id), safe='')
    candidates = [
        f'/Videos/{quoted_item}/{quoted_source}/Subtitles/{index}/0/Stream.vtt',
        f'/Videos/{quoted_item}/{quoted_source}/Subtitles/{index}/Stream.vtt',
        f'/Videos/{quoted_item}/{quoted_source}/Subtitles/{index}/0/Stream.srt',
        f'/Videos/{quoted_item}/{quoted_source}/Subtitles/{index}/Stream.srt',
    ]
    # If Jellyfin advertised an explicit DeliveryUrl for this stream, try its VTT form too.
    stream = next((s for s in _media_streams(item) if s.get('Type') == 'Subtitle' and s.get('Index') == index), None)
    delivery = (stream or {}).get('DeliveryUrl')
    if isinstance(delivery, str) and delivery.startswith('/Videos/'):
        dpath = delivery.split('?', 1)[0]
        if dpath.endswith('.vtt') and dpath not in candidates:
            candidates.insert(0, dpath)
        elif dpath not in candidates:
            vtt_alt = re.sub(r'\.[A-Za-z0-9]+$', '.vtt', dpath)
            if vtt_alt not in candidates:
                candidates.insert(1, vtt_alt)
            candidates.append(dpath)
    return candidates


def _subtitle_text(item_id, index, item=None):
    """Sidecar WebVTT for a text subtitle track (Jellyfin converts SRT/ASS/etc.). Image subtitles cannot be converted.
    Handles external/newly-downloaded sidecars robustly across Jellyfin versions, path layouts and encodings."""
    fresh_fetched = item is None
    item = item or jellyfin_item(item_id, 'MediaSources')
    sources = item.get('MediaSources') or []
    source_id = (sources[0].get('Id') if sources else None) or item_id

    def fetch_from(current_item, current_source):
        last_http_error = None
        fallback_empty = None
        has_subtitle_stream = any(
            s.get('Type') == 'Subtitle' and s.get('Index') == index
            for s in _media_streams(current_item)
        )
        for path in _subtitle_candidate_paths(item_id, current_source, index, current_item):
            try:
                with jellyfin_open(path, '', {'Accept': 'text/vtt,text/plain,*/*'}, timeout=60) as r:
                    raw = r.read()
                text = _normalize_to_webvtt(_decode_subtitle_bytes(raw))
                if '-->' in text:
                    return text, None
                if text.startswith('WEBVTT') and fallback_empty is None:
                    fallback_empty = text
                    if not has_subtitle_stream:
                        return text, None
            except urllib.error.HTTPError as e:
                last_http_error = e
                if e.code not in (400, 404, 500):
                    raise
        return fallback_empty, last_http_error

    try:
        text, last_err = fetch_from(item, source_id)
        if (text is None or '-->' not in text) and not fresh_fetched:
            # The stream session's cached item may predate a freshly downloaded remote subtitle; re-read once.
            fresh_item = jellyfin_item(item_id, 'MediaSources')
            fresh_sources = fresh_item.get('MediaSources') or []
            fresh_source_id = (fresh_sources[0].get('Id') if fresh_sources else None) or item_id
            text, last_err = fetch_from(fresh_item, fresh_source_id)
    except urllib.error.HTTPError as e:
        raise HTTPException(404, 'This subtitle track is not available as text. Choose burn-in instead.' if e.code in (400, 404, 500) else 'Jellyfin could not provide this subtitle track')
    except (urllib.error.URLError, TimeoutError, OSError):
        raise HTTPException(502, 'Jellyfin is unreachable')

    if text is None:
        if last_err is not None and last_err.code not in (400, 404, 500):
            raise HTTPException(502, 'Jellyfin could not provide this subtitle track')
        raise HTTPException(404, 'This subtitle track is not available as text. Choose burn-in instead.')
    return text


def _subtitle_vtt(item_id, index, item=None):
    text = _subtitle_text(item_id, index, item)
    # Never cache an empty/still-indexing subtitle; revalidate real tracks so replaced sidecars show up immediately.
    cache_header = 'private, no-cache' if '-->' in text else 'no-store'
    return Response(content=text, media_type='text/vtt; charset=utf-8', headers={'Cache-Control': cache_header})


@router.get('/providers/jellyfin/items/{item_id}/subtitles/{index}.vtt')
def native_jellyfin_subtitle_vtt(item_id: str, index: int, user=Depends(auth.get_current_user)):
    """Authenticated sidecar WebVTT endpoint (used as a direct fallback when a stream token is absent or refreshed)."""
    require_item_id_allowed(item_id, user)
    if index < 0 or index > 999:
        raise HTTPException(400, 'Invalid subtitle index')
    return _subtitle_vtt(item_id, index, None)


_alignment_cache = {}
_alignment_lock = threading.Lock()
_ALIGNMENT_TTL = 24 * 60 * 60


@router.get('/providers/jellyfin/items/{item_id}/subtitles/{index}/alignment')
def native_jellyfin_subtitle_alignment(item_id: str, index: int, user=Depends(auth.get_current_user)):
    """How a downloaded subtitle must be shifted (and sped up or slowed down) to fit this file, found by
    comparing it with a text track embedded in the file. `aligned` is false when there is nothing to compare
    with or the two do not clearly match; the app then leaves the timing alone."""
    require_item_id_allowed(item_id, user)
    if index < 0 or index > 999:
        raise HTTPException(400, 'Invalid subtitle index')
    item = jellyfin_item(item_id, 'MediaSources')
    streams = [s for s in _media_streams(item) if s.get('Type') == 'Subtitle' and s.get('Index') is not None]
    target = next((s for s in streams if s.get('Index') == index), None)
    if target is None:
        raise HTTPException(404, 'Subtitle track not found')
    unknown = {'aligned': False, 'rate': 1.0, 'offset': 0.0, 'score': 0.0, 'reference': None}
    if not target.get('IsExternal'):
        # Embedded tracks were timed for this very file.
        return {'aligned': True, 'rate': 1.0, 'offset': 0.0, 'score': 1.0, 'reference': index}
    if not _is_text_subtitle(target):
        return unknown
    references = subtitle_sync.reference_tracks(
        [(s['Index'], str(s.get('Language') or '').lower(), bool(s.get('IsExternal')), bool(s.get('IsForced')),
          _is_text_subtitle(s)) for s in streams], index)
    if not references: return unknown
    text = _subtitle_text(item_id, index, item)
    # Keyed by the subtitle itself: a replaced download at the same index is compared afresh.
    key = (str(item_id), index, hashlib.sha256(text.encode()).hexdigest())
    now = time.time()
    with _alignment_lock:
        hit = _alignment_cache.get(key)
    if hit and hit[0] > now: return hit[1]
    times = subtitle_sync.parse_times(text)
    result = unknown
    compared = False
    for reference in references[:2]:
        try:
            other = subtitle_sync.parse_times(_subtitle_text(item_id, reference, item))
        except HTTPException:
            continue
        compared = True
        found = subtitle_sync.align(times, other)
        if found:
            result = {'aligned': True, **found, 'reference': reference}
            break
    if not compared: return unknown   # Jellyfin was busy or unreachable: ask again next time
    with _alignment_lock:
        if len(_alignment_cache) > 512: _alignment_cache.clear()
        _alignment_cache[key] = (now + _ALIGNMENT_TTL, result)
    return result


def _open_stream_upstream(path, query, headers, attempts=3):
    """Open a playlist or segment, retrying brief hiccups (Jellyfin restarting a transcode, a dropped
    connection, a 503 while ffmpeg warms up). Hard errors such as 404 or 416 are returned immediately."""
    for attempt in range(attempts):
        try:
            return jellyfin_open(path,query,headers,timeout=60)
        except urllib.error.HTTPError as e:
            if e.code not in (502,503,504) or attempt==attempts-1: raise
        except (urllib.error.URLError,TimeoutError,ConnectionError):
            if attempt==attempts-1: raise
        time.sleep(0.4*(attempt+1))
    raise HTTPException(502,'Jellyfin request failed')


def _upstream_error_text(error, limit=240):
    """The first line of Jellyfin's error body (e.g. "FFmpeg exited with code 1"), safe to show to the app."""
    try:
        body=error.read(2048).decode('utf-8','replace')
    except Exception:
        return 'no details'
    body=re.sub(r'<[^>]+>',' ',body)
    body=re.sub(r'(api_key|ApiKey|X-Emby-Token)=[^&\s"]+',r'\1=…',body)
    body=' '.join(body.split())
    return (body[:limit] or 'no details')


def _probe_transcode(item_id, params):
    """Starts one HLS session exactly as the app would and reports whether Jellyfin produced a playlist."""
    quoted=urllib.parse.quote(item_id,safe='')
    started=time.time()
    try:
        with jellyfin_open(f'/Videos/{quoted}/master.m3u8',params,{'Accept':'*/*'},timeout=20) as r:
            master=r.read().decode('utf-8','replace')
        variant=next((l.strip() for l in master.splitlines() if l.strip() and not l.startswith('#')),None)
        if not variant: return 'FAILED: Jellyfin returned an empty master playlist'
        variant=re.sub(r'^https?://[^/]+','',variant)
        variant=re.sub(r'^/?Videos/[^/]+/','',variant)
        path,_,query=variant.partition('?')
        with jellyfin_open(f'/Videos/{quoted}/{path}',query,{'Accept':'*/*'},timeout=40) as r:
            playlist=r.read().decode('utf-8','replace')
        if '#EXTINF' not in playlist: return 'FAILED: the stream playlist has no segments'
        return f'OK ({time.time()-started:.1f}s to first segments)'
    except urllib.error.HTTPError as e:
        return f'FAILED: HTTP {e.code} - {_upstream_error_text(e)}'
    except (urllib.error.URLError,TimeoutError,OSError) as e:
        return f'FAILED: {type(e).__name__} - {getattr(e,"reason",e)}'
    finally:
        # Do not leave an encode running for a self-test.
        try:
            jellyfin_open('/Videos/ActiveEncodings',{'deviceId':params['DeviceId'],'playSessionId':params['PlaySessionId']},timeout=10,method='DELETE').close()
        except Exception:
            pass


def _with_clock(master, params, query, item):
    """Offers the film-clock track (see stream_clock) to an app that asked for it."""
    asked=dict(urllib.parse.parse_qsl(query))
    if asked.get('clock')!='1' or params.get('SegmentContainer')!='mp4': return master
    tracks=[]
    if asked.get('captions')=='1':
        tracks=[s['Index'] for s in _media_streams(item or {})
                if s.get('Type')=='Subtitle' and isinstance(s.get('Index'),int) and _is_text_subtitle(s)][:60]
    return stream_clock.add_to_master(master,stream_clock.duration_of(item or {}),tracks)


@router.put('/providers/stream/{token}/{item_id}/captions-{index}/timing',status_code=204)
def jellyfin_caption_timing(token: str, item_id: str, index: int, rate: float=1.0, offset: float=0.0):
    """How the app has fitted this subtitle to the film, so the stream's own copy of it (Picture in Picture, AirPlay)
    is timed the same way. Sent just before the app selects that track."""
    from backend_downloads import tickets
    if not tickets.user_for_capability(token,item_id):
        raise HTTPException(403,'Invalid, expired, or out-of-scope playback token')
    if not (0<=index<=999 and 0.8<rate<1.25 and abs(offset)<=1000): raise HTTPException(400,'Invalid subtitle timing')
    with _stream_sessions_lock:
        entry=_stream_sessions.get(_session_key(token))
        if entry: entry.setdefault('caption_timing',{})[index]=(rate,offset)
    return Response(status_code=204)


@router.get('/providers/stream/{token}/{item_id}/{path:path}')
def jellyfin_hls_stream(token: str, item_id: str, path: str, request: Request):
    """HLS capability proxy. The unguessable token (bound to user + title, valid for hours) lives in the path,
    so every playlist and segment request AVPlayer makes is authorised - no custom headers needed."""
    from backend_downloads import tickets
    user_id=tickets.user_for_capability(token,item_id)
    if not user_id: raise HTTPException(403,'Invalid, expired, or out-of-scope playback token')
    if not path or '..' in path or '//' in path or path.startswith('/') or not _SAFE_STREAM_PATH.match(path):
        raise HTTPException(400,'Invalid stream path')
    quoted=urllib.parse.quote(item_id,safe='')
    vtt=re.fullmatch(r'subtitles/(\d{1,3})\.vtt',path)
    if vtt:
        return _subtitle_vtt(item_id,int(vtt.group(1)),_session_item(token,item_id))
    if re.fullmatch(r'stream\.(mp4|m4v|mov)',path):
        return _direct_stream(item_id,user_id,request)
    if path in ('clock.m3u8','clock.vtt'):
        seconds=stream_clock.clamp(request.query_params.get('d'))
        playlist=path=='clock.m3u8'
        return Response(content=stream_clock.playlist(seconds) if playlist else stream_clock.track(seconds),
                        media_type='application/vnd.apple.mpegurl' if playlist else 'text/vtt; charset=utf-8',
                        headers={'Cache-Control':'private, max-age=86400'})
    captions=re.fullmatch(r'captions-(\d{1,3})\.(m3u8|vtt)',path)
    if captions:
        index=int(captions.group(1))
        if captions.group(2)=='m3u8':
            body=stream_clock.playlist(request.query_params.get('d'),f'captions-{index}'); kind='application/vnd.apple.mpegurl'
        else:
            rate,offset=((_stream_session(token) or {}).get('caption_timing') or {}).get(index,(1.0,0.0))
            body=stream_clock.captions(_subtitle_text(item_id,index,_session_item(token,item_id)),rate,offset)
            kind='text/vtt; charset=utf-8'
        return Response(content=body,media_type=kind,headers={'Cache-Control':'no-store'})
    params=None
    if path=='master.m3u8':
        session=_stream_session(token)
        if session and session.get('params') and session.get('prefs_query')==request.url.query:
            cached=_take_warm_cache(token,'master.m3u8')
            if cached:
                body=_with_clock(cached[0],session['params'],request.url.query,session.get('item'))
                return Response(content=body,media_type=cached[1],headers={'Cache-Control':'no-store'})
            # Decided when the ticket was issued (and possibly already warmed): no lookup, same session.
            params=session['params']; item=session.get('item')
            query=urllib.parse.urlencode(params)
        else:
            item=_session_item(token,item_id)
            prefs=dict(urllib.parse.parse_qsl(request.url.query))
            params=_hls_params_from_prefs(item,user_id,prefs)
            _remember_stream_session(token,item,request.url.query,params)
            query=urllib.parse.urlencode(params)
    else:
        if path.endswith('.m3u8'):
            cached=_take_warm_cache(token,path)
            if cached:
                return Response(content=cached[0],media_type=cached[1],headers={'Cache-Control':'no-store'})
        pairs=[(k,v) for k,v in urllib.parse.parse_qsl(request.url.query,keep_blank_values=True) if k.lower() not in _STRIP_QUERY_KEYS]
        query=urllib.parse.urlencode(pairs)
    headers={}
    if request.headers.get('range'): headers['Range']=request.headers['range']
    try:
        upstream=_open_stream_upstream(f'/Videos/{quoted}/{path}',query,headers)
    except urllib.error.HTTPError as e:
        if e.code==404: raise HTTPException(404,'Stream not found')
        if e.code==416: raise HTTPException(416,'Requested range not satisfiable')
        raise HTTPException(502,f'Jellyfin could not start the stream (HTTP {e.code}): {_upstream_error_text(e)}. Check the title is playable and transcoding is enabled.')
    except HTTPException:
        raise
    except (urllib.error.URLError,TimeoutError,OSError):
        raise HTTPException(502,'Jellyfin is unreachable')
    ctype=upstream.headers.get('Content-Type','application/octet-stream')
    if path.endswith('.m3u8') or any(t in ctype.lower() for t in _PLAYLIST_TYPES):
        with upstream:
            text=upstream.read().decode('utf-8','replace')
        body=rewrite_playlist(text,item_id,env('JELLYFIN_URL'))
        if params is not None: body=_with_clock(body,params,request.url.query,item)
        return Response(content=body,media_type='application/vnd.apple.mpegurl',headers={'Cache-Control':'no-store'})
    passthrough={k:v for k in ('Content-Length','Content-Range','Accept-Ranges') if (v:=upstream.headers.get(k))}
    passthrough['Cache-Control']='private, max-age=3600'
    return StreamingResponse(_relay(upstream,1024*256),media_type=ctype,headers=passthrough,status_code=getattr(upstream,'status',200) or 200)


@router.delete('/providers/stream/{token}/{item_id}/session',status_code=204)
def jellyfin_stop_stream(token: str, item_id: str):
    """The app is done with this stream (player closed, track switched, an unused pre-load): end the
    Jellyfin session now so ffmpeg is not still busy with it when the next title starts."""
    from backend_downloads import tickets
    if not tickets.user_for_capability(token,item_id):
        raise HTTPException(403,'Invalid, expired, or out-of-scope playback token')
    with _stream_sessions_lock:
        entry=_stream_sessions.get(_session_key(token))
        params=entry.get('params') if entry else None
        if entry: entry['params']=None; entry['prefs_query']=None; entry['warm_cache']={}   # a reused ticket starts a fresh session
    if params: _stop_hls_session(params)
    return Response(status_code=204)


def _direct_stream(item_id, user_id, request):
    """The original file with HTTP range support, straight from Jellyfin (`Static=true`: no ffmpeg)."""
    quoted=urllib.parse.quote(item_id,safe='')
    query={'Static':'true','MediaSourceId':_direct_source_id(item_id),'DeviceId':_stream_device(user_id)}
    headers={'Range':request.headers['range']} if request.headers.get('range') else {}
    try:
        upstream=_open_stream_upstream(f'/Videos/{quoted}/stream',query,headers)
    except urllib.error.HTTPError as e:
        if e.code==404: raise HTTPException(404,'Stream not found')
        if e.code==416: raise HTTPException(416,'Requested range not satisfiable')
        raise HTTPException(502,f'Jellyfin could not open the file (HTTP {e.code}): {_upstream_error_text(e)}')
    except HTTPException:
        raise
    except (urllib.error.URLError,TimeoutError,OSError):
        raise HTTPException(502,'Jellyfin is unreachable')
    ctype=upstream.headers.get('Content-Type') or 'video/mp4'
    if not ctype.startswith(('video/','audio/')): ctype='video/mp4'
    out={k:v for k in ('Content-Length','Content-Range','Last-Modified','ETag') if (v:=upstream.headers.get(k))}
    out['Accept-Ranges']='bytes'
    out['Cache-Control']='private, max-age=3600'
    return StreamingResponse(_relay(upstream,1024*512),media_type=ctype,headers=out,status_code=getattr(upstream,'status',200) or 200)


# ---------------------------------------------------------------- Raw sources (downloads / direct play)
# Streaming sources are deliberately opened only after the ticket endpoint has revalidated
# the authenticated user and item. Provider API keys never reach the browser.
@dataclass
class RemoteDownload:
    url: str
    headers: dict
    filename: str
    media_type: str='application/octet-stream'
    size_bytes: int|None=None
    def open(self,start:int=0):
        headers=dict(self.headers)
        if start>0: headers['Range']=f'bytes={start}-'
        req=urllib.request.Request(self.url,headers=headers)
        try:
            response=urllib.request.urlopen(req,timeout=30)
        except urllib.error.HTTPError as e:
            if e.code==404: raise HTTPException(404,'Media item not found by provider')
            raise HTTPException(502,f'Provider download failed with HTTP {e.code}')
        except (urllib.error.URLError,TimeoutError,OSError): raise HTTPException(502,'Unable to open media stream from provider')
        # A provider that answers 200 to a Range request is sending the whole file; skip to the offset
        # ourselves so a resumed download never gets corrupted by duplicated leading bytes.
        to_skip=start if (start>0 and getattr(response,'status',200)!=206) else 0
        def chunks():
            skip=to_skip
            try:
                while True:
                    chunk=response.read(1024*256)
                    if not chunk: break
                    if skip:
                        if len(chunk)<=skip: skip-=len(chunk); continue
                        chunk=chunk[skip:]; skip=0
                    yield chunk
            finally: response.close()
        return chunks()

_CONTAINER_EXT={'matroska':'mkv','mov':'mp4','mp4':'mp4','m4v':'m4v','avi':'avi','mpegts':'ts','webm':'webm','asf':'wmv','flv':'flv','ogg':'ogv'}

def _container_extension(container):
    """Jellyfin reports ffprobe format lists such as 'mov,mp4,m4a,3gp'; map the first known name to a real extension."""
    for part in str(container or '').lower().split(','):
        part=part.strip().replace('.','')
        if part in _CONTAINER_EXT: return '.'+_CONTAINER_EXT[part]
        if part.isalnum() and 1<=len(part)<=5 and part not in ('3gp','3g2','mj2','m4a'): return '.'+part
    return '.mkv'

def get_jellyfin_download_source(media_id,user):
    item=jellyfin_item(media_id,'MediaSources')
    require_item_allowed(item,user)
    name=(item.get('Name') or media_id).replace('/','_').replace('\\','_')
    sources=item.get('MediaSources') or []
    size=sources[0].get('Size') if sources else None
    ext=_container_extension(sources[0].get('Container') if sources else None)
    url=env('JELLYFIN_URL')+'/Items/'+urllib.parse.quote(media_id,safe='')+'/Download'
    return RemoteDownload(url,jellyfin_auth_headers(),name+ext,'application/octet-stream',int(size) if size else None)

_AVPLAYER_AUDIO={'mp3':'audio/mpeg','m4a':'audio/mp4','aac':'audio/aac','flac':'audio/flac','wav':'audio/wav','aif':'audio/aiff','aiff':'audio/aiff','alac':'audio/mp4','caf':'audio/x-caf'}

def _navidrome_song(song_id):
    return subsonic('getSong',{'id':song_id}).get('song') or {}

def _require_song_allowed(song,user):
    policy=policy_for(user)
    if not policy.allow_music: raise HTTPException(403,"Music isn't available on this profile.")
    if not policy.allows_song(song): raise HTTPException(403,"This track isn't available on this profile.")


def get_navidrome_download_source(song_id,user):
    song=_navidrome_song(song_id)
    _require_song_allowed(song,user)
    size=song.get('size'); name=' - '.join(x for x in [song.get('artist'),song.get('title')] if x) or song_id
    suffix='.'+str(song.get('suffix') or 'mp3').lstrip('.')
    url=_subsonic_url('download',{'id':song_id})
    return RemoteDownload(url,{},name+suffix,'audio/mpeg',int(size) if size else None)

def get_navidrome_playback_source(song_id,user):
    """Original file for formats AVPlayer decodes natively; otherwise Navidrome transcodes to 320 kbps MP3
    (Opus/Ogg/WMA/APE/WavPack would otherwise fail to play on Apple devices)."""
    song=_navidrome_song(song_id)
    _require_song_allowed(song,user)
    suffix=str(song.get('suffix') or 'mp3').lower().lstrip('.')
    name=' - '.join(x for x in [song.get('artist'),song.get('title')] if x) or song_id
    if suffix in _AVPLAYER_AUDIO:
        size=song.get('size')
        return RemoteDownload(_subsonic_url('download',{'id':song_id}),{},name+'.'+suffix,_AVPLAYER_AUDIO[suffix],int(size) if size else None)
    return RemoteDownload(_subsonic_url('stream',{'id':song_id,'format':'mp3','maxBitRate':320}),{},name+'.mp3','audio/mpeg',None)
