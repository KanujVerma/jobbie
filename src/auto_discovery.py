"""Bounded discovery of public ATS boards linked by their employer.

Candidate names and URLs are untrusted. Network reads never follow redirects,
never send credentials, and pin globally routable addresses for employer pages.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlsplit

from bs4 import BeautifulSoup
from protego import Protego

from src.adapters.public_board import public_https_url, validate_public_board_config
from src.company_intake import _name_key
from src.http import provider_hold_reason
from src.public_feeds import candidate_boards

MAX_BODY = 2 * 1024 * 1024
MAX_AUTO_SOURCES = 5  # conservative until the hosted scan's headroom is measured
USER_AGENT = 'Jobbie/1.0'
ROLE = re.compile(r'\b(software|engineer|developer|product|machine.learning|artificial.intelligence|ai)\b', re.I)
SOURCE_SLUG_FIELD = {'ashby': 'board_name', 'greenhouse': 'board_token', 'lever': 'slug'}
SOURCE_API_HOST = {'ashby': 'api.ashbyhq.com', 'greenhouse': 'boards-api.greenhouse.io',
                   'lever': 'api.lever.co'}


def _safe_name(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 160
            and not any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


def _known_names(companies):
    result = set()
    for company in companies:
        if not isinstance(company, dict):
            continue
        aliases = company.get('aliases', [])
        for name in [company.get('name'), *(aliases if isinstance(aliases, list) else [])]:
            if isinstance(name, str):
                result.add(_name_key(name))
    return result


def choose_candidate(leads, companies, state, now, *, directory=()):
    """Choose at most one relevant candidate, at most once a day per board."""
    if not isinstance(state, dict) or not isinstance(leads, list):
        return None
    attempts = state.get('auto_source_attempts', {})
    if not isinstance(attempts, dict) or len(attempts) > 5000:
        return None
    known = list(companies) + registered_monitors(state, companies)
    names = _known_names(known)
    names.update(_name_key(name) for name in state.get('companies', {}) if isinstance(name, str))
    boards = {(c.get('adapter'), str(c.get('config', {}).get(SOURCE_SLUG_FIELD[c['adapter']], '')).casefold())
              for c in known if isinstance(c, dict) and c.get('adapter') in SOURCE_SLUG_FIELD
              and isinstance(c.get('config'), dict)}
    interesting = set()
    for row in leads:
        if isinstance(row, dict) and isinstance(row.get('title'), str) and ROLE.search(row['title']):
            for group in candidate_boards([row]):
                interesting.add((group['provider'], group['board_id'].casefold()))
    feed = [g for g in candidate_boards(leads) if (g['provider'], g['board_id'].casefold()) in interesting]
    # Give an untried directory board a turn before reconsidering an older unsuccessful one.
    ordered = sorted(directory, key=lambda g: g['provider'] + ':' + g['board_id'].casefold() in attempts)
    timestamp = now.timestamp()
    for group in [*ordered, *feed]:
        slug = group['board_id'].casefold()
        provider = group['provider']
        key = provider + ':' + slug
        last = attempts.get(key)
        if (provider not in SOURCE_SLUG_FIELD
                or provider_hold_reason(state, SOURCE_API_HOST[provider], timestamp) is not None
                or (provider == 'lever' and not group['board_url'].startswith('https://jobs.lever.co/'))
                or len(group['employers']) != 1 or not _safe_name(group['employers'][0])
                or _name_key(group['employers'][0]) in names or (provider, slug) in boards or last == 'blocked'):
            continue
        if last is not None and (type(last) not in (int, float) or timestamp - last < 86400):
            continue
        return group
    return None


class SourceRateLimited(Exception):
    def __init__(self, retry_after=None):
        self.retry_after = retry_after
        super().__init__('discovery source rate limited')


class SourceAccessUnresolved(Exception):
    """Access evidence was refused; don't repeat without new evidence."""


