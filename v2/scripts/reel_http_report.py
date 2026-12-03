"""Summarize retained Reel HTTP events in the native runtime logs (read-only)."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
from uuid import UUID


def summarize(files, since, until):
    limits = defaultdict(Counter)
    posts = defaultdict(Counter)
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
                    if rec['event'] == 'post_sent' and op in ('start', 'upload', 'finish'):
                        posts[owner, request][op] += 1
                    elif rec['event'] == 'rate_limit' and type(rec.get('code')) is int and rec['code'] >= 0:
                        limits[owner][rec['code']] += 1
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    return {'rate_limits': dict(limits), 'posts': [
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
