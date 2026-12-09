import json
from datetime import datetime, timezone

import pytest

from src.auto_discovery import verify_ashby_candidate, registered_monitors, register_completed_baseline

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
CANDIDATE = {'provider': 'ashby', 'board_id': 'example',
             'board_url': 'https://jobs.ashbyhq.com/example',
             'employers': ['Example']}
LEVER = {'provider': 'lever', 'board_id': 'example',
         'board_url': 'https://jobs.lever.co/example', 'employers': ['Example']}
GREENHOUSE = {'provider': 'greenhouse', 'board_id': 'example',
              'board_url': 'https://job-boards.greenhouse.io/example', 'employers': ['Example']}


@pytest.mark.parametrize('hold', [
    {'provider_requests_pending': {'api.ashbyhq.com': True}},
    {'provider_rate_limit_until': {'api.ashbyhq.com': 'unknown'}},
    {'provider_rate_limit_until': {'api.ashbyhq.com': NOW.timestamp() + 60}},
])
def test_discovery_skips_held_provider_and_still_considers_other_boards(hold):
    from src.auto_discovery import choose_candidate

    lead = {'employer': 'Other Labs', 'title': 'Software Engineer',
            'url': 'https://job-boards.greenhouse.io/other/jobs/123'}
    result = choose_candidate([lead], [], hold, NOW, directory=[CANDIDATE])

    assert result['provider'] == 'greenhouse'
    assert result['board_id'] == 'other'
    assert 'auto_source_attempts' not in hold


def test_discovery_can_consider_a_provider_after_its_deadline():
    from src.auto_discovery import choose_candidate

    state = {'provider_rate_limit_until': {'api.ashbyhq.com': NOW.timestamp()}}
    assert choose_candidate([], [], state, NOW, directory=[CANDIDATE]) == CANDIDATE


def test_discovery_prefers_a_job_backed_candidate_to_a_directory_entry():
    from src.auto_discovery import choose_candidate

    lead = {'employer': 'Other Labs', 'title': 'Software Engineer New Grad',
            'url': 'https://job-boards.greenhouse.io/other/jobs/123'}
    result = choose_candidate([lead], [], {}, NOW, directory=[CANDIDATE])

    assert result['provider'] == 'greenhouse'
    assert result['board_id'] == 'other'


def pages(indexable=True, company='Example', link='https://jobs.ashbyhq.com/example/job-1'):
    app = {'organization': {'name': company, 'publicWebsite': 'https://example.com',
                            'hostedJobsPageSlug': 'example', 'allowJobPostIndexing': indexable}}
    return {'https://jobs.ashbyhq.com/robots.txt': (200, 'User-agent: *\nDisallow: /api/\n'),
            'https://api.ashbyhq.com/robots.txt': (200, 'User-agent: *\nAllow: /posting-api/\n'),
            'https://jobs.ashbyhq.com/example': (200, '<script>window.__appData = ' + json.dumps(app) + ';</script>'),
            'https://example.com/robots.txt': (404, ''),
            'https://example.com/careers': (200, '<a href="' + link + '">Careers</a>')}


def lever_pages(link='https://jobs.lever.co/example/job-1'):
    return {'https://jobs.lever.co/robots.txt': (200, 'User-agent: *\nAllow: /\nCrawl-delay: 1\n'),
            'https://api.lever.co/robots.txt': (200, 'User-agent: *\nAllow: /\nCrawl-delay: 1\n'),
            'https://jobs.lever.co/example': (200, '<a href="https://example.com/">Example Home Page</a>'),
            'https://example.com/robots.txt': (200, 'User-agent: *\nAllow: /\n'),
            'https://example.com/careers': (200, '<a href="' + link + '">Open roles</a>')}


