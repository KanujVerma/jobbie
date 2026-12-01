"""Unverified public leads are gated away from alerts and arbitrary URL fetches."""
import copy
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
import requests

from src.public_feeds import fetch_feed, confirm_lead, load_manifest
from src.job_identity import canonical_job_url

NOW = datetime(2026, 11, 11, 23, tzinfo=timezone.utc)
ENDPOINT = 'https://raw.githubusercontent.com/example/public-jobs/main/jobs.json'


def source(**changes):
    return {'id':'fixture', 'enabled':True, 'endpoint':ENDPOINT, 'format':'json',
            'rows_key':'jobs', 'refresh_seconds':3600,
            'rights':{'status':'permitted','url':'https://example.com/data-policy',
                      'basis':'Synthetic fixture only','checked_at':'2026-11-11T20:00:00Z'},
            'owner_approval':{'endpoint':ENDPOINT,'reference':'fixture-owner-approval',
                              'approved_at':'2026-11-11T20:00:00Z'}, **changes}


def row(identifier='1', **changes):
    return {'id':identifier,'company':'Example Labs','title':'Software Engineer',
            'location':'United States','url':f'https://example.com/jobs/{identifier}', **changes}


def http_for(payload, status=200):
    http=MagicMock()
    http.get.return_value=MagicMock(status_code=status,headers={},
        iter_content=MagicMock(return_value=[json.dumps(payload).encode()]))
    return http


def test_unknown_persistence_stops_feed_collection_before_next_source(monkeypatch):
    from src.database_state import StateOutcomeUnknown
    from src.http import HTTPClient
    from src.public_feeds import collect_feeds
    import src.public_feeds as module
    client = HTTPClient('test', max_retries=0)
    client.session.request = MagicMock()
    def fail(): raise StateOutcomeUnknown('synthetic-private-marker')
    client.configure_rate_limit({}, fail)
    monkeypatch.setattr(module, 'load_manifest', lambda _: [source(), source(id='second')])
    state = {}
    with pytest.raises(StateOutcomeUnknown): collect_feeds('synthetic', state, http=client, now=NOW)
    assert 'fixture' in state and 'second' not in state
    client.session.request.assert_not_called()


def test_discovered_boards_group_real_ats_links_without_asserting_ownership():
    from src.public_feeds import candidate_boards
    leads = [
        {'employer': 'Example', 'url': 'https://boards.greenhouse.io/example/jobs/123', 'source_id': 'one'},
        {'employer': 'Example', 'url': 'https://job-boards.greenhouse.io/example/jobs/456', 'source_id': 'two'},
        {'employer': 'Other', 'url': 'https://jobs.ashbyhq.com/other/abc', 'source_id': 'one'},
        {'employer': 'Fake', 'url': 'https://jobs.ashbyhq.com.attacker.test/fake/abc', 'source_id': 'one'},
        {'employer': 'Unsafe', 'url': 'https://u:p@jobs.ashbyhq.com/unsafe/abc', 'source_id': 'one'},
        {'employer': 'No job', 'url': 'https://boards.greenhouse.io/embed/job_app?for=foo', 'source_id': 'one'},
    ]
    result = candidate_boards(leads)
    assert [(x['provider'], x['board_id']) for x in result] == [('greenhouse', 'example'), ('ashby', 'other')]
    assert result[0]['lead_count'] == 2
    assert result[0]['source_ids'] == ['one', 'two']
    assert all(x['ownership'] == 'unverified' for x in result)


def test_candidate_proposal_binds_retained_board_to_manual_evidence(monkeypatch):
    from src.public_feeds import propose_candidate
    import src.company_intake as intake
    leads = [{'employer': 'Example Labs', 'url': 'https://jobs.ashbyhq.com/example/abc', 'source_id': 'fixture'}]
    evidence = {'schema_version': 1, 'company_name': 'Example Labs', 'verified_aliases': [],
        'provider': 'ashby', 'board_id': 'example', 'board_url': 'https://jobs.ashbyhq.com/example',
        'employer_careers_url': 'https://example.com/careers',
        'ownership': {'status': 'verified', 'url': 'https://example.com/careers',
            'span': 'Synthetic link on official employer page', 'board_url': 'https://jobs.ashbyhq.com/example',
            'retrieved_at': '2026-11-11T20:00:00Z'},
        'permission': {'status': 'unknown'}}
    result = propose_candidate(leads, [], evidence, now=NOW)
    assert result['config_proposal'] is None and 'BLOCKED_SOURCE_RIGHTS' in result['gates']
    other = copy.deepcopy(evidence)
    other['board_id'] = 'another'
    with pytest.raises(ValueError, match='candidate'):
        propose_candidate(leads, [], other, now=NOW)
    class Stub:
        def __init__(self, *args): self.fetch_errors = []
        def fetch(self): return iter([])
    monkeypatch.setitem(intake.SOURCE_ADAPTERS, 'ashby', Stub)
    evidence['permission'] = {'status': 'permitted', 'url': 'https://example.com/terms',
                              'basis': 'Synthetic fixture', 'checked_at': '2026-11-11T20:00:00Z'}
    result = propose_candidate(leads, [], evidence, live_check=True, http=MagicMock(), now=NOW)
    assert result['state'] == 'proposal' and result['config_proposal']['enabled'] is False
    assert result['ownership_check'] == 'manual_evidence_supplied_requires_review'
    assert 'ACTIVATION_REQUIRES_REVIEWED_SCOPE_BASELINE_AND_ROLLBACK' in result['gates']


