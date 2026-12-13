"""Server-enforced idle and absolute session limits; never log session secrets."""
import logging
import time
from fastapi import HTTPException

IDLE_TTL = 7 * 86400
ABSOLUTE_TTL = 30 * 86400
RENEW_INTERVAL = 300
LOG = logging.getLogger('petrmath.auth')


def ensure_sqlite(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS session_activity (
        token_hash TEXT PRIMARY KEY REFERENCES sessions(token_hash) ON DELETE CASCADE,
        created_at INTEGER NOT NULL, last_activity_at INTEGER NOT NULL,
        absolute_expires_at INTEGER NOT NULL)''')


def denied(reason):
    LOG.info('session_denied reason=%s', reason)
    raise HTTPException(401, 'Сессия завершена. Подтвердите вход.',
                        headers={'X-Session-Reason': reason, 'Cache-Control': 'no-store'})


def read(cursor, p, token_hash):
    cursor.execute(f'''SELECT s.user_id,s.expires_at,a.created_at,a.last_activity_at,a.absolute_expires_at
        FROM sessions s LEFT JOIN session_activity a ON a.token_hash=s.token_hash
        WHERE s.token_hash={p}''', (token_hash,))
    row = cursor.fetchone()
    if not row:
        denied('revoked_or_unknown')
    result = dict(row)
    # Old sessions retain their original login date; migration never extends expired access.
    if result['created_at'] is None:
        result.update(created_at=result['expires_at']-IDLE_TTL,
                      last_activity_at=result['expires_at']-IDLE_TTL,
                      absolute_expires_at=result['expires_at']-IDLE_TTL+ABSOLUTE_TTL)
    now = int(time.time())
    if result['absolute_expires_at'] <= now:
        denied('absolute_expired')
    if result['expires_at'] <= now:
        denied('idle_expired')
    return result


def create(cursor, p, token_hash, now):
    cursor.execute(f'''INSERT INTO session_activity
        (token_hash,created_at,last_activity_at,absolute_expires_at) VALUES ({p},{p},{p},{p})''',
        (token_hash, now, now, now+ABSOLUTE_TTL))


def renew(cursor, p, token_hash, active):
    state = read(cursor, p, token_hash)
    now = int(time.time())
    changed = False
    if active and now-state['last_activity_at'] >= RENEW_INTERVAL:
        cursor.execute(f'SELECT token_hash FROM session_activity WHERE token_hash={p}', (token_hash,))
        if not cursor.fetchone():
            prefix = 'INSERT OR IGNORE' if p == '?' else 'INSERT IGNORE'
            cursor.execute(f'''{prefix} INTO session_activity
                (token_hash,created_at,last_activity_at,absolute_expires_at) VALUES ({p},{p},{p},{p})''',
                (token_hash,state['created_at'],state['last_activity_at'],state['absolute_expires_at']))
        expiry = min(now+IDLE_TTL,state['absolute_expires_at'])
        cursor.execute(f'UPDATE sessions SET expires_at={p} WHERE token_hash={p} AND expires_at>{p}',
                       (expiry,token_hash,now))
        if cursor.rowcount:
            cursor.execute(f'UPDATE session_activity SET last_activity_at={p} WHERE token_hash={p}', (now,token_hash))
            state.update(expires_at=expiry,last_activity_at=now)
            changed = True
    return state, changed
