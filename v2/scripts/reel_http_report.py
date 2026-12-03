"""Summarize retained Reel HTTP events in the native runtime logs (read-only)."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
from statistics import median
from pathlib import Path
from uuid import UUID


POST_PHASES = ('start', 'upload', 'finish')


def distribution(samples):
    if not samples:
        return {'samples': 0, 'median_ms': None, 'p90_ms': None}
    samples = sorted(samples)
    # Use nearest rank for p90, including small cohorts.
    return {'samples': len(samples), 'median_ms': round(median(samples), 3),
            'p90_ms': samples[math.ceil(0.9 * len(samples)) - 1]}


def summarize(files, since, until):
    limits = defaultdict(Counter)
    posts = defaultdict(Counter)
    timings = defaultdict(lambda: defaultdict(list))
    request_waits = defaultdict(float)
    for file in files:
        with file.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                marker = 'reel_http '
                if marker not in line:
                    continue
                try:
                    rec = json.loads(line.split(marker, 1)[1])
                    stamp = datetime.fromisoformat(rec['utc'])
                    if not since <= stamp < until:
                        continue
                    owner = str(UUID(rec['workspace']))
                    request = str(UUID(rec['request_id']))
                    op = rec['operation']
                    if rec['event'] == 'post_sent' and op in POST_PHASES:
                        posts[owner, request][op] += 1
                    elif rec['event'] == 'rate_limit' and type(rec.get('code')) is int and rec['code'] >= 0:
                        limits[owner][rec['code']] += 1
                    else:
                        tier = rec.get('publish_slots')
                        ms = rec.get('milliseconds')
                        if type(tier) is not int or not 1 <= tier <= 20:
                            continue
                        if type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0:
                            continue
                        if rec['event'] == 'post_response' and op in POST_PHASES:
                            timings[tier][op].append(ms)
                        elif rec['event'] == 'send_wait' and op == 'acquire':
                            request_waits[tier, owner, request] += ms
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    # A split job may acquire twice. Sum its observed waits in the selected window and tier.
    for (tier, owner, request), total in request_waits.items():
        timings[tier]['send_wait'].append(total)
    by_tier = {tier: {phase: distribution(values[phase]) for phase in ('send_wait', *POST_PHASES)}
               for tier, values in sorted(timings.items())}
    return {'timings_by_publish_slots': by_tier, 'rate_limits': dict(limits), 'posts': [
        {'workspace': owner, 'request_id': request, 'counts': dict(counts),
         'repeated_phase': any(n > 1 for n in counts.values())}
        for (owner, request), counts in sorted(posts.items())]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log-dir', type=Path, required=True)
    parser.add_argument('--since', type=datetime.fromisoformat, required=True)
    parser.add_argument('--until', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    if not args.since.tzinfo or not args.until.tzinfo or args.since >= args.until:
        parser.error('Use a positive interval and explicit UTC offsets')
    files = [f for f in args.log_dir.glob('runtime.log*') if f.name == 'runtime.log' or
             (f.name.startswith('runtime.log.') and f.suffix[1:].isdigit())]
    if not files:
        parser.error('No native runtime logs found')
    print(json.dumps(summarize(files, args.since, args.until)))