def test_employer_link_observation_never_claims_verified_ownership():
    from src.public_feeds import observe_employer_links
    evidence = {'provider': 'ashby', 'board_id': 'example',
                'board_url': 'https://jobs.ashbyhq.com/example',
                'employer_careers_url': 'https://example.com/careers'}
    observation = {'page_url': 'https://example.com/careers',
                   'links': ['https://jobs.ashbyhq.com/example/abc-123']}
    result = observe_employer_links(observation, evidence)
    assert result['status'] == 'matching_link_observed'
    assert result['authority'] == 'user_supplied_observation_unverified'
    for link in ['https://jobs.ashbyhq.com.attacker.test/example/abc-123',
                 'https://jobs.ashbyhq.com/other/abc-123']:
        assert observe_employer_links({**observation, 'links': [link]}, evidence)['status'] == 'unresolved'
    with pytest.raises(ValueError, match='employer'):
        observe_employer_links({**observation, 'page_url': 'https://attacker.test/careers'}, evidence)


@pytest.mark.parametrize('provider,board_url,link', [
    ('ashby', 'https://jobs.ashbyhq.com/example', 'https://jobs.ashbyhq.com/example?utm_source=careers'),
    ('greenhouse', 'https://job-boards.greenhouse.io/example', 'https://boards.greenhouse.io/example?gh_src=campaign'),
])
def test_employer_observation_accepts_board_tracking_links(provider, board_url, link):
    from src.public_feeds import observe_employer_links
    evidence = {'provider': provider, 'board_id': 'example', 'board_url': board_url,
                'employer_careers_url': 'https://example.com/careers'}
    observation = {'page_url': 'https://example.com/careers', 'links': [link]}
    assert observe_employer_links(observation, evidence)['status'] == 'matching_link_observed'
    assert observe_employer_links({**observation, 'links': [board_url+'?token=secret']}, evidence)['status'] == 'unresolved'
    assert observe_employer_links({**observation, 'links': [board_url+'?redirect=elsewhere']}, evidence)['status'] == 'unresolved'


@pytest.mark.parametrize('link', [
    'https://jobs.ashbyhq.com/example?utm_source=%ZZ',
    'https://jobs.ashbyhq.com/example?utm_source=%FF',
    'https://jobs.ashbyhq.com/example/abc-123?redirect=elsewhere',
    'https://jobs.ashbyhq.com/example/abc-123?utm_source=%ZZ',
])
def test_employer_observation_rejects_invalid_posting_and_board_queries(link):
    from src.public_feeds import observe_employer_links
    evidence = {'provider': 'ashby', 'board_id': 'example',
                'board_url': 'https://jobs.ashbyhq.com/example',
                'employer_careers_url': 'https://example.com/careers'}
    observation = {'page_url': 'https://example.com/careers', 'links': [link]}
    assert observe_employer_links(observation, evidence)['status'] == 'unresolved'


def test_discovered_lever_boards_are_grouped_but_not_verified():
    from src.public_feeds import candidate_boards
    leads = [
        {'employer': 'Example', 'url': 'https://jobs.lever.co/Example/abc-123', 'source_id': 'one'},
        {'employer': 'Example', 'url': 'https://jobs.lever.co/example/def-456', 'source_id': 'two'},
        {'employer': 'European', 'url': 'https://jobs.eu.lever.co/example/abc-123', 'source_id': 'one'},
        {'employer': 'Impostor', 'url': 'https://jobs.lever.co.attacker.test/example/abc-123', 'source_id': 'one'},
        {'employer': 'Board only', 'url': 'https://jobs.lever.co/example', 'source_id': 'one'},
        {'employer': 'Invalid', 'url': 'https://jobs.lever.co/example/abc-123/apply', 'source_id': 'one'},
    ]
    result = candidate_boards(leads)
    assert [(r['provider'], r['board_url'], r['lead_count']) for r in result] == [
        ('lever', 'https://jobs.lever.co/Example', 2),
        ('lever', 'https://jobs.eu.lever.co/example', 1),
    ]
    assert result[0]['source_ids'] == ['one', 'two']
    assert all(r['ownership'] == 'unverified' for r in result)


