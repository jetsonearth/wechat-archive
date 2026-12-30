"""End-to-end: sync a synthetic account into the index and query it.

No encryption and no real data — a fake account yields rows shaped like
WeChat's, so the index, decode and query layers are exercised together.
"""
import hashlib
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wxa import index, query


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


NOW = int(time.time())
SELF = 'wxid_self'
FRIEND = 'wxid_friend_c'   # "Alex"
ROOM = '12345@chatroom'


class Conn:
    """Mimics wxa.sqlcipher.Connection.iterate/execute/tables for a table dict."""
    def __init__(self, tables):
        self._t = tables

    def tables(self):
        return list(self._t)

    def iterate(self, sql, params=()):
        return iter(self._run(sql))

    def execute(self, sql, params=()):
        return self._run(sql)

    def _run(self, sql):
        if 'Name2Id' in sql:
            return [{'rowid': 1, 'user_name': SELF}, {'rowid': 2, 'user_name': FRIEND}]
        for name, rows in self._t.items():
            if '"%s"' % name in sql:
                return rows
        return []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def msg(local_id, sender_rowid, ts, body, local_type=1, packed=None):
    return {'local_id': local_id, 'server_id': 1000 + local_id, 'local_type': local_type,
            'sort_seq': ts, 'real_sender_id': sender_rowid, 'create_time': ts,
            'message_content': body, 'packed_info_data': packed}


class FakeAccount:
    self_id = SELF

    def __init__(self, root, extra=None):
        self.root = Path(root)
        self.base = self.root.parent
        tbl = 'Msg_' + md5(FRIEND)
        room_tbl = 'Msg_' + md5(ROOM)
        self._dbs = {
            'message/message_0.db': {
                tbl: [
                    msg(1, 2, NOW - 400, '方案我看了'),
                    msg(2, 1, NOW - 390, '好的谢谢'),
                    msg(3, 2, NOW - 100, '明天到深圳'),
                ] + (extra or []),
                room_tbl: [
                    msg(10, 2, NOW - 50, 'wxid_friend_c:\nUnitree just shipped the robots'),
                ],
            },
        }

    class _Keys:
        def coverage(self, root):
            return ['message/message_0.db'], []
    keys = _Keys()

    def message_dbs(self):
        return [self.root / 'message/message_0.db']

    def open(self, rel):
        return Conn(self._dbs[rel])

    def contacts(self):
        contacts = [
            {'username': SELF, 'local_type': 1, 'kind': 'friend', 'alias': '', 'remark': 'Me',
             'nick_name': 'Sam', 'quan_pin': '', 'pin_yin_initial': '', 'remark_quan_pin': '',
             'remark_pin_yin_initial': '', 'description': '', 'delete_flag': 0, 'table': 'contact'},
            {'username': FRIEND, 'local_type': 1, 'kind': 'friend', 'alias': '', 'remark': 'Alex',
             'nick_name': 'Alex Y', 'quan_pin': 'alex', 'pin_yin_initial': 'c',
             'remark_quan_pin': 'alex', 'remark_pin_yin_initial': 'c', 'description': '',
             'delete_flag': 0, 'table': 'contact'},
        ]
        rooms = [{'room': ROOM, 'owner': SELF, 'members': [(FRIEND, 'Alex')]}]
        return contacts, rooms

    def sessions(self):
        return []

    @staticmethod
    def signature(path):
        return str(time.time())


def build():
    tmp = tempfile.mkdtemp(prefix='wx-test-')
    root = Path(tmp) / 'db_storage'
    (root / 'message').mkdir(parents=True)
    con = index.connect(Path(tmp) / 'index.db')
    acct = FakeAccount(root)
    index.Syncer(con, acct).run(force=True)
    return con, acct, tmp


def test_message_count():
    con, _, _ = build()
    assert query.stats(con)['messages'] == 4


def test_with_person_resolves_by_remark():
    con, _, _ = build()
    res = query.with_person(con, 'alex', since=None, limit=50)
    assert 'ambiguous' not in res and res['matched'] == 3
    assert res['messages'][0]['sender'] in ('Alex', 'Me')


def test_said_includes_group_with_prefix_sender():
    con, _, _ = build()
    res = query.said_by(con, 'alex', since=None, limit=50)
    texts = [m['text'] for m in res['messages']]
    assert any('Unitree' in t for t in texts)  # said in the group, attributed via prefix


