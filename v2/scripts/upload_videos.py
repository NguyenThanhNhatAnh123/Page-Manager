"""Upload local videos with one account's MCP token. Never schedules a Reel."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import time
from urllib.parse import quote

import httpx


def upload_one(client, path):
    # Keep a single file open across busy responses. No retry on an ambiguous
    # transport failure: the server may have committed the video already.
    with path.open('rb') as stream:
        headers = {'Content-Type': 'application/octet-stream', 'X-Filename': quote(path.name),
                   'Content-Length': str(os.fstat(stream.fileno()).st_size)}
        for attempt in range(5):
            stream.seek(0)
            response = client.post('/api/reels/assets', headers=headers, content=stream)
            if response.status_code == 201:
                return {'asset_id': response.json()['asset']['id']}
            if response.status_code != 429 or response.json().get('code') != 'video_upload_busy':
                return {'status': response.status_code, 'check_library': True}
            delay = int(response.headers.get('retry-after', '5'))
            if attempt == 4 or delay > 120:
                return {'status': 429, 'retry_after': delay}
            time.sleep(max(delay, 5 * 2**attempt) + random.uniform(0, 1))


def upload_batch(client, paths):
    def send(path):
        try:
            return upload_one(client, path)
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
            return {'check_library': True}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(send, paths))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('files', type=Path, nargs='+')
    args = parser.parse_args()
    token = os.environ.get('PM_MCP_TOKEN')
    if not token:
        parser.error('Set PM_MCP_TOKEN for one account')
    with httpx.Client(base_url='https://eagleglobal2027.com', trust_env=False, timeout=120,
                      headers={'Authorization': 'Bearer ' + token}) as api:
        results = upload_batch(api, args.files)
    print(json.dumps(results))
    raise SystemExit(int(any('asset_id' not in row for row in results)))