def greenhouse_pages(slug='example'):
    return {'https://job-boards.greenhouse.io/robots.txt': (200, 'User-agent: *\nAllow: /\n'),
            'https://boards-api.greenhouse.io/robots.txt': (200, 'User-agent: *\nDisallow: /embed/\n'),
            'https://job-boards.greenhouse.io/example': (200, '<a class="logo" href="https://example.com/"><img alt="Example Logo"></a>'),
            'https://example.com/robots.txt': (200, 'User-agent: *\nAllow: /\n'),
            'https://example.com/careers': (301, ''),
            'https://example.com/careers/': (200, '<script data-rocket-src="https://boards.greenhouse.io/embed/job_board/js?for=' + slug + '"></script>')}


def test_greenhouse_employer_embed_can_be_promoted_only_after_complete_baseline():
    from src.auto_discovery import verify_greenhouse_candidate
    data = greenhouse_pages()
    source = verify_greenhouse_candidate(GREENHOUSE, lambda url: data.get(url, (404, '')))
    assert source['adapter'] == 'greenhouse' and source['config']['board_token'] == 'example'
    state = {'auto_source_pending': {'greenhouse:example': source}, 'companies': {'Example': {
        'source_revision': source['source_revision'], 'seen_jobs': {},
        'source_baselines': {source['source_revision']: {'delivery_acknowledged': False}}}}}
    assert registered_monitors(state, [], pending=True) == [source]
    assert not register_completed_baseline(state, source, complete=False)
    assert register_completed_baseline(state, source, complete=True)
    assert registered_monitors(state, []) == [source]
    other = greenhouse_pages(slug='other')
    assert verify_greenhouse_candidate(GREENHOUSE, lambda url: other.get(url, (404, ''))) is None


def test_greenhouse_can_verify_the_employers_about_us_careers_page():
    from src.auto_discovery import verify_greenhouse_candidate

    data = greenhouse_pages()
    page = 'https://example.com/about-us/careers/'
    data[page] = data['https://example.com/careers/']
    data['https://example.com/careers/'] = (301, '')
    source = verify_greenhouse_candidate(GREENHOUSE, lambda url: data.get(url, (404, '')))
    assert source['config']['employer_careers_url'] == page

    data['https://example.com/robots.txt'] = (200, 'User-agent: *\nDisallow: /about-us/')
    assert verify_greenhouse_candidate(GREENHOUSE, lambda url: data.get(url, (404, ''))) is None


def test_lever_ownership_is_verified_but_uncertain_baseline_stays_pending():
    from src.auto_discovery import verify_lever_candidate
    data = lever_pages()
    source = verify_lever_candidate(LEVER, lambda url: data.get(url, (404, '')))
    assert source['adapter'] == 'lever' and source['config']['slug'] == 'example'
    state = {'auto_source_pending': {'lever:example': source}, 'companies': {}}
    assert registered_monitors(state, [], pending=True) == [source]
    assert not register_completed_baseline(state, source, complete=False)
    assert registered_monitors(state, []) == []
    data = lever_pages(link='https://jobs.lever.co/other/job-1')
    assert verify_lever_candidate(LEVER, lambda url: data.get(url, (404, ''))) is None


def test_stale_monitor_is_not_reverified_during_provider_hold(monkeypatch):
    from unittest.mock import Mock
    import src.auto_discovery as discovery

    source = verify_ashby_candidate(CANDIDATE, lambda url: pages().get(url, (404, '')))
    state = {'provider_requests_pending': {'api.ashbyhq.com': True}}
    verify = Mock()
    persist = Mock()
    monkeypatch.setattr(discovery, 'verify_ashby_candidate', verify)

    assert discovery.revalidate_monitors(state, [source], NOW, persist) == []
    verify.assert_not_called()
    persist.assert_not_called()