def test_disabled_or_unpermitted_sources_make_no_requests():
    http=http_for({'jobs':[row()]})
    for cfg in [source(enabled=False),source(rights={'status':'unknown'}),
                source(rights={'status':'prohibited'})]:
        leads,report=fetch_feed(cfg,{},http=http,now=NOW)
        assert leads==[] and report['returned_count'] is None
    http.get.assert_not_called()


def test_permitted_source_does_not_need_per_source_owner_approval():
    http=http_for({'jobs':[row()]})
    leads,report=fetch_feed(source(owner_approval=None),{},http=http,now=NOW)
    assert report['status']=='ok' and len(leads)==1
    assert leads[0].rights_metadata['status']=='permitted'
    assert 'owner_reference' not in leads[0].rights_metadata
    http.get.assert_called_once()


def test_permitted_label_without_rights_evidence_cannot_enable_source():
    http=http_for({'jobs':[row()]})
    leads,report=fetch_feed(source(rights={'status':'permitted'},owner_approval=None),{},http=http,now=NOW)
    assert not leads and report['status']=='invalid_config'
    http.get.assert_not_called()


def test_csv_source_preserves_unverified_posting_date_and_skips_bad_url():
    data = ('job_id,company,title,locations,posted,apply_url\n'
            '1,Example Labs,AI Engineer,United States,2026-11-10,https://example.com/jobs/1\n'
            '2,Other,Engineer,US,2026-11-10,http://example.com/jobs/2\n').encode()
    http=MagicMock()
    http.get.return_value=MagicMock(status_code=200,headers={},iter_content=MagicMock(return_value=[data]))
    cfg=source(endpoint='https://raw.githubusercontent.com/example/public-jobs/main/jobs.csv',
               format='csv',rows_key=None,owner_approval=None,
               field_map={'id':'job_id','location':'locations','posted_at':'posted','url':'apply_url'})
    leads,report=fetch_feed(cfg,{},http=http,now=NOW)
    assert report['status']=='partial' and report['invalid_count']==1
    assert len(leads)==1 and leads[0].reported_posted_date=='2026-11-10'
    assert leads[0].employer_posted_at is None and leads[0].confirmation_status=='lead'


def test_csv_duplicate_header_is_rejected():
    data=b'id,id,url\n1,2,https://example.com/jobs/1\n'
    http=MagicMock()
    http.get.return_value=MagicMock(status_code=200,headers={},iter_content=MagicMock(return_value=[data]))
    cfg=source(endpoint='https://raw.githubusercontent.com/example/public-jobs/main/jobs.csv',
               format='csv',rows_key=None,owner_approval=None)
    leads,report=fetch_feed(cfg,{},http=http,now=NOW)
    assert not leads and report['status']=='failed'


def test_unchanged_feed_reuses_cached_unverified_leads_and_etag():
    from src.public_feeds import search_cached_leads
    state={}
    http=http_for({'jobs':[row()]})
    http.get.return_value.headers={'ETag':'"v1"'}
    leads,report=fetch_feed(source(),state,http=http,now=NOW)
    assert report['status']=='ok' and len(leads)==1
    before=copy.deepcopy(state)
    cached,report=fetch_feed(source(),state,http=http,now=NOW+timedelta(minutes=30))
    assert report['status']=='not_due' and cached==leads and state==before
    assert search_cached_leads(state,'example',[source()],now=NOW)[0]['confirmation_status']=='lead'
    response=MagicMock(status_code=304,headers={})
    http.get.return_value=response
    cached,report=fetch_feed(source(),state,http=http,now=NOW+timedelta(hours=2))
    assert report['status']=='not_modified' and report['not_modified'] is True and cached==leads
    assert http.get.call_args.kwargs['headers']=={'If-None-Match':'"v1"'}
    response.iter_content.assert_not_called()


def test_revoked_rights_prevent_cached_leads_from_being_used():
    state={}
    fetch_feed(source(),state,http=http_for({'jobs':[row()]}),now=NOW)
    leads,report=fetch_feed(source(rights={'status':'prohibited'}),state,http=MagicMock(),now=NOW+timedelta(minutes=1))
    assert not leads and 'BLOCKED_SOURCE_RIGHTS' in report['gates']