def test_search_trigram():
    con, _, _ = build()
    res = query.search(con, '深圳', since=None, limit=10)
    assert res['matched'] == 1 and '深圳' in res['messages'][0]['text']


def test_incremental_only_new_rows():
    con, acct, tmp = build()
    before = query.stats(con)['messages']
    # add one new message and re-sync without force
    tbl = 'Msg_' + md5(FRIEND)
    acct._dbs['message/message_0.db'][tbl].append(msg(4, 1, NOW - 10, '收到'))
    index.Syncer(con, acct).run(force=False)
    assert query.stats(con)['messages'] == before + 1


def test_who():
    con, _, _ = build()
    from wxa import names
    people = names.resolve_people(con, 'alex')
    assert people and people[0]['name'] == 'Alex'


def test_lean_json_output():
    import io, json, contextlib
    from wxa import cli
    con, _, _ = build()
    res = query.with_person(con, 'alex', since=None, limit=2)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.dump_json(res)
    out = json.loads(buf.getvalue())
    assert out['returned'] == 2 and 'more' in out and '--until' in out['more']
    assert out['chat_ids'] == {'Alex': FRIEND}
    for m in out['messages']:
        assert set(m) <= {'time', 'chat', 'sender', 'kind', 'text', 'quote_sender', 'quote_text', 'url', 'file_name'}
        assert 'server_id' not in m and 'local_id' not in m
    assert cli.clip('x' * 500).startswith('x' * 400) and '+100 chars' in cli.clip('x' * 500)


def test_name2id_resolves_missing_chat_and_v1_upgrade():
    con, acct, tmp = build()
    unlisted = '99999@chatroom'
    utbl = 'Msg_' + md5(unlisted)
    acct._dbs['message/message_0.db'][utbl] = [
        msg(20, 2, NOW - 40, 'wxid_friend_c:\n未入通讯录群的消息'),
    ]
    # Add unlisted room to Name2Id only (not contacts or members)
    orig_open = acct.open
    class ConnWithUnlisted(Conn):
        def _run(self, sql):
            if 'Name2Id' in sql:
                return [{'rowid': 1, 'user_name': SELF},
                        {'rowid': 2, 'user_name': FRIEND},
                        {'rowid': 3, 'user_name': unlisted}]
            return super()._run(sql)
    acct.open = lambda rel: ConnWithUnlisted(acct._dbs[rel])
    index.Syncer(con, acct).run(force=False)
    row = con.execute('SELECT chat_id, text FROM messages WHERE tbl=?', (utbl,)).fetchone()
    assert row['chat_id'] == unlisted and row['text'] == '未入通讯录群的消息'

    # Simulate pre-v2 index row with chat_id IS NULL and unstripped prefix
    with con:
        con.execute("UPDATE messages SET chat_id=NULL, text='wxid_friend_c:\n未入通讯录群的消息' WHERE tbl=?", (utbl,))
        con.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    # Keep file signature unchanged to prove upgrade still repairs null chat_id rows
    acct.signature = lambda path: 'fixed-sig'
    with con:
        con.execute("INSERT OR REPLACE INTO sync_files VALUES('message/message_0.db', 'fixed-sig')")
        con.execute("INSERT OR REPLACE INTO sync_files VALUES('contact/contact.db', 'fixed-sig')")
        con.execute("INSERT OR REPLACE INTO sync_files VALUES('session/session.db', 'fixed-sig')")
    index.Syncer(con, acct).run(force=False)
    repaired = con.execute('SELECT chat_id, text FROM messages WHERE tbl=?', (utbl,)).fetchone()
    assert repaired['chat_id'] == unlisted and repaired['text'] == '未入通讯录群的消息'
    assert index.meta(con, 'schema_version') == str(index.SCHEMA_VERSION)
    acct.open = orig_open


def test_multi_shard_recount_sums_all_dbs():
    con, acct, tmp = build()
    tbl = 'Msg_' + md5(FRIEND)
    acct._dbs['message/message_1.db'] = {
        tbl: [
            msg(101, 2, NOW - 20, '分库第二条之一'),
            msg(102, 1, NOW - 15, '分库第二条之二'),
        ],
    }
    acct.message_dbs = lambda: [acct.root / 'message/message_0.db', acct.root / 'message/message_1.db']
    index.Syncer(con, acct).run(force=False)
    cnt = con.execute('SELECT msg_count FROM chats WHERE chat_id=?', (FRIEND,)).fetchone()[0]
    assert cnt == 5, f'expected 5 across two shards, got {cnt}'