def test_expired_source_access_is_rechecked_without_discarding_its_history(monkeypatch):
    from datetime import timedelta
    from unittest.mock import MagicMock
    import src.auto_discovery as discovery
    data = lever_pages()
    source = discovery.verify_lever_candidate(LEVER, lambda url: data.get(url, (404, '')))
    state = {'companies': {'Example': {'seen_jobs': {'keep': {'alerted': True}}}},
             'auto_source_verified_at': {'lever:example': (NOW - timedelta(days=8)).timestamp()}}
    verifier = MagicMock(return_value=None)
    monkeypatch.setattr(discovery, 'verify_lever_candidate', verifier)
    persist = MagicMock()
    assert discovery.revalidate_monitors(state, [source], NOW, persist) == []
    assert state['companies']['Example']['seen_jobs']['keep']['alerted'] is True
    assert discovery.revalidate_monitors(state, [source], NOW + timedelta(hours=1), persist) == []
    verifier.assert_called_once()
    verifier.return_value = source
    assert discovery.revalidate_monitors(state, [source], NOW + timedelta(days=1), persist) == [source]


def test_revalidation_honors_long_provider_retry_deadline(monkeypatch):
    from datetime import timedelta
    from unittest.mock import MagicMock
    import src.auto_discovery as discovery
    data = lever_pages()
    source = discovery.verify_lever_candidate(LEVER, lambda url: data.get(url, (404, '')))
    verifier = MagicMock(side_effect=discovery.SourceRateLimited(3 * 86400))
    monkeypatch.setattr(discovery, 'verify_lever_candidate', verifier)
    state = {}
    assert discovery.revalidate_monitors(state, [source], NOW, lambda: None) == []
    assert discovery.revalidate_monitors(state, [source], NOW + timedelta(days=2), lambda: None) == []
    verifier.assert_called_once()


def test_refused_access_is_not_repeated_without_new_evidence(monkeypatch):
    from datetime import timedelta
    from unittest.mock import MagicMock
    import src.auto_discovery as discovery
    data = lever_pages()
    source = discovery.verify_lever_candidate(LEVER, lambda url: data.get(url, (404, '')))
    verifier = MagicMock(side_effect=discovery.SourceAccessUnresolved())
    monkeypatch.setattr(discovery, 'verify_lever_candidate', verifier)
    state = {}
    assert discovery.revalidate_monitors(state, [source], NOW, lambda: None) == []
    assert discovery.revalidate_monitors(state, [source], NOW + timedelta(days=30), lambda: None) == []
    assert state['auto_source_recheck_after']['lever:example'] == 'blocked'
    verifier.assert_called_once()


def test_verified_candidate_registers_only_after_complete_silent_baseline():
    source = verify_ashby_candidate(CANDIDATE, lambda url: pages().get(url, (404, '')))
    assert source['enabled'] is True and source['cohort'] == 'discovered'
    state = {'companies': {'Example': {'seen_jobs': {}, 'source_revision': source['source_revision'],
             'source_baselines': {source['source_revision']: {'delivery_acknowledged': False}}}}}
    assert not register_completed_baseline(state, source, complete=False)
    assert registered_monitors(state, []) == []
    assert register_completed_baseline(state, source, complete=True)
    assert registered_monitors(state, []) == [source]
    assert registered_monitors(state, [source]) == []


@pytest.mark.parametrize('data', [pages(indexable=False), pages(company='Other'),
                                  pages(link='https://jobs.ashbyhq.com/other/job-1')])
def test_ambiguous_ownership_or_indexing_never_enables(data):
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


def test_robots_disallow_and_nonpublic_host_are_rejected():
    data = pages()
    data['https://example.com/robots.txt'] = (200, 'User-agent: *\nDisallow: /careers\n')
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


@pytest.mark.parametrize('rules', [
    'User-agent: *\nAllow: /\nDisallow: /care*\n',
    'User-agent: *\nAllow: /\nDisallow: /careers$\n',
])
def test_robots_specific_wildcard_or_end_anchor_blocks_careers(rules):
    data = pages()
    data['https://example.com/robots.txt'] = (200, rules)
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


def test_unavailable_api_robots_does_not_claim_a_blanket_prohibition():
    data = pages()
    data['https://api.ashbyhq.com/robots.txt'] = (401, '')
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is not None


def test_actual_board_access_refusal_remains_unresolved():
    from src.auto_discovery import SourceAccessUnresolved
    data = pages()
    data['https://jobs.ashbyhq.com/example'] = (403, '')
    with pytest.raises(SourceAccessUnresolved):
        verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, '')))