def _retry_after(value):
    if not isinstance(value, str):
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                return None
            seconds = max(0, (date - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


_last_request = {}
_crawl_delay = {'jobs.lever.co': 1.0, 'api.lever.co': 1.0}


def get_public_page(url):
    """Fetch one HTTPS page over an address checked and pinned before connect."""
    parsed = urlsplit(public_https_url(url) or '')
    host = parsed.hostname
    if not host or parsed.query or parsed.fragment:
        raise ValueError('invalid discovery URL')
    addresses = {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
        raise ValueError('discovery host has a nonpublic address')
    address = sorted(addresses)[0]

    class PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection((address, 443), self.timeout)
            try:
                self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            except BaseException:
                raw.close()
                raise

    conn = PinnedHTTPS(host, timeout=10)
    try:
        previous = _last_request.get(host)
        if previous is not None:
            time.sleep(max(0, _crawl_delay.get(host, 0.0) - (time.monotonic() - previous)))
        _last_request[host] = time.monotonic()
        conn.request('GET', parsed.path or '/', headers={'User-Agent': USER_AGENT, 'Accept': 'text/html,text/plain'})
        response = conn.getresponse()
        if response.status == 429:
            raise SourceRateLimited(_retry_after(response.getheader('Retry-After')))
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise ValueError('discovery page too large')
        return response.status, body.decode('utf-8', errors='strict')
    finally:
        conn.close()


def _robot_allowed_paths(fetch, origin, paths):
    status, body = fetch(origin + '/robots.txt')
    if status == 429:
        raise SourceRateLimited()
    # RFC 9309 treats an unavailable robots resource (4xx) as not defining
    # rules. This says nothing about rights or about access to the target URL.
    if 400 <= status < 500:
        return set(paths)
    if status != 200:
        return set()
    parser = Protego.parse(body)
    delay = parser.crawl_delay(USER_AGENT)
    rate = parser.request_rate(USER_AGENT)
    if parser.visit_time(USER_AGENT) is not None:
        return set()  # This runtime does not enforce restricted visiting hours.
    if rate is not None:
        if rate.requests <= 0 or rate.seconds <= 0 or rate.start_time is not None or rate.end_time is not None:
            return set()
        delay = max(delay or 0, rate.seconds / rate.requests)
    # Large site-specific delays are unresolved instead of delaying a scan.
    if delay is not None:
        if delay > 30:
            return set()
        host = urlsplit(origin).hostname
        _crawl_delay[host] = max(_crawl_delay.get(host, 0.0), delay)
    return {path for path in paths if parser.can_fetch(origin + path, USER_AGENT)}


def _robot_allows(fetch, origin, paths):
    return len(_robot_allowed_paths(fetch, origin, paths)) == len(paths)


def _target_ok(status):
    if status in (401, 403):
        raise SourceAccessUnresolved('target access refused')
    if status == 429:
        raise SourceRateLimited()
    return status == 200


def _employer_origin(value):
    if not isinstance(value, str):
        return None
    p = urlsplit(value)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password or p.query or p.fragment:
        return None
    try:
        if p.port not in (None, 80, 443):
            return None
    except ValueError:
        return None
    origin = 'https://' + p.hostname.lower()
    return origin if public_https_url(origin) else None


def _board_link(url, slug, host='jobs.ashbyhq.com'):
    p = urlsplit(public_https_url(url) or '')
    if p.hostname != host or p.query or p.fragment:
        return False
    parts = [part for part in p.path.split('/') if part]
    return bool(parts and parts[0].casefold() == slug.casefold() and len(parts) <= 2)


def _greenhouse_reference(value, slug):
    url = public_https_url(value)
    if not url:
        return False
    p = urlsplit(url)
    if p.hostname not in {'boards.greenhouse.io', 'job-boards.greenhouse.io'}:
        return False
    if p.path.rstrip('/') == '/embed/job_board/js':
        try:
            return parse_qsl(p.query, keep_blank_values=True, strict_parsing=True,
                             max_num_fields=2) == [('for', slug)]
        except ValueError:
            return False
    if p.query:
        return False
    parts = [part for part in p.path.split('/') if part]
    return bool(parts and parts[0].casefold() == slug.casefold() and
                (len(parts) == 1 or (len(parts) == 3 and parts[1] == 'jobs' and parts[2].isdigit())))


def _revision(name, slug, employer_url, provider='ashby'):
    key = json.dumps([name, slug.casefold(), employer_url], separators=(',', ':'))
    return 'auto-' + provider + '-' + hashlib.sha256(key.encode()).hexdigest()[:20]


def verify_lever_candidate(candidate, fetch=get_public_page):
    """Verify an employer's reciprocal link to a globally hosted Lever board."""
    try:
        slug, names = candidate.get('board_id'), candidate.get('employers')
        if (candidate.get('provider') != 'lever' or not isinstance(slug, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', slug)
                or not isinstance(names, list) or len(names) != 1 or not _safe_name(names[0])
                or candidate.get('board_url') != 'https://jobs.lever.co/' + slug):
            return None
        board_origin = 'https://jobs.lever.co'
        if (not _robot_allows(fetch, board_origin, ['/' + slug]) or
                not _robot_allows(fetch, 'https://api.lever.co', ['/v0/postings/' + slug])):
            return None
        status, board = fetch(board_origin + '/' + slug)
        if not _target_ok(status):
            return None
        anchors = BeautifulSoup(board, 'html.parser').find_all('a', href=True)
        origins = {_employer_origin(a['href']) for a in anchors
                   if _name_key(a.get_text(' ', strip=True)) == _name_key(names[0] + ' Home Page')}
        origins.discard(None)
        if len(origins) != 1:
            return None
        origin = origins.pop()
        if not _robot_allows(fetch, origin, ['/careers']):
            return None
        status, page = fetch(origin + '/careers')
        if not _target_ok(status) or not any(_board_link(a['href'], slug, 'jobs.lever.co')
                                    for a in BeautifulSoup(page, 'html.parser').find_all('a', href=True)):
            return None
        name = names[0].strip()
        config = {'slug': slug, 'board_url': board_origin + '/' + slug,
                  'employer_careers_url': origin + '/careers'}
        return {'name': name, 'adapter': 'lever', 'enabled': True, 'network_priority': False,
                'cohort': 'discovered', 'referral_status': 'unavailable',
                'source_revision': _revision(name, slug, config['employer_careers_url'], 'lever'), 'config': config}
    except (SourceRateLimited, SourceAccessUnresolved):
        raise
    except (ValueError, TypeError, KeyError, OSError, http.client.HTTPException):
        return None


def verify_greenhouse_candidate(candidate, fetch=get_public_page):
    """Match a public board's employer logo to the employer's own board link."""
    try:
        slug, names = candidate.get('board_id'), candidate.get('employers')
        if (candidate.get('provider') != 'greenhouse' or not isinstance(slug, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', slug)
                or not isinstance(names, list) or len(names) != 1 or not _safe_name(names[0])
                or candidate.get('board_url') != 'https://job-boards.greenhouse.io/' + slug):
            return None
        board_origin = 'https://job-boards.greenhouse.io'
        if (not _robot_allows(fetch, board_origin, ['/' + slug]) or
                not _robot_allows(fetch, 'https://boards-api.greenhouse.io', ['/v1/boards/' + slug + '/jobs'])):
            return None
        status, board = fetch(board_origin + '/' + slug)
        if not _target_ok(status):
            return None
        anchors = BeautifulSoup(board, 'html.parser').select('a.logo[href]')
        origins = {_employer_origin(a['href']) for a in anchors if a.find('img')
                   and _name_key(a.find('img').get('alt', '')) == _name_key(names[0] + ' Logo')}
        origins.discard(None)
        if len(origins) != 1:
            return None
        origin = origins.pop()
        paths = ('/careers/', '/careers', '/about-us/careers/')
        allowed_paths = _robot_allowed_paths(fetch, origin, paths)
        for path in paths:
            if path not in allowed_paths:
                continue
            status, body = fetch(origin + path)
            if not _target_ok(status):
                continue
            soup = BeautifulSoup(body, 'html.parser')
            references = [node.get(attr) for node in soup.find_all(['a', 'script', 'iframe'])
                          for attr in ('href', 'src', 'data-rocket-src') if node.get(attr)]
            if not any(_greenhouse_reference(value, slug) for value in references):
                continue
            name = names[0].strip()
            config = {'board_token': slug, 'board_url': board_origin + '/' + slug,
                      'employer_careers_url': origin + path}
            validate_public_board_config('greenhouse', config)
            return {'name': name, 'adapter': 'greenhouse', 'enabled': True, 'network_priority': False,
                    'cohort': 'discovered', 'referral_status': 'unavailable',
                    'source_revision': _revision(name, slug, config['employer_careers_url'], 'greenhouse'), 'config': config}
        return None
    except (SourceRateLimited, SourceAccessUnresolved):
        raise
    except (ValueError, TypeError, KeyError, OSError, http.client.HTTPException):
        return None


def verify_ashby_candidate(candidate, fetch=get_public_page):
    """Return a monitor only for an indexable exact board linked by its employer."""
    try:
        slug = candidate.get('board_id')
        names = candidate.get('employers')
        if (candidate.get('provider') != 'ashby' or not isinstance(slug, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', slug)
                or not isinstance(names, list) or len(names) != 1
                or not _safe_name(names[0])
                or candidate.get('board_url') != 'https://jobs.ashbyhq.com/' + slug):
            return None
        board_origin = 'https://jobs.ashbyhq.com'
        board_path = '/' + slug
        if (not _robot_allows(fetch, board_origin, [board_path]) or
                not _robot_allows(fetch, 'https://api.ashbyhq.com', ['/posting-api/job-board/' + slug])):
            return None
        status, body = fetch(board_origin + board_path)
        if not _target_ok(status):
            return None
        soup = BeautifulSoup(body, 'html.parser')
        scripts = [script.get_text() for script in soup.find_all('script') if 'window.__appData' in script.get_text()]
        if len(scripts) != 1:
            return None
        match = re.search(r'window\.__appData\s*=\s*', scripts[0])
        if not match:
            return None
        app, _ = json.JSONDecoder().raw_decode(scripts[0][match.end():])
        org = app.get('organization', {})
        if (not isinstance(org, dict) or org.get('allowJobPostIndexing') is not True
                or not isinstance(org.get('name'), str) or _name_key(org['name']) != _name_key(names[0])
                or not isinstance(org.get('hostedJobsPageSlug'), str)
                or org['hostedJobsPageSlug'].casefold() != slug.casefold()):
            return None
        origin = _employer_origin(org.get('publicWebsite'))
        if not origin:
            return None
        allowed = _robot_allowed_paths(fetch, origin, ['/careers', '/'])
        if '/careers' not in allowed:
            return None
        for path in ('/careers', '/'):
            if path not in allowed:
                continue
            employer_url = origin + path
            status, page = fetch(employer_url)
            if not _target_ok(status):
                if status in (301, 302, 303, 307, 308, 404, 410):
                    continue
                return None
            links = BeautifulSoup(page, 'html.parser').find_all('a', href=True)
            if any(_board_link(a['href'], slug) for a in links):
                break
        else:
            return None
        config = {'board_name': slug, 'board_url': board_origin + board_path,
                  'employer_careers_url': employer_url}
        validate_public_board_config('ashby', config)
        name = names[0].strip()
        return {'name': name, 'adapter': 'ashby', 'enabled': True, 'network_priority': False,
                'cohort': 'discovered', 'referral_status': 'unavailable',
                'source_revision': _revision(name, slug, config['employer_careers_url']), 'config': config}
    except (SourceRateLimited, SourceAccessUnresolved):
        raise
    except (ValueError, TypeError, KeyError, OSError, http.client.HTTPException, json.JSONDecodeError):
        return None


def _valid_monitor(source):
    try:
        if (not isinstance(source, dict) or set(source) != {'name', 'adapter', 'enabled', 'network_priority',
                'cohort', 'referral_status', 'source_revision', 'config'}
                or source['adapter'] not in SOURCE_SLUG_FIELD or source['enabled'] is not True
                or source['network_priority'] is not False or source['cohort'] != 'discovered'
                or source['referral_status'] != 'unavailable' or not _safe_name(source['name'])
                or not isinstance(source['config'], dict)):
            return False
        config = source['config']
        if source['adapter'] in ('ashby', 'greenhouse'):
            if set(config) != {SOURCE_SLUG_FIELD[source['adapter']], 'board_url', 'employer_careers_url'}:
                return False
            board = validate_public_board_config(source['adapter'], config)
            slug, employer = board.slug, board.employer_careers_url
        else:
            if set(config) != {'slug', 'board_url', 'employer_careers_url'}:
                return False
            slug, employer = config['slug'], config['employer_careers_url']
            if (not isinstance(slug, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', slug)
                    or config['board_url'] != 'https://jobs.lever.co/' + slug
                    or not public_https_url(employer)):
                return False
        return source['source_revision'] == _revision(source['name'], slug, employer, source['adapter'])
    except (ValueError, TypeError, KeyError):
        return False


def registered_monitors(state, static_companies, *, pending=False):
    registry = state.get('auto_source_pending' if pending else 'auto_sources', {})
    if not isinstance(registry, dict) or len(registry) > 100:
        return []
    seen_names = _known_names(static_companies)
    seen_boards = {(c.get('adapter'), str(c.get('config', {}).get(SOURCE_SLUG_FIELD[c['adapter']], '')).casefold())
                   for c in static_companies if isinstance(c, dict) and c.get('adapter') in SOURCE_SLUG_FIELD
                   and isinstance(c.get('config'), dict)}
    result = []
    for key, source in sorted(registry.items()):
        if not _valid_monitor(source):
            continue
        provider = source['adapter']
        slug = source['config'][SOURCE_SLUG_FIELD[provider]].casefold()
        name = _name_key(source['name'])
        if key != provider + ':' + slug or name in seen_names or (provider, slug) in seen_boards:
            continue
        seen_names.add(name); seen_boards.add((provider, slug)); result.append(source)
    return result


def register_completed_baseline(state, source, *, complete):
    if not complete or not _valid_monitor(source):
        return False
    company = state.get('companies', {}).get(source['name'], {})
    if not isinstance(company, dict) or company.get('source_revision') != source['source_revision']:
        return False
    baseline = company.get('source_baselines', {}).get(source['source_revision'], {})
    if not isinstance(baseline, dict) or baseline.get('delivery_acknowledged') is not False:
        return False
    registry = state.setdefault('auto_sources', {})
    if not isinstance(registry, dict) or len(registry) >= 100:
        return False
    provider = source['adapter']
    slug = source['config'][SOURCE_SLUG_FIELD[provider]]
    registry[provider + ':' + slug.casefold()] = source
    return True


def monitor_key(source):
    provider = source['adapter']
    slug = source['config'][SOURCE_SLUG_FIELD[provider]]
    return provider + ':' + slug.casefold()


def revalidate_monitors(state, sources, now, persist, *, allow_network=True):
    """Pause stale access evidence; refresh at most one source per scan."""
    stamps = state.setdefault('auto_source_verified_at', {})
    retries = state.setdefault('auto_source_recheck_after', {})
    if not isinstance(stamps, dict) or not isinstance(retries, dict):
        return []
    current, checked = now.timestamp(), False
    available = []
    for source in sources:
        if not _valid_monitor(source):
            continue
        key = monitor_key(source)
        stamp = stamps.get(key)
        if type(stamp) in (int, float) and math.isfinite(stamp) and 0 <= current - stamp < 86400:
            available.append(source)
            continue
        retry = retries.get(key, 0)
        if (not allow_network or checked or type(retry) not in (int, float)
                or not math.isfinite(retry) or current < retry
                or provider_hold_reason(state, SOURCE_API_HOST[source['adapter']], current) is not None):
            continue
        checked = True
        retries[key] = current + 86400
        persist()  # Persist before the network read, including on crashes.
        candidate = {'provider': source['adapter'], 'board_id': source['config'][SOURCE_SLUG_FIELD[source['adapter']]],
                     'board_url': source['config']['board_url'], 'employers': [source['name']]}
        try:
            verify = {'ashby': verify_ashby_candidate, 'lever': verify_lever_candidate,
                      'greenhouse': verify_greenhouse_candidate}[source['adapter']]
            observed = verify(candidate)
        except SourceAccessUnresolved:
            retries[key] = 'blocked'
            persist()
            continue
        except SourceRateLimited as error:
            wait = (error.retry_after if type(error.retry_after) in (int, float)
                    and math.isfinite(error.retry_after) and error.retry_after >= 0 else 0)
            retries[key] = current + max(86400, wait)
            persist()
            continue
        if observed == source:
            stamps[key] = current
            retries.pop(key, None)
            persist()
            available.append(source)
    return available