def test_feed_search_reads_retained_leads_without_network(tmp_path):
    import subprocess,sys,yaml
    state={}
    fetch_feed(source(),state,http=http_for({'jobs':[row(url='https://boards.greenhouse.io/example/jobs/123')]}),now=NOW)
    state_file=tmp_path/'state.json'
    from src.storage import _empty_state
    ledger=_empty_state();ledger['feed_health']=state
    state_file.write_text(json.dumps(ledger))
    manifest=tmp_path/'feeds.yaml'
    manifest.write_text(yaml.safe_dump({'schema_version':1,'feeds':[source()]}))
    config=tmp_path/'config.yaml'
    config.write_text(yaml.safe_dump({'defaults':{'state_path':str(state_file),'public_feeds_manifest':str(manifest)},
                                     'companies':[],'filters':{}}))
    result=subprocess.run([sys.executable,'main.py','--config',str(config),'feed-search','--text','Example'],
                          capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    rows=json.loads(result.stdout)
    assert len(rows)==1 and rows[0]['confirmation_status']=='lead'
    boards=subprocess.run([sys.executable,'main.py','--config',str(config),'feed-search','--boards'],
                          capture_output=True,text=True)
    assert boards.returncode==0,boards.stderr
    found=json.loads(boards.stdout)
    assert len(found)==1 and found[0]['board_id']=='example'
    assert found[0]['ownership']=='unverified'
    evidence = {'schema_version': 1, 'company_name': 'Example Labs', 'verified_aliases': [],
                'provider': 'greenhouse', 'board_id': 'example',
                'board_url': 'https://job-boards.greenhouse.io/example',
                'employer_careers_url': 'https://example.com/careers',
                'ownership': {'status': 'unknown'}, 'permission': {'status': 'unknown'}}
    packet = tmp_path/'evidence.json'
    packet.write_text(json.dumps(evidence))
    proposal = subprocess.run([sys.executable, 'main.py', '--config', str(config), 'feed-search',
                               '--proposal-evidence', str(packet)], capture_output=True, text=True)
    assert proposal.returncode == 0, proposal.stderr
    result = json.loads(proposal.stdout)
    assert result['candidate']['ownership'] == 'unverified'
    assert result['config_proposal'] is None and 'BLOCKED_SOURCE_RIGHTS' in result['gates']
    observation = tmp_path/'observation.json'
    observation.write_text(json.dumps({'page_url': 'https://example.com/careers',
        'links': ['https://boards.greenhouse.io/example/jobs/123']}))
    proposal = subprocess.run([sys.executable, 'main.py', '--config', str(config), 'feed-search',
                               '--proposal-evidence', str(packet), '--ownership-observation', str(observation),
                               '--live-check'], capture_output=True, text=True)
    assert proposal.returncode == 0, proposal.stderr
    result = json.loads(proposal.stdout)
    assert result['employer_link_observation']['status'] == 'matching_link_observed'
    assert result['employer_link_observation']['authority'] == 'user_supplied_observation_unverified'
    assert result['config_proposal'] is None and 'BLOCKED_SOURCE_RIGHTS' in result['gates']
    no_evidence = subprocess.run([sys.executable, 'main.py', '--config', str(config), 'feed-search',
                                  '--ownership-observation', str(observation)], capture_output=True, text=True)
    assert no_evidence.returncode != 0


@pytest.mark.parametrize('search_options', [['--text', 'Example Labs'], ['--limit', '1']])
def test_candidate_proposal_checks_conflicts_outside_search_subset(tmp_path, search_options):
    import subprocess, sys, yaml
    from src.storage import _empty_state
    state = {}
    fetch_feed(source(), state, http=http_for({'jobs': [
        row('1', url='https://jobs.ashbyhq.com/example/first'),
        row('2', company='Other Employer', url='https://jobs.ashbyhq.com/example/second'),
    ]}), now=NOW)
    ledger = _empty_state(); ledger['feed_health'] = state
    state_file = tmp_path/'state.json'; state_file.write_text(json.dumps(ledger))
    manifest = tmp_path/'feeds.yaml'; manifest.write_text(yaml.safe_dump({'schema_version': 1, 'feeds': [source()]}))
    config = tmp_path/'config.yaml'; config.write_text(yaml.safe_dump({
        'defaults': {'state_path': str(state_file), 'public_feeds_manifest': str(manifest)},
        'companies': [], 'filters': {}}))
    evidence = {'company_name': 'Example Labs', 'provider': 'ashby', 'board_id': 'example',
                'board_url': 'https://jobs.ashbyhq.com/example', 'permission': {'status': 'unknown'}}
    packet = tmp_path/'evidence.json'; packet.write_text(json.dumps(evidence))
    result = subprocess.run([sys.executable, 'main.py', '--config', str(config), 'feed-search',
                             *search_options, '--proposal-evidence', str(packet)], capture_output=True, text=True)
    assert result.returncode != 0
    assert 'candidate employer name is missing or ambiguous' in result.stderr
    # A single matching retained lead takes the same CLI path successfully.
    state = {}
    fetch_feed(source(), state, http=http_for({'jobs': [
        row('1', url='https://jobs.ashbyhq.com/example/first')]}), now=NOW)
    ledger['feed_health'] = state; state_file.write_text(json.dumps(ledger))
    result = subprocess.run([sys.executable, 'main.py', '--config', str(config), 'feed-search',
                             *search_options, '--proposal-evidence', str(packet)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'BLOCKED_SOURCE_RIGHTS' in json.loads(result.stdout)['gates']


def test_candidate_check_rejects_invalid_retained_cache():
    from src.public_feeds import all_cached_leads_for_candidate
    state = {}
    fetch_feed(source(), state, http=http_for({'jobs': [row()]}), now=NOW)
    state['fixture']['cached_leads'] = 'corrupt'
    with pytest.raises(ValueError, match='cache'):
        all_cached_leads_for_candidate(state, [source()], now=NOW)


def test_candidate_check_rejects_missing_cache_with_prior_success():
    from src.public_feeds import all_cached_leads_for_candidate
    state = {}
    fetch_feed(source(), state, http=http_for({'jobs': [row()]}), now=NOW)
    del state['fixture']['cached_leads']
    with pytest.raises(ValueError, match='missing candidate cache'):
        all_cached_leads_for_candidate(state, [source()], now=NOW)
    assert all_cached_leads_for_candidate({'fixture': {'last_attempt_at': NOW.isoformat()}}, [source()], now=NOW) == []


@pytest.mark.parametrize('endpoint', ['http://raw.githubusercontent.com/a/b/main/x.json',
    'https://127.0.0.1/x.json','https://evil.example/jobs.json',
    'https://user:secret@raw.githubusercontent.com/a/b/main/x.json',
    'https://raw.githubusercontent.com/a/b/main/x.json?token=secret'])
def test_hostile_endpoint_never_fetched(endpoint):
    http=http_for({'jobs':[]});cfg=source(endpoint=endpoint)
    cfg['owner_approval']['endpoint']=endpoint
    leads,report=fetch_feed(cfg,{},http=http,now=NOW)
    assert not leads and report['status']=='invalid_config'
    http.get.assert_not_called()


def test_normalized_leads_preserve_provenance_and_unknowns():
    http=http_for({'updated_at':'2026-11-10T12:00:00Z','jobs':[row()]})
    leads,report=fetch_feed(source(),{},http=http,now=NOW)
    assert report['status']=='ok' and report['returned_count']==1
    lead=leads[0]
    assert lead.confirmation_status=='lead'
    assert lead.source_id=='fixture' and lead.source_url==ENDPOINT
    assert lead.observed_at==NOW
    assert lead.employer_posted_at is None
    assert lead.feed_updated_at.isoformat()=='2026-11-10T12:00:00+00:00'
    assert lead.reported_posted_at is None
    assert http.get.call_args.kwargs['allow_redirects'] is False
    assert http.get.call_args.kwargs['stream'] is True


def test_empty_response_is_successful_empty_not_source_failure():
    leads,r=fetch_feed(source(),{},http=http_for({'jobs':[]}),now=NOW)
    assert leads==[] and r['status']=='empty' and r['returned_count']==0


@pytest.mark.parametrize('code',[403,404,429])
def test_http_failure_is_isolated_without_empty_success(code):
    http=MagicMock();response=requests.Response();response.status_code=code;response.raw=MagicMock()
    http.get.side_effect=requests.HTTPError('https://secret.example/token',response=response)
    leads,r=fetch_feed(source(),{},http=http,now=NOW)
    assert not leads and r['status']=='failed' and r['http_status']==code
    assert r['returned_count'] is None
    assert 'secret.example' not in json.dumps(r)


def test_redirect_is_not_followed_or_parsed():
    http=http_for({'jobs':[row()]},status=302)
    leads,r=fetch_feed(source(),{},http=http,now=NOW)
    assert not leads and r['status']=='failed'
    assert http.get.call_args.kwargs['allow_redirects'] is False


def test_source_identity_duplicates_and_distinct_requisitions():
    http=http_for({'jobs':[row('1'),row('1'),row('2')]})
    leads,r=fetch_feed(source(),{},http=http,now=NOW)
    assert len(leads)==2 and r['duplicate_count']==1
    assert leads[0].lead_id!=leads[1].lead_id
    http=http_for({'jobs':[row('1'),row('1',url='https://example.com/other')]})
    leads,r=fetch_feed(source(),{},http=http,now=NOW)
    assert not leads and r['status']=='failed'


def test_refresh_interval_uses_health_without_network():
    state={}
    fetch_feed(source(),state,http=http_for({'jobs':[row()]}),now=NOW)
    http=http_for({'jobs':[row('2')]})
    leads,r=fetch_feed(source(),state,http=http,now=NOW+timedelta(minutes=30))
    assert [lead.source_record_id for lead in leads]==['1'] and r['status']=='not_due'
    http.get.assert_not_called()


def test_canonical_url_strips_tracking_but_keeps_requisition_parameters():
    assert canonical_job_url('https://EXAMPLE.com/jobs?job_id=1&utm_source=feed#x')=='https://example.com/jobs?job_id=1'
    assert canonical_job_url('https://example.com/jobs?source=1')!=canonical_job_url('https://example.com/jobs?source=2')
    assert canonical_job_url('https://example.com/jobs?job_id=1')!=canonical_job_url('https://example.com/jobs?job_id=2')
    assert canonical_job_url('https://example.com/Jobs/A')!=canonical_job_url('https://example.com/jobs/a')


def official_job(url='https://example.com/jobs/1', company='Example Labs'):
    from src.models import Job
    return Job(id='official1',company=company,title='Software Engineer',location='United States',
        department=None,category=None,url=url,source_platform='fixture',posted_at=None,
        detected_at=NOW,raw_text='full time',role_type='unknown',priority='normal',matched_keywords=())


def test_lead_requires_exact_approved_employer_job_confirmation():
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row()]}),now=NOW)
    cfg={'name':'Example Labs','enabled':True,'aliases':[]}
    assert confirm_lead(leads[0],[official_job()],cfg,now=NOW).official_job_id=='official1'
    assert confirm_lead(leads[0],[official_job(url='https://example.com/jobs/2')],cfg,now=NOW) is None
    assert confirm_lead(leads[0],[official_job()],{**cfg,'enabled':False},now=NOW) is None
    assert confirm_lead(leads[0],[official_job()],{'name':'Other','enabled':True},now=NOW) is None


