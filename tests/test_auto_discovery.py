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


def test_api_robots_forbidden_does_not_activate_source():
    data = pages()
    data['https://api.ashbyhq.com/robots.txt'] = (401, '')
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


def test_discovery_never_connects_to_a_private_resolved_address(monkeypatch):
    import socket
    from src.auto_discovery import get_public_page
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [(2, 1, 6, '', ('127.0.0.1', 443))])
    with pytest.raises(ValueError, match='nonpublic'):
        get_public_page('https://employer.example/careers')
    data = pages()
    data['https://jobs.ashbyhq.com/example'] = (200, data['https://jobs.ashbyhq.com/example'][1].replace('https://example.com', 'https://127.0.0.1'))
    assert verify_ashby_candidate(CANDIDATE, lambda url: data.get(url, (404, ''))) is None


def test_scanner_persists_pending_then_silently_registers_complete_source(tmp_path, monkeypatch):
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