def test_exact_cursor_pagination_no_drops():
    import re
    from wxa import cli
    con, acct, tmp = build()
    tbl = 'Msg_' + md5(FRIEND)
    # 6 messages in the same minute, including identical seconds and identical sort_seq
    base = (NOW // 60) * 60 + 10
    burst = [
        {'local_id': 50, 'server_id': 5050, 'local_type': 1, 'sort_seq': base * 1000 + 1, 'real_sender_id': 2, 'create_time': base, 'message_content': 'burst-1', 'packed_info_data': None},
        {'local_id': 51, 'server_id': 5051, 'local_type': 1, 'sort_seq': base * 1000 + 2, 'real_sender_id': 2, 'create_time': base, 'message_content': 'burst-2', 'packed_info_data': None},
        {'local_id': 52, 'server_id': 5052, 'local_type': 1, 'sort_seq': base * 1000 + 2, 'real_sender_id': 2, 'create_time': base, 'message_content': 'burst-3', 'packed_info_data': None},
        {'local_id': 53, 'server_id': 5053, 'local_type': 1, 'sort_seq': (base + 5) * 1000, 'real_sender_id': 2, 'create_time': base + 5, 'message_content': 'burst-4', 'packed_info_data': None},
        {'local_id': 54, 'server_id': 5054, 'local_type': 1, 'sort_seq': (base + 10) * 1000, 'real_sender_id': 2, 'create_time': base + 10, 'message_content': 'burst-5', 'packed_info_data': None},
        {'local_id': 55, 'server_id': 5055, 'local_type': 1, 'sort_seq': (base + 20) * 1000, 'real_sender_id': 2, 'create_time': base + 20, 'message_content': 'burst-6', 'packed_info_data': None},
    ]
    acct._dbs['message/message_0.db'][tbl].extend(burst)
    index.Syncer(con, acct).run(force=False)

    seen_ids = []
    until = None
    for _ in range(10):
        res = query.read_chat(con, FRIEND, until=until, limit=2)
        seen_ids.extend(m['id'] for m in res['messages'])
        hint = cli.paging_hint(res)
        if not hint:
            break
        m = re.search(r'--until "([^"]+)"', hint)
        assert m, hint
        until = m.group(1)
    expected_total = con.execute('SELECT COUNT(*) FROM messages WHERE chat_id=?', (FRIEND,)).fetchone()[0]
    assert len(seen_ids) == expected_total and len(set(seen_ids)) == expected_total


def test_with_groups_and_kind_filters():
    con, acct, tmp = build()
    tbl = 'Msg_' + md5(FRIEND)
    file_xml = '<msg><appmsg><type>6</type><title>report.pdf</title><appattach><totallen>1024</totallen></appattach></appmsg></msg>'
    acct._dbs['message/message_0.db'][tbl].append(msg(30, 2, NOW - 30, file_xml, local_type=49))
    index.Syncer(con, acct).run(force=False)

    dm_only = query.with_person(con, 'alex', include_groups=False, limit=50)
    with_grps = query.with_person(con, 'alex', include_groups=True, limit=50)
    assert dm_only['matched'] == 4 and with_grps['matched'] == 5
    assert any(m['chat_id'] == ROOM for m in with_grps['messages'])

    for fn in (
        lambda: query.with_person(con, 'alex', include_groups=True, kinds=['file'], limit=50),
        lambda: query.said_by(con, 'alex', since=None, kinds=['file'], limit=50),
        lambda: query.read_chat(con, FRIEND, kinds=['file'], limit=50),
    ):
        r = fn()
        assert r['matched'] == 1 and all(m['kind'] == 'file' for m in r['messages'])


def test_search_person_like_escape_and_mixed_fts():
    con, acct, tmp = build()
    tbl = 'Msg_' + md5(FRIEND)
    acct._dbs['message/message_0.db'][tbl].extend([
        msg(40, 2, NOW - 25, '折扣 5% 今天有效'),
        msg(41, 2, NOW - 24, '总共 500 块'),
        msg(42, 2, NOW - 23, 'Unitree 项目进展顺利'),
    ])
    index.Syncer(con, acct).run(force=False)

    # Unmatched --person returns error instead of all chats
    missing = query.search(con, '深圳', person='__nobody__', limit=10)
    assert missing.get('error') == 'no_match' and missing['matched'] == 0

    # --person finds group messages sent by that person too
    in_group = query.search(con, 'Unitree', person='alex', limit=10)
    assert in_group['matched'] == 2 and any(m['chat_id'] == ROOM for m in in_group['messages'])

    # Escaped LIKE matches literal 5% without matching 500
    pct = query.search(con, '5%', limit=10)
    assert pct['matched'] == 1 and '5%' in pct['messages'][0]['text']

    # Mixed 3+ char FTS + 2-char LIKE
    mixed = query.search(con, 'Unitree 项目', limit=10)
    assert mixed['matched'] == 1 and '项目进展' in mixed['messages'][0]['text']


def test_full_json_keeps_media_path_chat_ids_and_more():
    import io, json, contextlib
    from datetime import datetime, timezone, timedelta
    from wxa import cli
    con, acct, tmp = build()
    tbl = 'Msg_' + md5(FRIEND)
    file_xml = '<msg><appmsg><type>6</type><title>spec.pdf</title><appattach><totallen>2048</totallen></appattach></appmsg></msg>'
    acct._dbs['message/message_0.db'][tbl].append(msg(60, 2, NOW - 5, file_xml, local_type=49))
    index.Syncer(con, acct).run(force=False)

    mon = datetime.fromtimestamp(NOW - 5, timezone(timedelta(hours=8))).strftime('%Y-%m')
    fdir = acct.base / 'msg' / 'file' / mon
    fdir.mkdir(parents=True, exist_ok=True)
    expected_file = fdir / 'spec.pdf'
    expected_file.write_bytes(b'%PDF-1.4')

    res = query.with_person(con, 'alex', limit=2)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.dump_json(res, full=True, show_media=True, account=acct)
    out = json.loads(buf.getvalue())
    assert 'more' in out and out.get('chat_ids') == {'Alex': FRIEND}
    assert any(m.get('path') == str(expected_file) for m in out['messages'])


def test_exact_contact_priority_group_nick_quote_sender_and_resolved():
    from wxa import names
    con, acct, tmp = build()
    stranger_id = 'wxid_stranger_g'
    other_friend = 'wxid_friend_alex2'
    with con:
        # Exact friend "Alex" vs longer friend "Alex Chen" + group "Alex"
        con.execute("INSERT INTO contacts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (other_friend, 'friend', 'Alex Chen', 'Alex Chen', '', 'alexchen', 'ac', 'alexchen', 'ac', '', 0))
        con.execute("INSERT INTO contacts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    ('888@chatroom', 'group', 'Alex', '', '', 'alex', 'a', '', '', '', 0))
        # Stranger with custom group nickname in ROOM
        con.execute("INSERT INTO contacts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (stranger_id, 'stranger', '用户888', '', '', '', '', '', '', '', 0))
        con.execute("INSERT INTO members VALUES(?,?,?)", (ROOM, stranger_id, '铁柱-硬件'))
        # Quote message referencing raw wxid_friend_c
        con.execute(
            "INSERT INTO messages(db,tbl,local_id,server_id,chat_id,sender_id,from_self,ts,sort_seq,"
            "type,subtype,kind,text,quote_sender,quote_text,status,body) "
            "VALUES('message/message_0.db',?,70,7070,?,?,0,?,?,49,57,'text','同意',?,'原方案','ok','同意')",
            ('Msg_' + md5(ROOM), ROOM, stranger_id, NOW - 2, NOW - 2, FRIEND))

    # Exact "Alex" resolves uniquely to FRIEND (not ambiguous with Alex Chen, and resolved is FRIEND not group)
    res = query.with_person(con, 'Alex', limit=10)
    assert 'ambiguous' not in res
    assert res['resolved'] == [{'name': 'Alex', 'username': FRIEND, 'kind': 'friend'}]

    # Group nickname is searchable via who and shown as sender in group messages
    found = names.resolve_people(con, '铁柱')
    assert found and found[0]['username'] == stranger_id and 'group_nickname' in found[0]['why']

    grp_msgs = query.read_chat(con, ROOM, limit=10)['messages']
    quote_msg = [m for m in grp_msgs if m['text'] == '同意'][0]
    assert quote_msg['sender'] == '铁柱-硬件'
    assert quote_msg['quote_sender'] == 'Alex'


if __name__ == '__main__':
    import traceback
    fns = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    ok = 0
    for fn in fns:
        try:
            fn()
            ok += 1
        except Exception:
            print('FAIL', fn.__name__)
            traceback.print_exc()
    print('%d/%d index tests passed' % (ok, len(fns)))
    sys.exit(0 if ok == len(fns) else 1)