def test_unverified_default_feeds_remain_off_with_explicit_rights_block():
    feeds=load_manifest('public-feeds.yaml')
    feeds=[f for f in feeds if f['id'] != 'headcount-entry-level']
    assert len(feeds)==3 and all(f['enabled'] is False for f in feeds)
    http=MagicMock()
    for f in feeds:
        leads,r=fetch_feed(f,{},http=http,now=NOW)
        assert not leads and 'BLOCKED_SOURCE_RIGHTS' in r['gates']
    http.get.assert_not_called()


def test_url_normalization_idempotent_and_retains_meaningful_ids():
    from hypothesis import given, settings, strategies as st
    from urllib.parse import urlencode, parse_qsl, urlsplit
    @settings(max_examples=100, deadline=None)
    @given(st.sampled_from(['job_id','reqId','source','ref','gh_jid']),
           st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789',min_size=1,max_size=40))
    def invariant(key,value):
        url='https://EXAMPLE.com/Jobs/A?'+urlencode([(key,value),('utm_source','feed')])
        result=canonical_job_url(url)
        assert canonical_job_url(result)==result
        assert (key,value) in parse_qsl(urlsplit(result).query)
    invariant()


def test_distinct_requisition_query_values_never_collapse():
    from hypothesis import given, settings, strategies as st
    from urllib.parse import urlencode
    @settings(max_examples=100, deadline=None)
    @given(st.lists(st.text(alphabet='abcdef0123456789',min_size=1,max_size=30),min_size=2,max_size=2,unique=True))
    def invariant(values):
        urls=['https://example.com/jobs?'+urlencode({'job_id':v,'utm_campaign':'x'}) for v in values]
        assert canonical_job_url(urls[0])!=canonical_job_url(urls[1])
    invariant()


@pytest.mark.parametrize('payload',[None,{}, {'jobs':'bad'}, {'jobs':[{'id':'1','url':'https://127.0.0.1/x'}]},
                                    {'jobs':[row()]*5001}])
def test_corrupt_or_oversized_shape_is_not_empty_success(payload):
    leads,r=fetch_feed(source(),{},http=http_for(payload),now=NOW)
    assert leads==[] and r['status']=='failed' and r['returned_count'] is None


def test_oversized_wire_is_bounded():
    from src.public_feeds import MAX_BYTES
    http=MagicMock()
    http.get.return_value=MagicMock(status_code=200,headers={},
        iter_content=MagicMock(return_value=[b'x'*(MAX_BYTES+1)]))
    leads,r=fetch_feed(source(),{},http=http,now=NOW)
    assert not leads and r['status']=='failed'


def test_feed_dates_never_become_verified_employer_time():
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(posted_at='2026-11-10')]}),now=NOW)
    assert leads[0].reported_posted_date=='2026-11-10'
    assert leads[0].reported_posted_at is None and leads[0].employer_posted_at is None