def test_discovery_never_connects_to_a_private_resolved_address(monkeypatch):
    import socket
    from src.auto_discovery import get_public_page
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('127.0.0.1', 443))])
    with pytest.raises(ValueError, match='nonpublic'):
        get_public_page('https://employer.example/careers')
    data = pages()
    data['https://jobs.ashbyhq.com/example'] = (200, data['https://jobs.ashbyhq.com/example'][1].replace('https://example.com', 'https://127.0.0.1'))
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


@pytest.mark.parametrize("discovery_source", ["feed", "rocketlist", "portfolio"])
def test_scanner_persists_pending_then_silently_registers_complete_source(tmp_path, monkeypatch, discovery_source):
    from datetime import timedelta
    from unittest.mock import MagicMock
    from src.models import Job
    from src.public_feeds import FeedLead
    from tests.test_delivery_uncertainty import setup_run
    import src.auto_discovery as discovery

    main, path, _, sender, args = setup_run(tmp_path, monkeypatch)
    cfg = main.load_config(None)
    cfg.defaults['public_feeds_manifest'] = 'fixture'
    source = verify_ashby_candidate(CANDIDATE, lambda url: pages().get(url, (404, '')))
    monkeypatch.setattr(discovery, 'verify_ashby_candidate', lambda candidate: source)
    now = datetime.now(timezone.utc)
    lead = FeedLead('lead', 'fixture', 'https://example.com/feed', None, 'Example',
                    'Software Engineer', 'US', 'https://jobs.ashbyhq.com/example/job-1',
                    now, 'a' * 64)
    monkeypatch.setattr(main, 'collect_feeds', lambda *a, **k: ([lead], []))
    if discovery_source != 'feed':
        import src.startup_directory as directory
        monkeypatch.setattr(main, 'collect_feeds', lambda *a, **k: ([], []))
        if discovery_source == 'rocketlist':
            cfg.defaults['rocketlist_discovery'] = True

            def refresh(cache, http, now, persist):
                cache.update(boards=[dict(CANDIDATE, source_ids=['rocketlist'])],
                             attribution='RocketList', digest='test-release')
                persist()

            monkeypatch.setattr(directory, 'refresh_directory', refresh)
        else:
            cfg.defaults['startup_portfolio_discovery'] = True
            monkeypatch.setattr(directory, 'refresh_portfolios',
                                lambda *a: [dict(CANDIDATE, source_ids=['a16z-speedrun'])])
    class Adapter:
        complete = False
        def __init__(self, *a, **kw):
            self.fetch_errors = [] if self.complete else ['partial']
            self.complete_scan_evidence = self.complete
        def fetch(self):
            yield Job(id='Example::ashby::one', company='Example', title='Software Engineer',
                      location='United States', department=None, category=None,
                      url='https://jobs.ashbyhq.com/example/job-1', source_platform='ashby',
                      posted_at=now - timedelta(minutes=1), detected_at=now, raw_text='software',
                      role_type='unknown', priority='normal', matched_keywords=())
    monkeypatch.setitem(main.ADAPTER_REGISTRY, 'ashby', Adapter)
    gate = MagicMock()
    assert main.do_run(args, screening=gate) == 0
    first = json.loads(path.read_text())
    if discovery_source == 'rocketlist':
        assert first['auto_source_origins']['ashby:example'] == {'source': 'RocketList', 'digest': 'test-release'}
        assert first['rocketlist_directory']['next_candidate'] > now.timestamp()
    elif discovery_source == 'portfolio':
        assert first['auto_source_origins']['ashby:example'] == {'source': 'a16z-speedrun'}
        assert first['rocketlist_directory']['next_candidate'] > now.timestamp()
    assert 'ashby:example' in first['auto_source_pending']
    assert first.get('auto_sources', {}) == {}
    Adapter.complete = True
    assert main.do_run(args, screening=gate) == 0
    second = json.loads(path.read_text())
    assert 'ashby:example' not in second['auto_source_pending']
    assert second['auto_sources']['ashby:example']['name'] == 'Example'
    assert second['companies']['Example']['seen_jobs']['Example::ashby::one']['baseline_suppressed']
    assert all(call.args[0].company != 'Example' for call in sender.send_job_alert.call_args_list)


