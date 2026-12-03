"""Read Meta once per selected request. Use --apply to record verified publications locally."""
import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from uuid import UUID

from cryptography.fernet import InvalidToken
from dotenv import dotenv_values
import psycopg
from psycopg import sql
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / 'meta-page-manager/backend'))
from page_manager.graph import GraphError
from page_manager.reel_graph import ReelGraphClient
from worker.workspace_secrets import SecretBox


# Recheck the same active Page binding when committing the result of the GET.
BINDING = sql.SQL("""
    c.id=j.connection_id AND cp.connection_id=c.id AND cp.page_id=j.page_id
    AND c.connected=1 AND cp.active=1 AND c.token_revision=j.token_revision
    AND cp.token_revision=c.token_revision AND c.encrypted_token IS NOT NULL
    AND NOT (c.token_type='user' AND nullif(c.business_id,'') IS NOT NULL
             AND c.business_scope_revision IS DISTINCT FROM c.token_revision)
""")
ELIGIBLE = sql.SQL("""
    j.request_id=%(req)s AND j.archived_at IS NULL AND j.status='needs_review'
    AND j.video_id IS NOT NULL AND j.checkpoint::jsonb @> '{"finish_ack":true}'
    AND NOT (j.checkpoint::jsonb @> '{"cancel_requested":true}')
""")


def completed_at(value, now):
    # Use Meta's actual publication time when available, including catch-up Reels.
    try:
        if type(value) in (int, float) or (isinstance(value, str) and value.isdigit()):
            date = datetime.fromtimestamp(float(value), timezone.utc)
        else:
            date = datetime.fromisoformat(value)
        if date.tzinfo and date <= now:
            return date.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return now.isoformat()


async def reconcile(db, workspace, request_id, graph, box, *, apply=False):
    ns = sql.Identifier('w_' + UUID(str(workspace)).hex)
    params = {'req': str(UUID(str(request_id)))}
    query = sql.SQL("""
        SELECT j.id,j.video_id,j.page_id,j.connection_id,j.token_revision,j.checkpoint,j.updated_at,
               coalesce(cp.encrypted_page_token,
                        CASE WHEN c.token_type='page' THEN c.encrypted_token END) AS credential
        FROM {ns}.reel_jobs j, {ns}.connections c, {ns}.connection_pages cp
        WHERE {eligible} AND {binding}
    """).format(ns=ns, eligible=ELIGIBLE, binding=BINDING)
    row = db.execute(query, params).fetchone()
    if not row or not row['credential']:
        return 'ineligible_or_source_unavailable'
    try:
        token = box.decrypt(row['credential'])
    except (TypeError, ValueError, InvalidToken):
        return 'source_unavailable'
    try:
        proof = await graph.reel_status(token, row['page_id'], row['video_id'])
    except GraphError:
        return 'unconfirmed'
    if not (proof['video_id'] == row['video_id'] and proof['explicitly_published']
            and proof['published'] and proof['owner_matches'] and not proof['failed']
            and proof['provider_permalink'] and proof['published_url']):
        return 'unconfirmed'
    if not apply:
        return 'verified'
    now = datetime.now(timezone.utc)
    params.update({key: row[key] for key in ('id','page_id','video_id','connection_id','token_revision','checkpoint','updated_at')})
    params.update(url=proof['published_url'], finished=completed_at(proof.get('publish_time'), now), now=now.isoformat())
    update = sql.SQL("""
        UPDATE {ns}.reel_jobs j SET status='completed',step='completed',
          message='Meta xác nhận Reel đã xuất bản trên đúng Page.',
          published_url=%(url)s,finished_at=%(finished)s,updated_at=%(now)s
        FROM {ns}.connections c, {ns}.connection_pages cp
        WHERE {eligible} AND {binding} AND j.id=%(id)s AND j.video_id=%(video_id)s
          AND j.page_id=%(page_id)s AND j.connection_id=%(connection_id)s
          AND j.token_revision=%(token_revision)s AND j.checkpoint=%(checkpoint)s
          AND j.updated_at=%(updated_at)s
    """).format(ns=ns, eligible=ELIGIBLE, binding=BINDING)
    return 'completed' if db.execute(update, params).rowcount == 1 else 'changed_during_read'


async def main(args):
    config = dotenv_values(args.config)
    box = SecretBox(str(args.workspace), config['PM_ENCRYPTION_KEY'])
    options = '-c statement_timeout=10000' + ('' if args.apply else ' -c default_transaction_read_only=on')
    with psycopg.connect(config['DATABASE_URL'], autocommit=True, row_factory=dict_row, options=options,
                         connect_timeout=5) as db:
        async with ReelGraphClient(config.get('PM_GRAPH_VERSION','v26.0')) as graph:
            for request_id in dict.fromkeys(args.request_id):
                result = await reconcile(db, args.workspace, request_id, graph, box, apply=args.apply)
                print(json.dumps({'workspace': str(args.workspace), 'request_id': str(request_id), 'result': result}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--workspace', required=True, type=UUID)
    parser.add_argument('--request-id', required=True, action='append', type=UUID)
    parser.add_argument('--apply', action='store_true')
    try:
        asyncio.run(main(parser.parse_args()))
    except Exception as error:
        raise SystemExit('Reconciliation failed: '+type(error).__name__) from None