def test_unverified_req_conflict_cannot_confirm_same_url():
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(official_req_id='different')]}),now=NOW)
    assert confirm_lead(leads[0],[official_job()],{'name':'Example Labs','enabled':True},now=NOW) is None


def test_unknown_employer_cannot_confirm_by_title_and_url():
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(company=None)]}),now=NOW)
    assert confirm_lead(leads[0],[official_job()],{'name':'Example Labs','enabled':True},now=NOW) is None


def test_conflicting_same_id_title_is_not_silently_lost():
    leads,r=fetch_feed(source(),{},http=http_for({'jobs':[row(),row(title='Different requisition')]}),now=NOW)
    assert not leads and r['status']=='failed'


def test_corrupt_optional_health_is_reported_without_reset():
    from src.public_feeds import collect_feeds
    broken=['retained malformed metadata']
    before=copy.deepcopy(broken)
    leads,reports=collect_feeds('public-feeds.yaml',broken)
    assert not leads and reports[0]['status']=='corrupt_health'
    assert broken==before


def test_optional_feed_failure_does_not_drop_original_delivery(tmp_path,monkeypatch):
    import main
    from src.config import Config
    from src.storage import _empty_state,POLICY_VERSION
    from types import SimpleNamespace
    state=_empty_state();state['first_run_completed_at']=NOW.isoformat();state['policy_version']=POLICY_VERSION
    state['migrations']={POLICY_VERSION:{'backfill_completed':True}}
    path=tmp_path/'state.json';path.write_text(json.dumps(state))
    class Official:
        def __init__(self,*a,**kw):pass
        def fetch(self):return [official_job()]
    cfg=Config(defaults={'state_path':str(path),'request_delay_seconds':[0,0],
                         'public_feeds_manifest':'fixture.yaml'},filters={},companies=[
                             {'name':'Example Labs','adapter':'official','config':{}}])
    from src.freshness import observe_scan, source_key
    from datetime import timedelta
    baseline=datetime.now(timezone.utc)-timedelta(minutes=2)
    observe_scan(state,source_key(cfg.companies[0]),[],baseline,baseline,complete=True)
    path.write_text(json.dumps(state))
    sender=MagicMock();sender.send_job_alert.return_value=True
    monkeypatch.setattr(main,'load_config',lambda _:cfg)
    monkeypatch.setattr(main,'ADAPTER_REGISTRY',{'official':Official})
    monkeypatch.setattr(main,'HTTPClient',MagicMock())
    monkeypatch.setattr(main,'Notifier',MagicMock(return_value=sender))
    monkeypatch.setattr(main,'apply_filter_pipeline',lambda j,*a:(j,[]))
    monkeypatch.setattr(main,'collect_feeds',lambda *a,**kw:([],[{'source_id':'bad','status':'failed','returned_count':None}]))
    monkeypatch.setenv('DISCORD_WEBHOOK_URL','https://discord.com/api/webhooks/synthetic')
    assert main.do_run(SimpleNamespace(config='unused',dry_run=False))==0
    sender.send_job_alert.assert_called_once()
    saved=json.loads(path.read_text())
    assert saved['companies']['Example Labs']['seen_jobs']['official1']['alerted'] is True
    assert saved['last_heartbeat']['optional_feeds'][0]['status']=='failed'


