"""Offline, operator-attested recovery of rate-limit blockers; never resolves delivery."""
import argparse
from datetime import datetime, timezone
import json
import math
import os
import re

from src.storage import load_state, save_state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', required=True)
    parser.add_argument('--kind', required=True, choices=('discord', 'provider'))
    parser.add_argument('--host')
    parser.add_argument('--not-before', required=True, help='Verified future ISO timestamp with timezone')
    parser.add_argument('--verified-deadline', action='store_true', required=True,
                        help='Attest the provider confirmed that requests at or after this time are permitted')
    parser.add_argument('--no-active-writer', action='store_true', required=True,
                        help='Attest all other writers are stopped for the entire operation')
    args = parser.parse_args()
    try:
        deadline = datetime.fromisoformat(args.not_before)
        if deadline.tzinfo is None or deadline.utcoffset() is None or deadline <= datetime.now(timezone.utc):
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
