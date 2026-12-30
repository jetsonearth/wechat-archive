"""Read-side queries over the index. Returns plain dicts; the CLI formats them."""
import json
import re
from datetime import datetime, timedelta, timezone

from . import names

TZ = timezone(timedelta(hours=8))
CURSOR_RE = re.compile(r'^(.+)@(-?\d+),(\d+)$')


def to_ts(value, end=False):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    m = re.match(r'^(\d+)\s*(d|w|m)$', s)
    if m:
        n = int(m.group(1)) * {'d': 1, 'w': 7, 'm': 30}[m.group(2)]
        return int((datetime.now(TZ) - timedelta(days=n)).timestamp())
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        dt = datetime.strptime(s, '%Y-%m-%d')
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    if end and len(s) <= 10:
        dt += timedelta(days=1)
    return int(dt.timestamp())


def fmt_time(ts):
    return datetime.fromtimestamp(ts, TZ).strftime('%Y-%m-%d %H:%M') if ts else ''


def fmt_time_full(ts):
    return datetime.fromtimestamp(ts, TZ).strftime('%Y-%m-%d %H:%M:%S') if ts else ''


def _row(con, r, cache, members=None):
    sender = names.sender_name(con, r['sender_id'], r['chat_id'], cache, members) if r['sender_id'] else None
    qs = r['quote_sender']
    if qs and (qs in cache or (r['chat_id'] and members and (r['chat_id'], qs) in members)):
        qs = names.sender_name(con, qs, r['chat_id'], cache, members)
    return {'id': r['id'], 'time': fmt_time(r['ts']), 'ts': r['ts'], 'sort_seq': r['sort_seq'],
            'chat': names.name_of(con, r['chat_id'], cache) if r['chat_id'] else r['tbl'],
            'chat_id': r['chat_id'],
            'sender': 'Me' if r['from_self'] else sender,
            'from_self': bool(r['from_self']), 'kind': r['kind'], 'text': r['text'],
            'url': r['url'], 'file_name': r['file_name'], 'media': r['media'],
            'quote_sender': qs,
            'quote_text': r['quote_text'],
            'source_db': r['db'], 'local_id': r['local_id'], 'server_id': r['server_id']}


def _collect(con, where, params, limit, order_desc=True, newest_first_output=False):
    cache = names.display_map(con)
    members = names.member_display_map(con)
    direction = 'DESC' if order_desc else 'ASC'
    sql = ('SELECT * FROM messages WHERE %s ORDER BY ts %s, sort_seq %s, id %s LIMIT ?'
           % (where, direction, direction, direction))
    rows = con.execute(sql, (*params, limit)).fetchall()
    matched = con.execute('SELECT count(*) FROM messages WHERE %s' % where, params).fetchone()[0]
    out = [_row(con, r, cache, members) for r in rows]
    if order_desc and not newest_first_output:
        out.reverse()
    return {'matched': matched, 'returned': len(out), 'messages': out}


def _time_clause(since, until):
    clause, params = [], []
    if since:
        clause.append('ts >= ?')
        params.append(to_ts(since))
    if until:
        m = CURSOR_RE.match(str(until).strip()) if isinstance(until, str) else None
        if m:
            ts_val = to_ts(m.group(1), end=True)
            seq_val, id_val = int(m.group(2)), int(m.group(3))
            clause.append('ts <= ? AND (ts < ? OR (ts = ? AND (COALESCE(sort_seq, 0) < ? '
                          'OR (COALESCE(sort_seq, 0) = ? AND id < ?))))')
            params += [ts_val, ts_val, ts_val, seq_val, seq_val, id_val]
        else:
            clause.append('ts < ?')
            params.append(to_ts(until, end=True))
    return clause, params


def _kind_clause(kinds):
    clean = [k.strip() for k in (kinds or []) if k and k.strip()]
    if not clean:
        return [], []
    return ['kind IN (%s)' % ','.join('?' * len(clean))], clean


def _chat_ids_for_people(con, person):
    people = names.resolve_people(con, person, include_meta=True)
    friends = [p for p in people if p['kind'] != 'group']
    return people, [p['username'] for p in friends]