def test_feed_cli_defaults_to_no_network_without_production_mutation():
    import subprocess,sys,hashlib
    from pathlib import Path
    before={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in ['companies.yaml','state/seen_jobs.json']}
    r=subprocess.run([sys.executable,'main.py','feed-check','--manifest','public-feeds.yaml'],capture_output=True,text=True)
    assert r.returncode==0,r.stderr
    data=json.loads(r.stdout)
    assert data['leads']==[]
    assert next(x for x in data['sources'] if x['source_id']=='headcount-entry-level')['status']=='network_not_allowed'
    assert all(x['status']=='disabled' for x in data['sources'] if x['source_id']!='headcount-entry-level')
    assert before=={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in before}


def test_known_ats_posting_application_urls_share_identity():
    assert canonical_job_url('https://jobs.ashbyhq.com/Example/abc-123/application?utm_source=x')==canonical_job_url('https://jobs.ashbyhq.com/Example/abc-123')
    assert canonical_job_url('https://boards.greenhouse.io/example/jobs/123?gh_jid=123')==canonical_job_url('https://job-boards.greenhouse.io/example/jobs/123')
    assert canonical_job_url('https://boards.greenhouse.io/example/jobs/123?gh_jid=456')!=canonical_job_url('https://job-boards.greenhouse.io/example/jobs/123')


def test_alternate_ats_url_confirms_against_actual_official_posting():
    lead_url='https://jobs.ashbyhq.com/Example/abc-123'
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(url=lead_url)]}),now=NOW)
    verified=official_job(url=lead_url+'/application')
    assert confirm_lead(leads[0],[verified],{'name':'Example Labs','enabled':True},now=NOW) is not None


def test_field_mapping_is_literal_and_preserves_unknowns():
    cfg=source(rows_key='listings',field_map={'url':'apply_url','company':'employer_name','id':'req'})
    leads,r=fetch_feed(cfg,{},http=http_for({'listings':[{'req':'A','apply_url':'https://example.com/jobs/A','employer_name':'Example Labs'}]}),now=NOW)
    assert r['status']=='ok' and leads[0].source_record_id=='A'
    assert leads[0].title is None and leads[0].location is None
    assert leads[0].confirmation_status=='lead'


