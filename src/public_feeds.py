"""Bounded optional JSON and CSV leads with documented source rights."""
from __future__ import annotations

import hashlib
import csv
import io
import itertools
import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests
import yaml

from src.adapters.public_board import public_https_url
from src.database_state import StateOutcomeUnknown
from src.http import HTTPClient
from src.job_identity import canonical_job_url

MAX_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 5000


class CandidateAmbiguity(ValueError):
    """Retained claims disagree about the candidate's employer."""


@dataclass(frozen=True)
class FeedLead:
    lead_id: str
    source_id: str
    source_url: str
    source_record_id: str | None
    employer: str | None
    title: str | None
    location: str | None
    url: str
    observed_at: datetime
    source_blob_sha256: str
    feed_updated_at: datetime | None = None
    reported_posted_at: datetime | None = None
    reported_posted_date: str | None = None
    official_req_id: str | None = None
    confirmation_status: str = 'lead'
    employer_posted_at: None = None
    # Permission/approval claims supplied by the reviewed source configuration.
    # This records evidence, never automatically proves legal rights or ownership.
    rights_metadata: dict | None = None


@dataclass(frozen=True)
class LeadConfirmation:
    source_id: str
    lead_id: str
    official_job_id: str
    canonical_url: str
    source_company: str
    confirmed_at: datetime


def _time(value):
    if not isinstance(value,str):
        return None
    try:
        result=datetime.fromisoformat(value.replace('Z','+00:00'))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except ValueError:
        return None


def _text(value, limit=512):
    if value is None or value=='':
        return None
    if not isinstance(value,str) or len(value)>limit or any(ord(c)<32 or 0xD800<=ord(c)<=0xDFFF for c in value):
        raise ValueError('invalid bounded feed text')
    return value.strip() or None