def _primary_people(people, query=None):
    """Pick the people a person-query most likely means, or [] if genuinely ambiguous.

    A single real contact (friend/wecom) wins over strangers and officials; an
    exact match wins over longer substring matches so "张伟" does not collide
    with "张伟明".
    """
    real = [p for p in people if p['kind'] in ('friend', 'wecom')]
    if len(real) == 1:
        return real
    if len(real) > 1:
        exact = [p for p in real if p.get('_exact')]
        return exact if len(exact) == 1 else real
    non_group = [p for p in people if p['kind'] != 'group']
    if len(non_group) == 1:
        return non_group
    if len(non_group) > 1:
        exact = [p for p in non_group if p.get('_exact')]
        return exact if len(exact) == 1 else []
    return []


def read_chat(con, chat_id, since=None, until=None, limit=200, kinds=None):
    clause = ['chat_id = ?']
    params = [chat_id]
    kc, kp = _kind_clause(kinds)
    clause += kc
    params += kp
    tc, tp = _time_clause(since, until)
    clause += tc
    params += tp
    return _collect(con, ' AND '.join(clause), params, limit)


def with_person(con, person, since=None, until=None, limit=200, include_groups=False, kinds=None):
    people, _ = _chat_ids_for_people(con, person)
    if not people:
        return {'error': 'no_match', 'query': person, 'matched': 0, 'returned': 0, 'messages': []}
    primary = _primary_people(people, person)
    if len(primary) > 1:
        return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in primary], 'query': person}
    if not primary:
        return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in people[:12]], 'query': person}
    ids = [p['username'] for p in primary]
    chat_ids = list(ids)
    if include_groups:
        ph = ','.join('?' * len(ids))
        rooms = {r[0] for r in con.execute('SELECT DISTINCT room FROM members WHERE username IN (%s)' % ph, ids)}
        rooms |= {r[0] for r in con.execute(
            "SELECT DISTINCT chat_id FROM messages WHERE sender_id IN (%s) AND chat_id LIKE '%%@chatroom'" % ph, ids)}
        chat_ids += sorted(r for r in rooms if r not in chat_ids)
    placeholders = ','.join('?' * len(chat_ids))
    clause = ['chat_id IN (%s)' % placeholders]
    params = list(chat_ids)
    kc, kp = _kind_clause(kinds)
    clause += kc
    params += kp
    tc, tp = _time_clause(since, until)
    clause += tc
    params += tp
    result = _collect(con, ' AND '.join(clause), params, limit)
    result['resolved'] = [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in primary]
    return result


def said_by(con, person, since='7d', until=None, limit=400, kinds=None):
    """What a person said across every chat (groups included), newest first."""
    people, _ = _chat_ids_for_people(con, person)
    if not people:
        return {'error': 'no_match', 'query': person, 'matched': 0, 'returned': 0, 'messages': []}
    primary = _primary_people(people, person)
    if len(primary) > 1:
        return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in primary], 'query': person}
    if not primary:
        if len(people) > 1:
            return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in people[:12]], 'query': person}
        primary = [people[0]]
    ids = [p['username'] for p in primary]
    placeholders = ','.join('?' * len(ids))
    clause = ['sender_id IN (%s)' % placeholders]
    params = list(ids)
    kc, kp = _kind_clause(kinds)
    clause += kc
    params += kp
    tc, tp = _time_clause(since, until)
    clause += tc
    params += tp
    result = _collect(con, ' AND '.join(clause), params, limit, newest_first_output=True)
    result['resolved'] = [{'name': p['name'], 'username': p['username']} for p in primary]
    return result


def _fts_terms(tokens):
    return ' AND '.join('"%s"' % t.replace('"', '""') for t in tokens)


def _like_escape(s):
    return s.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _match_clause(keyword):
    """Trigram FTS for tokens of 3+ chars; escaped LIKE for shorter tokens.

    Mixed queries (e.g. a 3-char word plus a 2-char word) still use the FTS5
    index for the long tokens and filter the candidates with LIKE.
    """
    tokens = [t for t in re.split(r'\s+', keyword.strip()) if t]
    if not tokens:
        return '1', []
    long_tokens = [t for t in tokens if len(t) >= 3]
    short_tokens = [t for t in tokens if len(t) < 3]
    clauses, params = [], []
    if long_tokens:
        clauses.append('messages.id IN (SELECT rowid FROM fts WHERE fts MATCH ?)')
        params.append(_fts_terms(long_tokens))
    for t in short_tokens:
        clauses.append("body LIKE ? ESCAPE '\\'")
        params.append('%' + _like_escape(t) + '%')
    return ' AND '.join(clauses), params