def test_legacy_scanner_does_not_activate_discovered_boards(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    from src.public_feeds import FeedLead
    from tests.test_delivery_uncertainty import setup_run
    import src.auto_discovery as discovery

    main, path, _, _, args = setup_run(tmp_path, monkeypatch)
    main.load_config(None).defaults['public_feeds_manifest'] = 'fixture'
    now = datetime.now(timezone.utc)
    lead = FeedLead('lead', 'fixture', 'https://example.com/feed', None, 'Example',
                    'Software Engineer', 'US', 'https://jobs.ashbyhq.com/example/job-1', now, 'a' * 64)
    monkeypatch.setattr(main, 'collect_feeds', lambda *a, **k: ([lead], []))
    verify = MagicMock()
    monkeypatch.setattr(discovery, 'verify_ashby_candidate', verify)
    assert main.do_run(args) == 0
    verify.assert_not_called()
    assert 'auto_sources' not in json.loads(path.read_text())


def test_lever_monitor_stays_silent_across_restart_without_snapshot_proof(tmp_path, monkeypatch):
    from datetime import timedelta
    from unittest.mock import MagicMock
    from src.models import Job
    from src.public_feeds import FeedLead
    from tests.test_delivery_uncertainty import setup_run
    import src.auto_discovery as discovery

    main, path, _, sender, args = setup_run(tmp_path, monkeypatch)
    main.load_config(None).defaults['public_feeds_manifest'] = 'fixture'
    data = lever_pages()
    source = discovery.verify_lever_candidate(LEVER, lambda url: data.get(url, (404, '')))
    verify = MagicMock(return_value=source)
    monkeypatch.setattr(discovery, 'verify_lever_candidate', verify)
    now = datetime.now(timezone.utc)
    lead = FeedLead('lead', 'fixture', 'https://example.com/feed', None, 'Example',
                    'Software Engineer', 'US', 'https://jobs.lever.co/example/job-1', now, 'a' * 64)
    monkeypatch.setattr(main, 'collect_feeds', lambda *a, **k: ([lead], []))
    class Adapter:
        complete_scan_evidence = False
        def __init__(self, *a, **kw): self.fetch_errors = []
        def fetch(self):
            yield Job(id='Example::lever::job-1', company='Example', title='Software Engineer',
                      location='United States', department=None, category=None,
                      url='https://jobs.lever.co/example/job-1', source_platform='lever',
                      posted_at=now - timedelta(minutes=1), detected_at=now, raw_text='software',
                      role_type='unknown', priority='normal', matched_keywords=())
    monkeypatch.setitem(main.ADAPTER_REGISTRY, 'lever', Adapter)
    gate = MagicMock()
    assert main.do_run(args, screening=gate) == 0
    assert main.do_run(args, screening=gate) == 0
    saved = json.loads(path.read_text())
    assert 'lever:example' in saved['auto_source_pending']
    assert 'lever:example' not in saved.get('auto_sources', {})
    assert saved['companies']['Example']['seen_jobs']['Example::lever::job-1']['baseline_suppressed']
    verify.assert_called_once()
    assert all(call.args[0].company != 'Example' for call in sender.send_job_alert.call_args_list)


def test_greenhouse_monitor_alerts_only_new_listing_once_after_silent_baseline(tmp_path, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from src.models import Job
    from src.public_feeds import FeedLead
    from tests.test_delivery_uncertainty import setup_run
    import src.auto_discovery as discovery

    main, path, _, sender, args = setup_run(tmp_path, monkeypatch)
    cfg = main.load_config(None)
    cfg.defaults['public_feeds_manifest'] = 'fixture'
    cfg.companies = []
    data = greenhouse_pages()
    source = discovery.verify_greenhouse_candidate(GREENHOUSE, lambda url: data.get(url, (404, '')))
    monkeypatch.setattr(discovery, 'verify_greenhouse_candidate', lambda candidate: source)
    monkeypatch.setattr(main, 'apply_screening_prefilter', lambda job, *args: (job, []))
    now = datetime.now(timezone.utc)
    lead = FeedLead('lead', 'fixture', 'https://example.com/feed', None, 'Example',
                    'Software Engineer', 'US', 'https://job-boards.greenhouse.io/example/jobs/1', now, 'a' * 64)
    monkeypatch.setattr(main, 'collect_feeds', lambda *a, **k: ([lead], []))
    class Adapter:
        complete_scan_evidence = True
        include_new = False
        def __init__(self, *a, **kw): self.fetch_errors = []
        def fetch(self):
            for ident in (['1', '2'] if self.include_new else ['1']):
                yield Job(id='Example::greenhouse::' + ident, company='Example', title='Software Engineer',
                          location='United States', department=None, category=None,
                          url='https://job-boards.greenhouse.io/example/jobs/' + ident,
                          source_platform='greenhouse', posted_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                          detected_at=datetime.now(timezone.utc), raw_text='software',
                          role_type='unknown', priority='normal', matched_keywords=(),
                          posted_at_kind='first_published', description_complete=True)
    monkeypatch.setitem(main.ADAPTER_REGISTRY, 'greenhouse', Adapter)
    gate = MagicMock()
    gate.evaluate.return_value = SimpleNamespace(route='alert', role_category='priority', profile_fit='strong')
    sender.send_job_alert.return_value = True
    assert main.do_run(args, screening=gate) == 0
    sender.send_job_alert.assert_not_called()
    assert 'greenhouse:example' in json.loads(path.read_text())['auto_sources']
    Adapter.include_new = True
    assert main.do_run(args, screening=gate) == 0
    assert main.do_run(args, screening=gate) == 0
    assert sender.send_job_alert.call_count == 1
    assert sender.send_job_alert.call_args.args[0].id == 'Example::greenhouse::2'


def test_api_refusal_pauses_dynamic_monitor_without_repeated_reads(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    import requests
    from tests.test_delivery_uncertainty import setup_run
    from src.auto_discovery import verify_greenhouse_candidate

    main, path, _, _, args = setup_run(tmp_path, monkeypatch)
    main.load_config(None).companies = []
    data = greenhouse_pages()
    source = verify_greenhouse_candidate(GREENHOUSE, lambda url: data.get(url, (404, '')))
    state = json.loads(path.read_text())
    state['auto_sources'] = {'greenhouse:example': source}
    state['auto_source_verified_at'] = {'greenhouse:example': datetime.now(timezone.utc).timestamp()}
    path.write_text(json.dumps(state))
    calls = []
    class Adapter:
        def __init__(self, *a, **kw): self.fetch_errors = []
        def fetch(self):
            calls.append('read')
            response = requests.Response(); response.status_code = 403
            raise requests.HTTPError(response=response)
    monkeypatch.setitem(main.ADAPTER_REGISTRY, 'greenhouse', Adapter)
    assert main.do_run(args, screening=MagicMock()) == 1
    assert main.do_run(args, screening=MagicMock()) == 1
    saved = json.loads(path.read_text())
    assert saved['auto_source_recheck_after']['greenhouse:example'] == 'blocked'
    assert calls == ['read']


@pytest.mark.parametrize("status", [404, 307])
def test_ashby_accepts_exact_board_link_on_official_homepage(status):
    data = pages()
    data['https://example.com/'] = data['https://example.com/careers']
    data['https://example.com/careers'] = (status, '')
    lookup = lambda url: data.get(url, (404, ''))
    assert verify_ashby_candidate(CANDIDATE, lookup)['config']['employer_careers_url'] == 'https://example.com/'
    data['https://example.com/'] = (200, '<a href="https://jobs.ashbyhq.com/other">Jobs</a>')
    assert verify_ashby_candidate(CANDIDATE, lookup) is None