def test_corrupt_feed_health_timestamp_is_retained_and_not_used():
    state={'fixture':{'last_attempt_at':'corrupt'}};before=copy.deepcopy(state)
    http=http_for({'jobs':[row()]})
    leads,r=fetch_feed(source(),state,http=http,now=NOW)
    assert not leads and r['status']=='invalid_config' and state==before
    http.get.assert_not_called()


def test_feed_failure_cadence_is_recorded_without_losing_previous_success():
    state={'fixture':{'last_success_at':(NOW-timedelta(days=1)).isoformat()}}
    http=http_for({},status=403)
    leads,r=fetch_feed(source(),state,http=http,now=NOW)
    assert not leads and r['status']=='failed'
    assert state['fixture']['last_success_at']==(NOW-timedelta(days=1)).isoformat()
    assert state['fixture']['last_attempt_at']==NOW.isoformat()


def test_incomplete_optional_manifest_does_not_raise_or_reset_health(tmp_path):
    from src.public_feeds import collect_feeds
    path=tmp_path/'bad.yaml';path.write_text('schema_version: 1\nfeeds: invalid\n')
    state={'retained':{'last_attempt_at':NOW.isoformat()}};before=copy.deepcopy(state)
    leads,reports=collect_feeds(str(path),state)
    assert not leads and reports[0]['status']=='invalid_manifest' and state==before


@pytest.mark.parametrize('platform', ['greenhouse','ashby','oracle_careers'])
def test_official_source_posting_id_confirmation_and_conflict(platform):
    from dataclasses import replace
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(official_req_id='123')]}),now=NOW)
    job=replace(official_job(),source_platform=platform,source_job_id='123')
    cfg={'name':'Example Labs','enabled':True}
    assert confirm_lead(leads[0],[job],cfg,now=NOW) is not None
    assert confirm_lead(replace(leads[0],official_req_id='456'),[job],cfg,now=NOW) is None


@pytest.mark.parametrize('dates', [('2026-11-01','2026-11-10'),('2026-11-10','2026-11-01')])
def test_conflicting_same_source_id_posting_dates_fail_in_both_orders(dates):
    leads,r=fetch_feed(source(),{},http=http_for({'jobs':[row(posted_at=d) for d in dates]}),now=NOW)
    assert not leads and r['status']=='failed'


def test_equivalent_posting_instants_are_identical_duplicates():
    leads,r=fetch_feed(source(),{},http=http_for({'jobs':[
        row(posted_at='2026-11-10T12:00:00Z'),row(posted_at='2026-11-10T07:00:00-05:00')]}),now=NOW)
    assert len(leads)==1 and r['duplicate_count']==1


def test_normal_poller_indexes_official_jobs_once_for_feed_confirmation(tmp_path,monkeypatch):
    import main
    import src.public_feeds as feeds
    from src.config import Config
    from src.storage import _empty_state
    from types import SimpleNamespace
    from dataclasses import replace
    state=tmp_path/'state.json';state.write_text(json.dumps(_empty_state()));before=state.read_bytes()
    official=[replace(official_job(url=f'https://example.com/jobs/{i}'),id=f'official-{i}') for i in range(100)]
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(str(i),url=f'https://example.com/unmatched/{i}') for i in range(20)]}),now=NOW)
    class Adapter:
        def __init__(self,*a,**kw):pass
        def fetch(self):return official
    cfg=Config(defaults={'state_path':str(state),'request_delay_seconds':[0,0],'public_feeds_manifest':'fixture.yaml'},
        filters={},companies=[{'name':'Example Labs','adapter':'official','enabled':True,'config':{}}])
    monkeypatch.setattr(main,'load_config',lambda _:cfg)
    monkeypatch.setattr(main,'ADAPTER_REGISTRY',{'official':Adapter})
    monkeypatch.setattr(main,'HTTPClient',MagicMock())
    monkeypatch.setattr(main,'Notifier',MagicMock())
    monkeypatch.setattr(main,'apply_filter_pipeline',lambda *a:(None,['excluded']))
    monkeypatch.setattr(main,'collect_feeds',lambda *a,**kw:(leads,[]))
    actual=feeds.canonical_job_url;calls=[]
    def count(value):calls.append(value);return actual(value)
    monkeypatch.setattr(feeds,'canonical_job_url',count)
    assert main.do_run(SimpleNamespace(config='unused',dry_run=True))==0
    print(f'confirmation_url_normalizations={len(calls)}')
    assert len(calls)<=len(official)+len(leads)+10
    assert state.read_bytes()==before


def test_conflicting_official_ids_at_same_url_cannot_confirm():
    from dataclasses import replace
    leads,_=fetch_feed(source(),{},http=http_for({'jobs':[row(official_req_id='123')]}),now=NOW)
    a=replace(official_job(),source_platform='greenhouse',source_job_id='123')
    b=replace(a,source_job_id='456')
    assert confirm_lead(leads[0],[a,b],{'name':'Example Labs','enabled':True},now=NOW) is None