def search(con, keyword, person=None, chat_id=None, since=None, until=None, limit=100, kinds=None):
    match_sql, match_params = _match_clause(keyword)
    where = [match_sql]
    params = list(match_params)
    resolved = None
    if chat_id:
        where.append('chat_id = ?')
        params.append(chat_id)
    elif person:
        people, _ = _chat_ids_for_people(con, person)
        if not people:
            return {'error': 'no_match', 'query': person, 'matched': 0, 'returned': 0, 'messages': []}
        primary = _primary_people(people, person)
        if len(primary) > 1:
            return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in primary], 'query': person}
        if not primary:
            if len(people) == 1:
                primary = [people[0]]
            else:
                return {'ambiguous': [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in people[:12]], 'query': person}
        ids = [p['username'] for p in primary]
        ph = ','.join('?' * len(ids))
        if all(p['kind'] == 'group' for p in primary):
            where.append('chat_id IN (%s)' % ph)
            params += ids
        else:
            where.append('(chat_id IN (%s) OR sender_id IN (%s))' % (ph, ph))
            params += ids + ids
        resolved = [{'name': p['name'], 'username': p['username'], 'kind': p['kind']} for p in primary]
    kc, kp = _kind_clause(kinds)
    where += kc
    params += kp
    tc, tp = _time_clause(since, until)
    where += tc
    params += tp
    result = _collect(con, ' AND '.join(where), params, limit, newest_first_output=True)
    if resolved is not None:
        result['resolved'] = resolved
    return result


def inbox(con, since=None, until=None, limit=200, kinds=None):
    """Things you sent to yourself (filehelper + self-chat): links, notes, media."""
    self_id = con.execute("SELECT value FROM meta WHERE key='self_id'").fetchone()
    self_id = self_id[0] if self_id else None
    chats = ['filehelper']
    if self_id:
        chats.append(self_id)
    where = ['chat_id IN (%s)' % ','.join('?' * len(chats))]
    params = list(chats)
    kc, kp = _kind_clause(kinds)
    where += kc
    params += kp
    tc, tp = _time_clause(since, until)
    where += tc
    params += tp
    return _collect(con, ' AND '.join(where), params, limit, newest_first_output=True)


def list_chats(con, kind=None, query=None, limit=60):
    clause, params = ['msg_count > 0'], []
    sql = ("SELECT chats.chat_id, is_group, msg_count, first_ts, last_ts, unread, biz, "
           "COALESCE(NULLIF(c.remark,''), NULLIF(c.nick,''), chats.chat_id) AS name, c.kind AS ckind "
           "FROM chats LEFT JOIN contacts c ON c.username = chats.chat_id")
    if kind == 'group':
        clause.append('is_group = 1')
    elif kind == 'friend':
        clause.append("is_group = 0 AND c.kind = 'friend'")
    if query:
        clause.append("(lower(c.remark) LIKE ? OR lower(c.nick) LIKE ?)")
        q = '%' + query.lower() + '%'
        params += [q, q]
    sql += ' WHERE ' + ' AND '.join(clause) + ' ORDER BY last_ts DESC LIMIT ?'
    params.append(limit)
    rows = con.execute(sql, params).fetchall()
    return [{'name': r['name'], 'chat_id': r['chat_id'], 'is_group': bool(r['is_group']),
             'kind': r['ckind'], 'messages': r['msg_count'], 'unread': r['unread'],
             'first': fmt_time(r['first_ts']), 'last': fmt_time(r['last_ts'])} for r in rows]


def stats(con):
    row = con.execute('SELECT count(*) n, min(ts) a, max(ts) b FROM messages').fetchone()
    chats = con.execute('SELECT count(*) FROM chats WHERE msg_count > 0').fetchone()[0]
    contacts = con.execute('SELECT count(*) FROM contacts').fetchone()[0]
    last_sync = con.execute("SELECT value FROM meta WHERE key='last_sync'").fetchone()
    return {'messages': row['n'], 'chats': chats, 'contacts': contacts,
            'first': fmt_time(row['a']), 'last': fmt_time(row['b']),
            'last_sync': fmt_time(int(last_sync[0])) if last_sync else None}
