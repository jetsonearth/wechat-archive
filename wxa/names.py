"""Resolve people the way a person refers to them, and display names back.

A query like "alex" or "张伟" is matched against remark (the name you
gave them), nickname, alias, pinyin and initials, across private chats and
group members. Ambiguity is returned, not guessed.
"""

DISPLAY = ('SELECT username, kind, '
           "COALESCE(NULLIF(remark,''), NULLIF(nick,''), NULLIF(alias,''), username) AS name, "
           'remark, nick, alias FROM contacts')


def display_map(con):
    return {r['username']: r for r in con.execute(DISPLAY)}


def member_display_map(con):
    return {(r['room'], r['username']): r['display']
            for r in con.execute("SELECT room, username, display FROM members WHERE display IS NOT NULL AND display != ''")}


def name_of(con, username, cache=None):
    if username is None:
        return None
    if cache is not None and username in cache:
        return cache[username]['name']
    row = con.execute(DISPLAY + ' WHERE username=?', (username,)).fetchone()
    return row['name'] if row else username


def sender_name(con, username, chat_id=None, cache=None, members=None):
    if username is None:
        return None
    row = cache.get(username) if cache is not None else con.execute(DISPLAY + ' WHERE username=?', (username,)).fetchone()
    if row and row['remark']:
        return row['remark']
    if chat_id and members and (chat_id, username) in members:
        return members[(chat_id, username)]
    return row['name'] if row else username


def resolve_people(con, query, include_meta=False):
    """Return list of {username, name, kind, why} matching a person query."""
    q = query.strip()
    ql = q.lower()
    like = '%' + ql + '%'
    rows = con.execute(
        DISPLAY + ' WHERE lower(remark) LIKE ? OR lower(nick) LIKE ? OR lower(alias) LIKE ? '
        'OR lower(remark_pinyin) LIKE ? OR lower(pinyin) LIKE ? '
        'OR lower(remark_initials) LIKE ? OR lower(initials) LIKE ? OR username=?',
        (like, like, like, like, like, like, like, q)).fetchall()
    by_user = {}
    for r in rows:
        why = []
        if r['remark'] and ql in r['remark'].lower():
            why.append('remark')
        if r['nick'] and ql in r['nick'].lower():
            why.append('nickname')
        if r['alias'] and ql in r['alias'].lower():
            why.append('alias')
        exact = (r['username'] == q or
                 any((r[f] or '').lower() == ql for f in ('remark', 'nick', 'alias', 'name')))
        by_user[r['username']] = {
            'username': r['username'], 'name': r['name'], 'kind': r['kind'],
            'why': why or ['pinyin'], '_exact': exact,
        }
    mem_rows = con.execute(
        "SELECT DISTINCT m.username, m.display, c.kind, "
        "COALESCE(NULLIF(c.remark,''), NULLIF(c.nick,''), NULLIF(c.alias,''), m.display, m.username) AS name "
        "FROM members m LEFT JOIN contacts c ON c.username = m.username "
        "WHERE m.display IS NOT NULL AND m.display != '' AND lower(m.display) LIKE ?",
        (like,)).fetchall()
    for m in mem_rows:
        u, disp = m['username'], m['display']
        is_exact_disp = disp.lower() == ql
        if u in by_user:
            if 'group_nickname' not in by_user[u]['why']:
                by_user[u]['why'].append('group_nickname')
            if is_exact_disp:
                by_user[u]['_exact'] = True
        else:
            by_user[u] = {
                'username': u,
                'name': m['name'],
                'kind': m['kind'] or 'stranger',
                'why': ['group_nickname'],
                '_exact': is_exact_disp,
            }
    out = list(by_user.values())
    # exact match first, then remark/nick substring, then friends before strangers/groups
    order = {'friend': 0, 'wecom': 1, 'group': 2, 'official': 3, 'stranger': 4, 'system': 5}
    out.sort(key=lambda m: (0 if m['_exact'] else 1,
                            0 if ql in (m['name'] or '').lower() else 1,
                            order.get(m['kind'], 9)))
    if not include_meta:
        for m in out:
            m.pop('_exact', None)
    return out


def resolve_groups(con, query):
    q = '%' + query.strip().lower() + '%'
    rows = con.execute(
        "SELECT chat_id, COALESCE(NULLIF(c.remark,''), NULLIF(c.nick,'')) AS name FROM chats "
        "LEFT JOIN contacts c ON c.username = chats.chat_id "
        "WHERE is_group=1 AND (lower(c.nick) LIKE ? OR lower(c.remark) LIKE ?)", (q, q)).fetchall()
    return [{'chat_id': r['chat_id'], 'name': r['name'] or r['chat_id']} for r in rows]