def _cache_signature(source):
    return hashlib.sha256(json.dumps(source,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def _cache_rows(leads):
    result=[]
    for lead in leads:
        row=asdict(lead)
        for key in ('observed_at','feed_updated_at','reported_posted_at'):
            row[key]=row[key].isoformat() if row[key] is not None else None
        result.append(row)
    return result


def _restore_cache(source, previous):
    if previous.get('cache_signature') != _cache_signature(source):
        return None
    rows=previous.get('cached_leads')
    if not isinstance(rows,list) or len(rows)>MAX_ITEMS:
        return None
    result=[]
    try:
        for original in rows:
            row=dict(original)
            for key in ('observed_at','feed_updated_at','reported_posted_at'):
                if row.get(key) is not None:
                    row[key]=_time(row[key])
                    if row[key] is None:raise ValueError('invalid cached date')
            lead=FeedLead(**row)
            if (lead.source_id!=source['id'] or lead.source_url!=source['endpoint']
                    or not public_https_url(lead.url) or lead.observed_at is None
                    or lead.confirmation_status!='lead' or lead.employer_posted_at is not None):
                raise ValueError('invalid cached lead')
            result.append(lead)
        return result
    except (TypeError,ValueError,KeyError):
        return None


def search_cached_leads(state, text, sources, *, now=None, limit=100):
    """Search retained, unverified leads without a network request."""
    if not isinstance(state,dict) or not isinstance(text,str) or type(limit) is not int or not 1<=limit<=1000:
        raise ValueError('invalid feed search')
    now=now or datetime.now(timezone.utc)
    query=text.casefold().strip(); found=[]
    for source in sources:
        if not isinstance(source,dict) or source.get('enabled') is not True or (source.get('rights') or {}).get('status')!='permitted':
            continue
        try:_config(source,now)
        except (KeyError,TypeError,ValueError):continue
        previous=state.get(source.get('id'),{})
        if not isinstance(previous,dict):continue
        for lead in _restore_cache(source,previous) or []:
            if query and query not in ' '.join(x or '' for x in (lead.employer,lead.title,lead.location)).casefold():continue
            found.append(_cache_rows([lead])[0])
            if len(found)>=limit:return found
    return found


def all_cached_leads_for_candidate(state, sources, *, now=None):
    """Read every eligible bounded cache for conflict checks, without search limits."""
    if not isinstance(state, dict):
        raise ValueError('invalid feed health')
    now = now or datetime.now(timezone.utc)
    found = []
    for source in sources:
        if not isinstance(source, dict) or source.get('enabled') is not True or (source.get('rights') or {}).get('status') != 'permitted':
            continue
        _config(source, now)
        previous = state.get(source.get('id'), {})
        if not isinstance(previous, dict):
            raise ValueError('invalid cached source')
        if 'cached_leads' not in previous:
            if any(key in previous for key in ('cache_signature', 'blob_sha256', 'cached_invalid_count',
                                               'last_success_at', 'last_partial_at', 'etag')):
                raise ValueError('missing candidate cache')
            continue
        cached = _restore_cache(source, previous)
        if cached is None:
            raise ValueError('invalid or stale candidate cache')
        found.extend(_cache_rows(cached))
    return found


def candidate_boards(leads):
    """Group ATS board candidates; feed claims do not prove employer ownership."""
    result = {}
    for lead in leads:
        if not isinstance(lead, dict) or not isinstance(lead.get('employer'), str):
            continue
        url = public_https_url(lead.get('url'))
        if not url:
            continue
        parsed = urlsplit(url)
        parts = [part for part in parsed.path.split('/') if part]
        if parsed.hostname in {'boards.greenhouse.io', 'job-boards.greenhouse.io'}:
            if len(parts) != 3 or parts[1] != 'jobs' or not parts[2].isdigit():
                continue
            provider, host = 'greenhouse', 'job-boards.greenhouse.io'
        elif parsed.hostname == 'jobs.ashbyhq.com':
            if len(parts) != 2 or not re.fullmatch(r'[A-Za-z0-9-]{1,100}', parts[1]):
                continue
            provider, host = 'ashby', 'jobs.ashbyhq.com'
        elif parsed.hostname in {'jobs.lever.co', 'jobs.eu.lever.co'}:
            if len(parts) != 2 or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', parts[1]):
                continue
            provider, host = 'lever', parsed.hostname
        else:
            continue
        slug = parts[0]
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', slug):
            continue
        # Lever's US and EU hosting are distinct boards, even for the same slug.
        key = provider, host if provider == 'lever' else '', slug.casefold()
        group = result.setdefault(key, {'provider': provider, 'board_id': slug,
            'board_url': f'https://{host}/{slug}', 'employers': [], 'source_ids': [],
            'lead_count': 0, 'ownership': 'unverified'})
        name = lead['employer'].strip()
        if name and name not in group['employers']:
            group['employers'].append(name)
        source_id = lead.get('source_id')
        if isinstance(source_id, str) and source_id not in group['source_ids']:
            group['source_ids'].append(source_id)
        group['lead_count'] += 1
    return list(result.values())


def observe_employer_links(observation, evidence):
    """Compare a supplied page observation with a candidate; provenance remains unverified."""
    from src.adapters.public_board import validate_public_board_config
    if not isinstance(observation, dict) or set(observation) != {'page_url', 'links'} or not isinstance(evidence, dict):
        raise ValueError('invalid employer page observation')
    links = observation['links']
    if not isinstance(links, list) or len(links) > 500 or any(not isinstance(link, str) or len(link) > 2048 for link in links):
        raise ValueError('invalid employer page links')
    provider = evidence.get('provider')
    key = 'board_name' if provider == 'ashby' else 'board_token'
    cfg = {key: evidence.get('board_id'), 'board_url': evidence.get('board_url'),
           'employer_careers_url': evidence.get('employer_careers_url')}
    board = validate_public_board_config(provider, cfg)
    page = public_https_url(observation['page_url'])
    if not page or urlsplit(page).hostname != urlsplit(board.employer_careers_url).hostname:
        raise ValueError('observation must name the supplied employer host')
    matching = False
    for link in links:
        url = public_https_url(link)
        if not url:
            continue
        parsed = urlsplit(url)
        if re.search(r'%(?![0-9A-Fa-f]{2})', parsed.query):
            continue
        try:
            query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                              max_num_fields=20, errors='strict')
        except ValueError:
            continue
        tracking_only = all(k.casefold() in {'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'gh_src'}
                            for k, _ in query)
        if not tracking_only:
            continue
        # Exact board URLs and individual hosted posting URLs are both useful.
        if (parsed.hostname in ({'boards.greenhouse.io', 'job-boards.greenhouse.io'} if provider == 'greenhouse' else {'jobs.ashbyhq.com'})
                and parsed.path.strip('/').casefold() == board.slug.casefold()):
            matching = True
            break
        groups = candidate_boards([{'employer': 'observation', 'url': url}])
        if any(g['provider'] == provider and g['board_id'].casefold() == board.slug.casefold() for g in groups):
            matching = True
            break
    return {'status': 'matching_link_observed' if matching else 'unresolved',
            'authority': 'user_supplied_observation_unverified', 'page_url': page}


def propose_candidate(leads, companies, evidence, *, live_check=False, http=None, now=None):
    """Bind supplied, independently reviewed evidence to one retained board.

    Feed names and URLs are leads, not ownership or permission evidence.
    The existing intake gate remains authoritative; this never enables a source.
    """
    from src.company_intake import build_proposal
    if not isinstance(evidence, dict):
        raise ValueError('candidate evidence must be an object')
    provider, board_id, name = (evidence.get('provider'), evidence.get('board_id'), evidence.get('company_name'))
    if not all(isinstance(value, str) and value for value in (provider, board_id, name)):
        raise ValueError('candidate evidence is incomplete')
    matches = [board for board in candidate_boards(leads)
               if board['provider'] == provider and board['board_id'].casefold() == board_id.casefold()]
    if len(matches) != 1 or matches[0]['board_url'].casefold() != str(evidence.get('board_url', '')).casefold():
        raise ValueError('candidate board does not match retained leads')
    names = {_company_key(n) for n in matches[0]['employers']}
    if names != {_company_key(name)}:
        raise CandidateAmbiguity('candidate employer name is missing or ambiguous')
    request = {'schema_version': 1, 'name': name, 'careers_url': None,
               'aliases': [], 'roles': [], 'locations': [], 'priority': 'normal', 'intent': 'monitor'}
    result = build_proposal(request, companies, evidence, live_check=live_check, http=http, now=now)
    result['candidate'] = matches[0]
    return result


def load_manifest(path):
    with open(path,'rb') as file:
        raw=file.read(1024*1024+1)
    if len(raw)>1024*1024:
        raise ValueError('feed manifest exceeds bound')
    data=yaml.safe_load(raw)
    if not isinstance(data,dict) or data.get('schema_version')!=1 or not isinstance(data.get('feeds'),list) or len(data['feeds'])>10:
        raise ValueError('invalid feed manifest')
    ids=[row.get('id') for row in data['feeds'] if isinstance(row,dict)]
    if len(ids)!=len(data['feeds']) or len(set(ids))!=len(ids):
        raise ValueError('duplicate or invalid feed manifest IDs')
    return data['feeds']


def _config(source, now):
    endpoint=source.get('endpoint')
    p=urlsplit(endpoint) if isinstance(endpoint,str) else None
    if not public_https_url(endpoint) or not p or p.hostname!='raw.githubusercontent.com' or p.query or p.fragment or '%' in p.path:
        raise ValueError('feed endpoint must be a fixed public raw.githubusercontent.com URL')
    parts=p.path.strip('/').split('/')
    fmt=source.get('format')
    if fmt not in {'json','csv'}:
        raise ValueError('unsupported feed format')
    if len(parts)<4 or not p.path.endswith('.'+fmt) or any(x in ('.','..','') for x in parts):
        raise ValueError('invalid public feed endpoint path')
    cadence=source.get('refresh_seconds',3600)
    if type(cadence) is not int or not 3600<=cadence<=86400*7:
        raise ValueError('feed refresh must be 1 hour..7 days')
    key=source.get('rows_key','jobs')
    if key is not None and (not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',key)):
        raise ValueError('feed rows_key must be a literal field')
    fields=source.get('field_map',{})
    allowed={'id','company','title','location','url','posted_at','official_req_id'}
    if not isinstance(fields,dict) or set(fields)-allowed or any(not isinstance(v,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',v) for v in fields.values()):
        raise ValueError('invalid flat feed field mapping')
    rights=source['rights']
    if not public_https_url(rights.get('url')) or not _text(rights.get('basis'),600):
        raise ValueError('feed data permission evidence is required')
    stamp=_time(rights.get('checked_at'))
    if stamp is None or stamp>now+timedelta(minutes=5):
        raise ValueError('feed permission timestamp invalid')
    return endpoint,cadence,key,fields


def fetch_feed(source, state, *, http=None, now=None, allow_network=True):
    now=now or datetime.now(timezone.utc)
    if not isinstance(source,dict) or not isinstance(state,dict):
        return [],{'source_id':None,'status':'invalid_config','returned_count':None,'gates':[]}
    sid=source.get('id')
    report={'source_id':sid,'status':'disabled','returned_count':None,'duplicate_count':0,'invalid_count':0,'gates':[]}
    rights=source.get('rights') or {};approval=source.get('owner_approval')
    if not isinstance(rights,dict):
        report['status']='invalid_config';return [],report
    if rights.get('status')!='permitted':report['gates'].append('BLOCKED_SOURCE_RIGHTS')
    if source.get('enabled') is not True or report['gates']:
        return [],report
    try:
        if not isinstance(sid,str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}',sid):
            raise ValueError('invalid feed ID')
        endpoint,cadence,key,fields=_config(source,now)
        prior_approval = {}
        if isinstance(approval,dict) and approval.get('endpoint') == endpoint:
            approved_at = _time(approval.get('approved_at'))
            try:
                reference = _text(approval.get('reference'),600)
            except ValueError:
                reference = None
            if (approved_at is not None and approved_at <= now + timedelta(minutes=5)
                    and reference):
                prior_approval = {'owner_reference':reference,'owner_approved_at':approval['approved_at'],
                                  'approved_endpoint':endpoint}
        previous=state.get(sid,{})
        if not isinstance(previous,dict):raise ValueError('corrupt feed health')
        cached=_restore_cache(source,previous)
        last=previous.get('last_attempt_at')
        if last is not None and _time(last) is None:raise ValueError('corrupt feed health timestamp')
        if last and (now-_time(last)).total_seconds()<cadence:
            report['status']='not_due';return cached or [],report
    except (TypeError,ValueError):
        report['status']='invalid_config';return [],report
    if not allow_network:
        report['status']='network_not_allowed';return [],report
    own=http is None;client=http if http is not None else HTTPClient('jobbie-public-feed/1.0',timeout=15,max_retries=1)
    response=None
    state[sid]={**previous,'last_attempt_at':now.isoformat()}
    try:
        options={'allow_redirects':False,'stream':True}
        etag=previous.get('etag')
        if (cached is not None and isinstance(etag,str) and 0<len(etag)<=512
                and all(32<=ord(ch)<=126 for ch in etag)):
            options.update(headers={'If-None-Match':etag},allow_not_modified=True)
        response=client.get(endpoint,**options)
        if response.status_code==304:
            if cached is None or 'headers' not in options:raise ValueError('unexpected not-modified response')
            invalid=previous.get('cached_invalid_count',0)
            if type(invalid) is not int or invalid<0:raise ValueError('invalid cached source status')
            report.update(status='partial' if invalid else 'not_modified',not_modified=True,
                          returned_count=len(cached),invalid_count=invalid)
            state[sid]['last_partial_at' if invalid else 'last_success_at']=now.isoformat()
            return cached,report
        if response.status_code!=200:
            raise requests.HTTPError('feed HTTP failure',response=response)
        chunks=[];size=0
        for chunk in response.iter_content(chunk_size=65536):
            size+=len(chunk)
            if size>MAX_BYTES:raise ValueError('feed response exceeds bound')
            chunks.append(chunk)
        raw=b''.join(chunks)
        def reject_constant(_):raise ValueError('non-finite feed JSON')
        if source['format']=='csv':
            reader=csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''))
            names=reader.fieldnames
            if (not names or len(names)>100 or any(not isinstance(n,str) or not n for n in names)
                    or len(set(names))!=len(names)):
                raise ValueError('invalid CSV columns')
            rows=list(itertools.islice(reader,MAX_ITEMS+1))
            if any(None in row for row in rows):raise ValueError('invalid CSV row')
            payload=None
        else:
            payload=json.loads(raw,parse_constant=reject_constant)
            rows=payload.get(key) if key is not None and isinstance(payload,dict) else payload if key is None else None
        if not isinstance(rows,list) or len(rows)>MAX_ITEMS:raise ValueError('invalid/bounded feed rows')
        updated=_time(payload.get('updated_at')) if isinstance(payload,dict) else None
        digest=hashlib.sha256(raw).hexdigest();leads=[];seen={}
        for row in rows:
            if not isinstance(row,dict):raise ValueError('feed row must be an object')
            def field(name):return row.get(fields.get(name,name))
            url=public_https_url(field('url'))
            if not url:
                if source['format']=='csv':
                    report['invalid_count']+=1
                    continue
                raise ValueError('feed lead URL is unsafe or missing')
            canonical=canonical_job_url(url)
            identifier=field('id')
            if identifier is not None:
                if isinstance(identifier,bool) or not isinstance(identifier,(str,int)):raise ValueError('invalid source ID')
                identifier=_text(str(identifier),128)
            identity=identifier or hashlib.sha256(canonical.encode()).hexdigest()
            req=_text(str(field('official_req_id')),128) if field('official_req_id') is not None else None
            title,location=_text(field('title')),_text(field('location'))
            posted=field('posted_at');calendar=None
            if isinstance(posted,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}',posted):
                from datetime import date
                try:calendar=date.fromisoformat(posted).isoformat()
                except ValueError:pass
            instant=_time(posted)
            fingerprint=(canonical,_text(field('company'),160),req,title,location,instant,calendar)
            if identity in seen:
                if seen[identity]!=fingerprint:raise ValueError('conflicting feed source ID')
                report['duplicate_count']+=1;continue
            seen[identity]=fingerprint
            leads.append(FeedLead(lead_id=f'{sid}:{identity}',source_id=sid,source_url=endpoint,
                source_record_id=identifier,employer=fingerprint[1],title=title,
                location=location,url=url,observed_at=now,source_blob_sha256=digest,
                feed_updated_at=updated,reported_posted_at=instant,reported_posted_date=calendar,official_req_id=req,
                rights_metadata={'status':rights['status'],'url':rights['url'],'basis':rights['basis'],
                    'checked_at':rights['checked_at'], **prior_approval,
                    'evidence_kind':'reviewed_configuration_claim'}))
        report.update(status='partial' if report['invalid_count'] else ('ok' if leads else 'empty'),returned_count=len(leads),blob_sha256=digest,
                      observed_at=now.isoformat(),feed_updated_at=updated.isoformat() if updated else None)
        state[sid].update(**({'last_partial_at':now.isoformat()} if report['invalid_count'] else {'last_success_at':now.isoformat()}),
                          blob_sha256=digest,cache_signature=_cache_signature(source),cached_leads=_cache_rows(leads),
                          cached_invalid_count=report['invalid_count'])
        received_etag=response.headers.get('ETag')
        if isinstance(received_etag,str) and 0<len(received_etag)<=512 and all(32<=ord(ch)<=126 for ch in received_etag):
            state[sid]['etag']=received_etag
        else:
            state[sid].pop('etag',None)
        return leads,report
    except StateOutcomeUnknown:
        raise
    except Exception as error:
        status=getattr(getattr(error,'response',None),'status_code',None)
        report.update(status='failed',error_type=type(error).__name__,http_status=status if isinstance(status,int) else None)
        return [],report
    finally:
        if response is not None:response.close()
        if own:client.session.close()


def collect_feeds(manifest_path, state, *, http=None, now=None, allow_network=True):
    """Optional errors are reports, never a reason to skip original employers."""
    if not isinstance(state,dict):
        return [],[{'source_id':None,'status':'corrupt_health','returned_count':None,'gates':[]}]
    try:
        sources=load_manifest(manifest_path)
    except Exception as error:
        return [],[{'source_id':None,'status':'invalid_manifest','returned_count':None,
                    'error_type':type(error).__name__,'gates':[]}]
    leads=[];reports=[]
    for source in sources:
        try:
            found,report=fetch_feed(source,state,http=http,now=now,allow_network=allow_network)
        except StateOutcomeUnknown:
            raise
        except Exception as error:
            found=[];report={'source_id':source.get('id'),'status':'failed','returned_count':None,
                             'error_type':type(error).__name__,'gates':[]}
        leads.extend(found);reports.append(report)
    return leads,reports


def _company_key(value):
    return ''.join(c for c in unicodedata.normalize('NFKC',value).casefold() if c.isalnum())


@dataclass(frozen=True)
class OfficialPostingIndex:
    names: frozenset
    by_url: dict


def build_official_index(official_jobs, company_config):
    """One bounded pass per employer fetch, reused by every optional lead."""
    names=[company_config['name'],*company_config.get('aliases',[])]
    if company_config['name']=='Microsoft Research':names.append('Microsoft')
    names=frozenset(_company_key(n) for n in names);by_url={}
    for job in official_jobs:
        if _company_key(job.company) not in names:continue
        url=canonical_job_url(job.url)
        if url:by_url.setdefault(url,[]).append(job)
    return OfficialPostingIndex(names,by_url)


def confirm_lead(lead, official_jobs, company_config, *, now=None):
    if company_config.get('enabled') is not True or not lead.employer:return None
    index=official_jobs if isinstance(official_jobs,OfficialPostingIndex) else build_official_index(official_jobs,company_config)
    if _company_key(lead.employer) not in index.names:return None
    url=canonical_job_url(lead.url);matches=index.by_url.get(url,[])
    identities={(j.id,j.source_platform,j.source_job_id,getattr(j,'official_req_id',None)) for j in matches}
    if len(identities)!=1:return None
    job=matches[0]
    req=getattr(job,'official_req_id',None)
    if job.source_platform in {'greenhouse','ashby','oracle_careers'}:req=job.source_job_id
    if lead.official_req_id and req!=lead.official_req_id:return None
    return LeadConfirmation(lead.source_id,lead.lead_id,job.id,url,company_config['name'],now or datetime.now(timezone.utc))
