"""Offline, operator-attested recovery of rate-limit blockers; never resolves delivery."""
import argparse
from datetime import datetime, timezone, timedelta
import json
import math
import os
import re

from src.storage import load_state, save_state
from src.http import PUBLIC_READ_COOLDOWN_SECONDS

_AUDITED_LISTING_HOSTS = frozenset({
    "api.ashbyhq.com", "api.lever.co", "api.smartrecruiters.com", "boards-api.greenhouse.io",
})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', required=True)
    parser.add_argument('--kind', required=True, choices=('discord', 'provider'))
    parser.add_argument('--host')
    parser.add_argument('--not-before', help='Verified future ISO timestamp with timezone')
    evidence = parser.add_mutually_exclusive_group(required=True)
    evidence.add_argument('--verified-deadline', action='store_true',
                          help='Attest the provider confirmed that requests at or after this time are permitted')
    evidence.add_argument('--bounded-listing-recovery', action='store_true',
                          help='Attest the audited host marker covers only permitted public listing reads')
    parser.add_argument('--no-active-writer', action='store_true', required=True,
                        help='Attest all other writers are stopped for the entire operation')
    args = parser.parse_args()
    try:
        now = datetime.now(timezone.utc)
        if args.bounded_listing_recovery:
            if args.kind != 'provider' or args.host not in _AUDITED_LISTING_HOSTS or args.not_before is not None:
                raise ValueError('bounded listing recovery requires one audited provider host and its built-in cooldown')
            deadline = now + timedelta(seconds=PUBLIC_READ_COOLDOWN_SECONDS)
        else:
            if not args.not_before:
                raise ValueError('verified-deadline requires not-before')
            deadline = datetime.fromisoformat(args.not_before)
            if deadline.tzinfo is None or deadline.utcoffset() is None or deadline <= now:
                raise ValueError('not-before must be a future, timezone-aware timestamp')
        if args.kind == 'provider' and (not args.host or not re.fullmatch(r'[a-z0-9.-]+', args.host)):
            raise ValueError('provider requires a lowercase hostname')
        if args.kind == 'discord' and args.host:
            raise ValueError('host is only valid for a provider')
        if not os.path.isfile(args.state):
            raise ValueError('state file must already exist')
        load_state(args.state, raise_on_corrupt=True, persist_migration=False)
        with open(args.state, encoding='utf-8') as source:
            state = json.load(source)
        if args.kind == 'discord':
            if 'discord_request_pending' not in state and state.get('discord_rate_limit_until') != 'unknown':
                raise ValueError('no unknown Discord blocker')
            previous = state.get('discord_rate_limit_until')
            state.pop('discord_request_pending', None)
            key, limits, name = 'discord_rate_limit_until', state, 'discord_rate_limit_until'
        else:
            pending = state.get('provider_requests_pending', {})
            limits = state.get('provider_rate_limit_until', {})
            if not isinstance(pending, dict) or not isinstance(limits, dict):
                raise ValueError('invalid provider safety state')
            if args.bounded_listing_recovery and (pending.get(args.host) is not True or args.host in limits):
                raise ValueError('audited marker changed or the host has a separate cooldown')
            if args.host not in pending and limits.get(args.host) != 'unknown':
                raise ValueError('no unknown provider blocker for host')
            pending.pop(args.host, None)
            if not pending:
                state.pop('provider_requests_pending', None)
            previous = limits.get(args.host)
            state['provider_rate_limit_until'] = limits
            key, name = 'provider_rate_limit_until', args.host
        value = deadline.timestamp()
        if isinstance(previous, (int, float)) and not isinstance(previous, bool) and math.isfinite(previous):
            value = max(value, previous)
        elif previous not in (None, 'unknown'):
            raise ValueError('invalid existing deadline')
        limits[name] = value
        save_state(state, args.state)
        print(f'{key} updated; delivery attempts and acknowledgements preserved.')
        return 0
    except (ValueError, OSError) as error:
        parser.exit(1, f'Reconciliation refused: {error}\n')


if __name__ == '__main__':
    raise SystemExit(main())
