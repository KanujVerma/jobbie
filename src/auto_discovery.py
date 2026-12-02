"""Bounded discovery of indexable Ashby boards linked by their employer.

Candidate names and URLs are untrusted. Network reads never follow redirects,
never send credentials, and pin globally routable addresses for employer pages.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from src.adapters.public_board import public_https_url, validate_public_board_config
from src.company_intake import _name_key
from src.public_feeds import candidate_boards

MAX_BODY = 2 * 1024 * 1024
USER_AGENT = 'Jobbie/1.0'
ROLE = re.compile(r'\b(software|engineer|developer|product|machine.learning|artificial.intelligence|ai)\b', re.I)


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


def choose_candidate(leads, companies, state, now):
    """Choose at most one relevant candidate, at most once a day per board."""
    if not isinstance(state, dict) or not isinstance(leads, list):
        return None
    attempts = state.get('auto_source_attempts', {})
    if not isinstance(attempts, dict) or len(attempts) > 5000:
        return None
    known = list(companies) + registered_monitors(state, companies)
    names = _known_names(known)
    names.update(_name_key(name) for name in state.get('companies', {}) if isinstance(name, str))
    boards = {str(c.get('config', {}).get('board_name', '')).casefold() for c in known
              if isinstance(c, dict) and c.get('adapter') == 'ashby' and isinstance(c.get('config'), dict)}
    interesting = set()
    for row in leads:
        if isinstance(row, dict) and isinstance(row.get('title'), str) and ROLE.search(row['title']):
            for group in candidate_boards([row]):
                interesting.add((group['provider'], group['board_id'].casefold()))
    for group in candidate_boards(leads):
        slug = group['board_id'].casefold()
        key = 'ashby:' + slug
        last = attempts.get(key)
        if (group['provider'] != 'ashby' or (group['provider'], slug) not in interesting
                or len(group['employers']) != 1 or not _safe_name(group['employers'][0])
                or _name_key(group['employers'][0]) in names or slug in boards or last == 'blocked'):
            continue
        if last is not None and (type(last) not in (int, float) or now.timestamp() - last < 86400):
            continue
        return group
    return None


class SourceRateLimited(Exception):
    pass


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
        conn.request('GET', parsed.path or '/', headers={'User-Agent': USER_AGENT, 'Accept': 'text/html,text/plain'})
        response = conn.getresponse()
        if response.status == 429:
            raise SourceRateLimited('discovery source rate limited')
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise ValueError('discovery page too large')
        return response.status, body.decode('utf-8', errors='strict')
    finally:
        conn.close()


def _robot_allows(fetch, origin, paths):
    status, body = fetch(origin + '/robots.txt')
    if status in (404, 410):
        return True
    if status != 200:
        return False
    parser = RobotFileParser()
    parser.parse(body.splitlines())
    return all(parser.can_fetch(USER_AGENT, origin + path) for path in paths)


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


def _board_link(url, slug):
    p = urlsplit(public_https_url(url) or '')
    if p.hostname != 'jobs.ashbyhq.com' or p.query or p.fragment:
        return False
    parts = [part for part in p.path.split('/') if part]
    return bool(parts and parts[0].casefold() == slug.casefold() and len(parts) <= 2)


def _revision(name, slug, employer_url):
    key = json.dumps([name, slug.casefold(), employer_url], separators=(',', ':'))
    return 'auto-ashby-' + hashlib.sha256(key.encode()).hexdigest()[:20]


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
        if status != 200:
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
        if not origin or not _robot_allows(fetch, origin, ['/careers']):
            return None
        status, page = fetch(origin + '/careers')
        if status != 200:
            return None
        links = BeautifulSoup(page, 'html.parser').find_all('a', href=True)
        if not any(_board_link(a['href'], slug) for a in links):
            return None
        config = {'board_name': slug, 'board_url': board_origin + board_path,
                  'employer_careers_url': origin + '/careers'}
        validate_public_board_config('ashby', config)
        name = names[0].strip()
        return {'name': name, 'adapter': 'ashby', 'enabled': True, 'network_priority': False,
                'cohort': 'discovered', 'referral_status': 'unavailable',
                'source_revision': _revision(name, slug, config['employer_careers_url']), 'config': config}
    except SourceRateLimited:
        raise
    except (ValueError, TypeError, KeyError, OSError, http.client.HTTPException, json.JSONDecodeError):
        return None


def _valid_monitor(source):
    try:
        if (not isinstance(source, dict) or set(source) != {'name', 'adapter', 'enabled', 'network_priority',
                'cohort', 'referral_status', 'source_revision', 'config'}
                or source['adapter'] != 'ashby' or source['enabled'] is not True
                or source['network_priority'] is not False or source['cohort'] != 'discovered'
                or source['referral_status'] != 'unavailable' or not _safe_name(source['name'])
                or not isinstance(source['config'], dict)
                or set(source['config']) != {'board_name', 'board_url', 'employer_careers_url'}):
            return False
        board = validate_public_board_config('ashby', source['config'])
        return source['source_revision'] == _revision(source['name'], board.slug, board.employer_careers_url)
    except (ValueError, TypeError, KeyError):
        return False


def registered_monitors(state, static_companies, *, pending=False):
    registry = state.get('auto_source_pending' if pending else 'auto_sources', {})
    if not isinstance(registry, dict) or len(registry) > 100:
        return []
    seen_names = _known_names(static_companies)
    seen_boards = {str(c.get('config', {}).get('board_name', '')).casefold()
                   for c in static_companies if isinstance(c, dict) and c.get('adapter') == 'ashby'
                   and isinstance(c.get('config'), dict)}
    result = []
    for key, source in sorted(registry.items()):
        if not _valid_monitor(source):
            continue
        slug = source['config']['board_name'].casefold()
        name = _name_key(source['name'])
        if key != 'ashby:' + slug or name in seen_names or slug in seen_boards:
            continue
        seen_names.add(name); seen_boards.add(slug); result.append(source)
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
    registry['ashby:' + source['config']['board_name'].casefold()] = source
    return True
