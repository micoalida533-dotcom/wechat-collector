"""wechat-collector：只读导出本机微信 4.x 的群聊/私聊 -> wechat-cli 可导入的 JSONL 导出目录。

命令（详细说明见 README.md）：
  python collect.py accounts
  python collect.py sessions --kind group [--match 关键词]
  python collect.py sessions --kind direct --match 关键词
  python collect.py scan [--quiet]
  python collect.py status
  python collect.py web [--port 8765]

兼容旧用法（v1.0）：
  python collect.py --season 17 --match 关键词 --out out
  python collect.py --season 17 --match 关键词 --groups out/discovery-<ts>.json --out out
"""
import argparse
import contextlib
from datetime import datetime, timezone, timedelta
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent

# 网页控制台会跨线程复用同一条 SQLite 连接（本地单用户），允许 check_same_thread=False；
# 访问由 serve_web 里的锁串行化。
_sqlite3_connect = sqlite3.connect


def _connect_allowing_threads(*args, **kwargs):
    kwargs.setdefault('check_same_thread', False)
    return _sqlite3_connect(*args, **kwargs)


sqlite3.connect = _connect_allowing_threads

sys.path.insert(0, str(HERE / 'vendor'))
import reader  # noqa: E402  (vendored, see vendor/ORIGIN.md)

TZ = timezone(timedelta(hours=8))
TESTED_WECHAT_VERSIONS = ('4.1.15.13',)
SERVICE_USERS = {'filehelper', 'weixin', 'fmessage', 'floatbottle', 'medianote', 'newsapp',
                 'tmessage', 'qmessage', 'qqmail', 'mphelper', 'notifymessage',
                 'notification_messages', 'officialaccounts', 'weibo', 'weixinremind', 'blogapp'}
TASK_NAME = 'WeChatCollectorScan'
DEFAULT_DATA = Path(os.environ.get('WECHAT_COLLECTOR_DATA') or (HERE / 'data'))


def warn(msg):
    print(f'[warn] {msg}', file=sys.stderr)


def now_iso():
    return datetime.now(TZ).isoformat(timespec='seconds')


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def protect_folder(path):
    """尽量把目录权限收紧到当前用户 + SYSTEM；失败只警告，不中断。"""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    try:
        sid = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'],
                             capture_output=True, text=True, check=True).stdout.strip().split(',')[-1].strip('"')
        if not sid.startswith('S-1-'):
            warn(f'未取得当前用户 SID，跳过目录权限收紧: {path}')
            return
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r',
                        f'*{sid}:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F'],
                       capture_output=True, check=True)
    except Exception as exc:  # noqa: BLE001
        warn(f'无法收紧目录权限 {path}: {type(exc).__name__}: {exc}')


_ver_cache = {'at': 0, 'value': None}


def wechat_version(force=False):
    """返回正在运行的 Weixin.exe 版本号（取不到返回 None）。仅 Windows。"""
    if not force and _ver_cache['value'] and time.time() - _ver_cache['at'] < 60:
        return _ver_cache['value']
    cmd = ("$p=(Get-Process Weixin -ErrorAction SilentlyContinue | Select-Object -First 1 "
           "-ExpandProperty Path); if($p){ (Get-Item $p).VersionInfo.ProductVersion }")
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command', cmd],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        val = out.splitlines()[0].strip() if out else None
    except Exception:  # noqa: BLE001
        val = None
    _ver_cache.update(at=time.time(), value=val)
    return val


def report_wechat_version():
    version = wechat_version(force=True)
    if not version:
        warn('没读到微信版本（Weixin.exe 未运行？）。请先登录微信再运行。')
    elif version in TESTED_WECHAT_VERSIONS:
        print(f'微信版本: {version}（已验证）')
    else:
        warn(f'微信版本: {version} 不在已验证列表 {", ".join(TESTED_WECHAT_VERSIONS)} 内，'
             '继续尝试；若失败请先升级/回退微信或反馈版本号。')


def wechat_running():
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq Weixin.exe', '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True, timeout=20).stdout
        return 'Weixin.exe' in out
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 数据库读取
# ---------------------------------------------------------------------------

class ReadOnlyDB(reader.WeChatDB):
    """只读读取器：禁用密钥落盘/缓存/跨账号自愈，只保留 contact.db 与 message_N.db。"""

    def _collect_db_files(self):
        files = reader.WeChatDB._collect_db_files(self)
        return [f for f in files
                if Path(f[1]).name == 'contact.db' or re.fullmatch(r'message_\d+\.db', Path(f[1]).name)]

    def _sender_id_index(self):
        return {}

    def _load_or_extract_keys(self, master_key=None):
        pass

    def _save_keys(self):
        pass

    def _load_key_cache(self, path):
        return {}

    def _stable_key_file(self, account=None):
        return None

    def _try_other_accounts(self):
        return False

    def _select_account_by_keys(self, candidates):
        return False


def open_db(db_dir=None, account=None, scratch_root=None):
    """建立只读读取器并取出内存中的库密钥。返回 (db, contact连接, scratch目录, candidates)。"""
    root = Path(scratch_root or (HERE / 'runs'))
    protect_folder(root)
    scratch = root / ('run-' + uuid.uuid4().hex)
    protect_folder(scratch)
    db = ReadOnlyDB(db_dir=db_dir, account=account, workdir=str(scratch))
    candidates = db._all_key_candidates()
    db._keys.update(db._keys_from_candidates(candidates))
    missing = [rel for rel, _, _ in db._db_files if rel not in db._keys]
    if missing:
        raise RuntimeError('Required local databases unavailable; stopping')
    rel = next(rel for rel, path, _ in db._db_files if Path(path).name == 'contact.db')
    conn = db._open(rel)
    conn.execute('PRAGMA query_only=ON')
    return db, conn, scratch, candidates


def close_db(db, conns, candidates, scratch, root):
    for conn in conns:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    if candidates:
        candidates.clear()
    if db:
        db._keys.clear()
        db.master_key = None
    gc.collect()
    if scratch:
        resolved = Path(scratch).resolve()
        if resolved.parent == Path(root).resolve() and resolved.name.startswith('run-'):
            shutil.rmtree(resolved, ignore_errors=True)


# ---------------------------------------------------------------------------
# 会话（群聊 / 私聊）发现
# ---------------------------------------------------------------------------

def session_kind(username):
    return 'group' if username.endswith('@chatroom') else 'direct'


def search_sessions(conn, kind='group', q=None, limit=400):
    """按 kind 搜索联系人表。私聊必须给关键词（不允许空搜索全列）。"""
    if kind == 'group':
        sql = "SELECT username,nick_name,remark FROM contact WHERE username LIKE '%@chatroom'"
        args = []
        if q:
            sql += " AND (nick_name LIKE ? OR remark LIKE ?)"
            args += [f'%{q}%', f'%{q}%']
    else:
        if not (q and q.strip()):
            return []
        sql = ("SELECT username,nick_name,remark FROM contact WHERE username NOT LIKE '%@chatroom' "
               "AND username NOT LIKE 'gh_%' AND (nick_name LIKE ? OR remark LIKE ?)")
        args = [f'%{q}%', f'%{q}%']
    rows = conn.execute(sql, args).fetchall()
    out = []
    for r in rows:
        username = r[0] or ''
        if not username or username in SERVICE_USERS:
            continue
        nick = r[1] or ''
        remark = r[2] or ''
        name = remark or nick or username
        out.append({'username': username, 'kind': kind, 'name': name, 'nick_name': nick, 'remark': remark})
    out.sort(key=lambda x: x['name'].lower())
    return out[:limit] if limit else out


def message_shards(db):
    shards = []
    for rel, path, _ in db._db_files:
        if Path(path).name == 'contact.db':
            continue
        shard = db._open(rel)
        shard.execute('PRAGMA query_only=ON')
        names = {r[0]: r[1] for r in shard.execute('SELECT rowid,user_name FROM Name2Id')}
        shards.append((rel, shard, names))
    return shards


def session_activity(shards, usernames):
    """每会话最近一条消息时间（epoch 秒）；不存在的返回 None。"""
    want = set(usernames)
    tables = {u: 'Msg_' + hashlib.md5(u.encode()).hexdigest() for u in want}
    out = {u: None for u in want}
    for _, shard, _ in shards:
        have = {r[0] for r in shard.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for u, tbl in tables.items():
            if tbl not in have:
                continue
            try:
                val = shard.execute(f'SELECT max(create_time) FROM "{tbl}"').fetchone()[0]
            except Exception:  # noqa: BLE001
                val = None
            if val and (out[u] is None or val > out[u]):
                out[u] = val
    return out


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

def export_sessions(db, conn, sessions, out_root, shards=None):
    """把给定会话导出到 out_root/export-<ts>/，返回 manifest 字典。"""
    outdir = Path(out_root) / ('export-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S'))
    protect_folder(outdir)
    own_shards = shards is None
    if own_shards:
        shards = message_shards(db)
    result = {'snapshot_time': now_iso(), 'groups': [], 'account': db.account, 'wxid': db.wxid}
    try:
        profiles = {}
        for index, sess in enumerate(sessions, 1):
            username = sess['username']
            table = 'Msg_' + hashlib.md5(username.encode()).hexdigest()
            messages = []
            checks = []
            for rel, shard, names in shards:
                if not shard.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                                     (table,)).fetchone():
                    continue
                expected = shard.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                count = 0
                seen = set()
                while True:
                    rows = shard.execute(
                        f'SELECT * FROM "{table}" ORDER BY create_time,local_id LIMIT 500 OFFSET ?',
                        (count,)).fetchall()
                    if not rows:
                        break
                    for raw in rows:
                        row = dict(raw)
                        msg = db._msg_row_to_dict(row)
                        sender = names.get(int(row.get('real_sender_id') or 0), '')
                        # Sender row IDs are local to each shard, not a fixed self ID.
                        if sender not in profiles:
                            profile = conn.execute(
                                'SELECT nick_name,remark FROM contact WHERE username=?', (sender,)).fetchone()
                            if profile:
                                profiles[sender] = profile['remark'] or profile['nick_name'] or sender
                            elif sess.get('kind') == 'direct' and sender == username:
                                profiles[sender] = sess.get('name') or sender
                            else:
                                profiles[sender] = sender or '系统/未识别'
                        identity = (f"{username}|{rel}|{row.get('server_id')}|"
                                    f"{row.get('sort_seq')}|{row.get('local_id')}|{row.get('create_time')}")
                        messages.append({
                            'message_id': hashlib.sha256(identity.encode()).hexdigest(),
                            'time': datetime.fromtimestamp(msg['create_time'], TZ).isoformat(),
                            'timestamp': msg['create_time'],
                            'sender_id': sender,
                            'sender_name': profiles[sender],
                            'type': msg['type'],
                            'content': msg.get('content') if isinstance(msg.get('content'), str)
                                       else '[' + msg['type'] + ']',
                            'database': rel,
                            'local_id': msg['local_id'],
                            'server_id': row.get('server_id'),
                            'sort_seq': msg['sort_seq'],
                        })
                        seen.add(row['local_id'])
                    count += len(rows)
                if count != expected or len(seen) != expected:
                    raise RuntimeError('Pagination verification failed')
                checks.append({'database': rel, 'expected': expected, 'collected': count})
            messages.sort(key=lambda m: (m['timestamp'], m['sort_seq'] or 0, m['database'], m['local_id']))
            if len({m['message_id'] for m in messages}) != len(messages):
                raise RuntimeError('Duplicate message identifiers')
            for n, msg in enumerate(messages, 1):
                msg['sequence'] = n
            file = outdir / f'group-{index:02d}.jsonl'
            with file.open('x', encoding='utf-8') as f:
                for msg in messages:
                    f.write(json.dumps(msg, ensure_ascii=False) + '\n')
            entry = dict(sess)
            entry.setdefault('nick_name', '')
            entry.setdefault('remark', '')
            entry.update(index=index, kind=session_kind(username), file=str(file),
                         message_count=len(messages),
                         earliest=messages[0]['time'] if messages else None,
                         latest=messages[-1]['time'] if messages else None, coverage=checks)
            result['groups'].append(entry)
        result['export_directory'] = str(outdir)
        result['server_history_verified'] = False
    finally:
        if own_shards:
            for _, shard, _ in shards:
                try:
                    shard.close()
                except Exception:  # noqa: BLE001
                    pass
    return result


# ---------------------------------------------------------------------------
# 配置 / 选择 / 状态
# ---------------------------------------------------------------------------

def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default if default is not None else {}
    except Exception:  # noqa: BLE001
        return default if default is not None else {}


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


class Workspace:
    """数据目录：config.json / selection.json / state.json / exports/。"""

    def __init__(self, data_dir):
        self.dir = Path(data_dir).resolve()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config = self.dir / 'config.json'
        self.selection = self.dir / 'selection.json'
        self.state = self.dir / 'state.json'

    def get_config(self):
        return load_json(self.config, {})

    def save_config(self, cfg):
        save_json(self.config, cfg)

    def get_selection(self):
        sel = load_json(self.selection, {'sessions': []})
        return sel if isinstance(sel, dict) else {'sessions': []}

    def save_selection(self, sessions):
        data = {'version': 1, 'updatedAt': now_iso(), 'sessions': sessions}
        save_json(self.selection, data)
        return data

    def get_state(self):
        st = load_json(self.state, {})
        st.setdefault('lastScan', None)
        st.setdefault('schedule', {})
        return st

    def save_state(self, state):
        save_json(self.state, state)


def default_scratch_root(ws):
    root = ws.dir / 'runs'
    protect_folder(root)
    return root


# ---------------------------------------------------------------------------
# 扫描：导出 -> wechat-cli sync -> 去重后清理导出副本
# ---------------------------------------------------------------------------

def wechat_cli_sync(cli, index_home, manifest_path):
    cli = str(cli)
    args = ['--home', str(index_home), 'sync', '--source', str(manifest_path)]
    low = cli.lower()
    if low.endswith('.py'):
        cmd = [sys.executable, '-I', '-B', cli] + args
    elif low.endswith('.cmd') or low.endswith('.bat'):
        cmd = ['cmd', '/c', cli] + args
    else:
        cmd = [cli] + args
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', timeout=600)
    out = (proc.stdout or '').strip()
    doc = None
    if out:
        try:
            doc = json.loads(out.strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            doc = None
    if proc.returncode != 0 or not doc or not doc.get('ok'):
        raise RuntimeError('wechat-cli sync failed: %s' % (
            (doc or {}).get('error') or out[-300:] or (proc.stderr or '')[-300:]))
    return doc.get('data') or {}


def do_scan(ws, quiet=False, keep_exports=False):
    """执行一次扫描：导出 selection 里的会话 → sync 到 wechat-cli 索引 → 删除导出副本。"""
    t0 = time.time()
    started = now_iso()
    sel = ws.get_selection().get('sessions') or []
    cfg = ws.get_config()
    if not sel:
        raise RuntimeError('尚未选择任何会话（selection.json 为空）')
    index_home = cfg.get('index_home')
    cli = cfg.get('wechat_cli')
    if not index_home or not cli:
        raise RuntimeError('未配置索引目录或 wechat-cli 路径')

    db = conn = scratch = None
    candidates = None
    root = default_scratch_root(ws)
    export_dir = None
    shards = None
    try:
        # 先看微信是否在运行（失败要在状态里能看出来）
        if not wechat_running():
            raise RuntimeError('未检测到 Weixin.exe，请先登录电脑版微信')
        with open(os.devnull, 'w') as devnull, \
                contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
            db, conn, scratch, candidates = open_db(cfg.get('db_dir'), cfg.get('account'), scratch_root=root)
            shards = message_shards(db)
        # 用联系人表把 selection 补全（名字/类型）
        sessions = []
        for s in sel:
            u = s.get('username')
            if not u:
                continue
            rows = conn.execute('SELECT username,nick_name,remark FROM contact WHERE username=?', (u,)).fetchall()
            if len(rows) == 1:
                r = rows[0]
                sessions.append({'username': u, 'kind': session_kind(u),
                                 'name': s.get('name') or r[2] or r[1] or u,
                                 'nick_name': r[1] or '', 'remark': r[2] or ''})
            else:
                # 联系人表里查不到（被删好友/退群等）仍然尝试导出
                sessions.append({'username': u, 'kind': s.get('kind') or session_kind(u),
                                 'name': s.get('name') or u, 'nick_name': '', 'remark': ''})
        result = export_sessions(db, conn, sessions, ws.dir / 'exports', shards=shards)
        export_dir = Path(result['export_directory'])
        manifest = export_dir / 'manifest.json'
        manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        total = sum(g['message_count'] for g in result['groups'])
        synced = wechat_cli_sync(cli, index_home, manifest)
        inserted = synced.get('inserted')
        # 去重后删除重复副本：sync 成功即删除这次导出的文件（索引里已有）
        if not keep_exports:
            shutil.rmtree(export_dir, ignore_errors=True)
        summary = {
            'at': started, 'ok': True, 'error': None,
            'sessions': len(result['groups']), 'records': total, 'inserted': inserted,
            'duplicates': synced.get('duplicates'),
            'duration_s': round(time.time() - t0, 1),
        }
        state = ws.get_state()
        state['lastScan'] = dict(summary,
                                 detail=[{'name': g.get('name'), 'kind': g.get('kind'),
                                          'message_count': g['message_count'],
                                          'latest': g.get('latest')} for g in result['groups']])
        state['lastSuccess'] = started
        state['consecutiveFailures'] = 0
        ws.save_state(state)
        if not quiet:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return summary
    except Exception as exc:  # noqa: BLE001
        state = ws.get_state()
        state['lastScan'] = {'at': started, 'ok': False, 'error': str(exc),
                             'duration_s': round(time.time() - t0, 1)}
        state['consecutiveFailures'] = int(state.get('consecutiveFailures') or 0) + 1
        ws.save_state(state)
        if not quiet:
            raise
        print(f'[error] {exc}', file=sys.stderr)
        return state['lastScan']
    finally:
        try:
            if export_dir is not None and export_dir.exists() and not keep_exports and shards is not None:
                pass
        except Exception:  # noqa: BLE001
            pass
        if shards is not None:
            for _, shard, _ in shards:
                try:
                    shard.close()
                except Exception:  # noqa: BLE001
                    pass
        try:
            if db is not None:
                close_db(db, [conn] if conn is not None else [], candidates or set(), scratch, root)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Windows 任务计划（schtasks；老系统也用同一套基本开关）
# ---------------------------------------------------------------------------

def _schtasks(*args):
    try:
        return subprocess.run(['schtasks', *map(str, args)], capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        class R:  # noqa: N801
            returncode = 1
            stdout = ''
            stderr = str(exc)
        return R()


def _task_command(ws):
    script = HERE / 'collect.py'
    return f'"{sys.executable}" "{script}" scan --data "{ws.dir}" --quiet'


def _task_names(state):
    names = [TASK_NAME]
    sched = state.get('schedule') or {}
    for i in range(len(sched.get('daily_times') or [])):
        names.append(f'{TASK_NAME}_{i + 1}')
    return names


def delete_schedule(ws):
    st = ws.get_state()
    for name in _task_names(st):
        _schtasks('/Delete', '/TN', name, '/F')
    st['schedule'] = {}
    ws.save_state(st)
    return {'enabled': False}


def apply_schedule(ws, every_minutes=None, daily_times=None):
    """注册本地任务计划：every_minutes（每 N 分钟）或 daily_times（每天 HH:MM 列表）。"""
    every_minutes = int(every_minutes or 0)
    times = []
    for t in (daily_times or []):
        t = str(t).strip()
        if re.fullmatch(r'([01]?\d|2[0-3]):[0-5]\d', t):
            times.append(t if ':' in t and len(t.split(':')[0]) == 2 else '0' + t)
    st = ws.get_state()
    for name in _task_names(st):
        _schtasks('/Delete', '/TN', name, '/F')
    cmd = _task_command(ws)
    created = []
    if every_minutes > 0:
        r = _schtasks('/Create', '/F', '/SC', 'MINUTE', '/MO', every_minutes, '/TN', TASK_NAME, '/TR', cmd)
        if r.returncode == 0:
            created.append(TASK_NAME)
    for i, t in enumerate(times):
        name = f'{TASK_NAME}_{i + 1}'
        r = _schtasks('/Create', '/F', '/SC', 'DAILY', '/ST', t, '/TN', name, '/TR', cmd)
        if r.returncode == 0:
            created.append(name)
    if created:
        st['schedule'] = {'enabled': True, 'every_minutes': every_minutes if every_minutes > 0 else 0,
                          'daily_times': times, 'tasks': created, 'registered': True,
                          'fallback': False, 'updatedAt': now_iso()}
    elif every_minutes or times:
        # 向下兼容：schtasks 不可用（旧系统/组策略限制）时退回到“控制台开着时的内置定时器”
        st['schedule'] = {'enabled': True, 'every_minutes': every_minutes,
                          'daily_times': times, 'tasks': [], 'registered': False,
                          'fallback': True, 'updatedAt': now_iso()}
    else:
        st['schedule'] = {}
    ws.save_state(st)
    return st['schedule']


# ---------------------------------------------------------------------------
# Web 控制台
# ---------------------------------------------------------------------------

def _web_state(ws):
    cfg = ws.get_config()
    st = ws.get_state()
    sel = ws.get_selection()
    return {
        'data_dir': str(ws.dir),
        'wechat_version': wechat_version(),
        'wechat_running': wechat_running(),
        'config': {'index_home': cfg.get('index_home') or '', 'wechat_cli': cfg.get('wechat_cli') or ''},
        'selection': sel,
        'lastScan': st.get('lastScan'),
        'lastSuccess': st.get('lastSuccess'),
        'consecutiveFailures': st.get('consecutiveFailures', 0),
        'schedule': st.get('schedule') or {},
    }


_WEB_HTML = HERE / 'web' / 'index.html'


def serve_web(ws, port=8765, host='127.0.0.1'):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse, parse_qs

    scan_lock = threading.Lock()
    _stop = threading.Event()
    cache = {'lock': threading.RLock(), 'db': None, 'conn': None, 'shards': None,
             'scratch': None, 'cands': None, 'root': default_scratch_root(ws), 'at': 0.0}

    def _close_cache():
        with cache['lock']:
            try:
                for _, s, _ in (cache['shards'] or []):
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass
                if cache['db'] is not None:
                    close_db(cache['db'], [cache['conn']] if cache['conn'] is not None else [],
                             cache['cands'] or set(), cache['scratch'], cache['root'])
                try:
                    cache['root'].rmdir()
                except OSError:
                    pass
            except Exception:  # noqa: BLE001
                pass
            cache.update(db=None, conn=None, shards=None, scratch=None, cands=None, at=0.0)

    def _get_db(force=False):
        """复用同一个解密连接（首次 20~25s，之后毫秒级）；5 分钟后或 force=True 时重建。"""
        with cache['lock']:
            if cache['db'] is not None and not force and time.time() - cache['at'] < 300:
                return cache['db'], cache['conn'], cache['shards']
            if cache['db'] is not None:
                try:
                    for _, s, _ in (cache['shards'] or []):
                        try:
                            s.close()
                        except Exception:  # noqa: BLE001
                            pass
                    if cache['conn'] is not None:
                        cache['conn'].close()
                    close_db(cache['db'], [], cache['cands'] or set(), cache['scratch'], cache['root'])
                except Exception:  # noqa: BLE001
                    pass
                cache.update(db=None, conn=None, shards=None, scratch=None, cands=None, at=0.0)
            cfg = ws.get_config()
            with open(os.devnull, 'w') as dn, \
                    contextlib.redirect_stdout(dn), contextlib.redirect_stderr(dn):
                db, conn, scratch, cands = open_db(cfg.get('db_dir'), cfg.get('account'),
                                                   scratch_root=cache['root'])
                shards = message_shards(db)
            cache.update(db=db, conn=conn, shards=shards, scratch=scratch, cands=cands, at=time.time())
            return db, conn, shards

    def _safe_warm():
        try:
            _get_db()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_safe_warm, daemon=True).start()

    def _fallback_loop():
        """schtasks 注册失败时：控制台开着就由这里按 schedule 定时触发。"""
        last_run = 0.0
        last_daily = ''
        while not _stop.wait(15):
            try:
                sc = (ws.get_state().get('schedule') or {})
                if not sc.get('enabled') or sc.get('registered'):
                    continue
                now = time.time()
                due = False
                em = int(sc.get('every_minutes') or 0)
                if em > 0 and now - last_run >= em * 60:
                    due = True
                for hm in (sc.get('daily_times') or []):
                    if datetime.now(TZ).strftime('%H:%M') == hm and last_daily != hm:
                        due = True
                        last_daily = hm
                if due and scan_lock.acquire(blocking=False):
                    last_run = now
                    try:
                        do_scan(ws, quiet=True)
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        scan_lock.release()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_fallback_loop, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: D401
            pass

        def _send(self, obj, code=200, ctype='application/json; charset=utf-8'):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(n) if n else b'{}'
            return json.loads(raw.decode('utf-8') or '{}')

        # --- GET ---
        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            try:
                if u.path in ('/', '/index.html'):
                    html = _WEB_HTML.read_bytes()
                    return self._send(html, ctype='text/html; charset=utf-8')
                if u.path == '/api/state':
                    return self._send({'ok': True, 'data': _web_state(ws)})
                if u.path == '/api/sessions':
                    kind = (qs.get('kind') or ['group'])[0]
                    q = (qs.get('q') or [''])[0].strip()
                    with_activity = (qs.get('activity') or ['1'])[0] != '0'
                    try:
                        with cache['lock']:
                            if cache['db'] is None:
                                _get_db()
                            try:
                                rows = search_sessions(cache['conn'], kind, q)
                                shards = cache['shards']
                            except Exception:  # noqa: BLE001
                                _, _, shards = _get_db(force=True)
                                rows = search_sessions(cache['conn'], kind, q)
                            if with_activity and rows:
                                act = session_activity(shards, [r['username'] for r in rows])
                                for r in rows:
                                    tv = act.get(r['username'])
                                    r['last_activity'] = (datetime.fromtimestamp(tv, TZ).isoformat(timespec='seconds')
                                                          if tv else None)
                                rows.sort(key=lambda r: (r.get('last_activity') or ''), reverse=True)
                    except Exception as exc:  # noqa: BLE001
                        return self._send({'ok': False, 'error': str(exc)}, 500)
                    return self._send({'ok': True, 'data': {'kind': kind, 'items': rows}})
                return self._send({'ok': False, 'error': 'not found'}, 404)
            except Exception as exc:  # noqa: BLE001
                return self._send({'ok': False, 'error': str(exc)}, 500)

        # --- POST ---
        def do_POST(self):  # noqa: N802
            u = urlparse(self.path)
            try:
                body = self._body()
                if u.path == '/api/selection':
                    sessions = body.get('sessions') or []
                    clean, seen = [], set()
                    for s in sessions:
                        u_ = str(s.get('username') or '').strip()
                        if not u_ or u_ in seen:
                            continue
                        seen.add(u_)
                        clean.append({'username': u_, 'kind': s.get('kind') or session_kind(u_),
                                      'name': s.get('name') or u_})
                    return self._send({'ok': True, 'data': ws.save_selection(clean)})
                if u.path == '/api/config':
                    cfg = ws.get_config()
                    cfg['index_home'] = str(body.get('index_home') or '').strip()
                    cfg['wechat_cli'] = str(body.get('wechat_cli') or '').strip()
                    for k in ('db_dir', 'account'):
                        if body.get(k) is not None:
                            cfg[k] = body[k] or None
                    ws.save_config(cfg)
                    return self._send({'ok': True, 'data': cfg})
                if u.path == '/api/scan':
                    if not scan_lock.acquire(blocking=False):
                        return self._send({'ok': False, 'error': '已有扫描在进行中'}, 409)
                    def run():
                        try:
                            do_scan(ws, quiet=True)
                        finally:
                            scan_lock.release()
                    threading.Thread(target=run, daemon=True).start()
                    return self._send({'ok': True, 'data': {'started': True}})
                if u.path == '/api/schedule':
                    if body.get('enabled') is False or (not body.get('every_minutes') and not body.get('daily_times')):
                        return self._send({'ok': True, 'data': delete_schedule(ws)})
                    times = body.get('daily_times') or []
                    if isinstance(times, str):
                        times = [t.strip() for t in times.split(',') if t.strip()]
                    data = apply_schedule(ws, body.get('every_minutes'), times)
                    return self._send({'ok': True, 'data': data})
                return self._send({'ok': False, 'error': 'not found'}, 404)
            except Exception as exc:  # noqa: BLE001
                return self._send({'ok': False, 'error': str(exc)}, 500)

    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    print(f'wechat-collector 控制台: http://{host}:{port}/  （仅本机；Ctrl+C 退出）')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _stop.set()
        _close_cache()
        srv.server_close()


# ---------------------------------------------------------------------------
# 旧版（兼容）导出命令
# ---------------------------------------------------------------------------

def season_regex(season):
    n = re.escape(str(season))
    return re.compile(r'(?:S\d+\s*[-－— ]?\s*' + n + r'(?![0-9]))|(?:第\s*' + n + r'\s*期)', re.I)


def legacy_main(argv):
    p = argparse.ArgumentParser(description='只读导出本机微信 4.x 聊天 -> wechat-cli 可导入的 JSONL 导出目录')
    p.add_argument('--season', help='期号数字（如 17）；按群名筛 S1-17 / 第17期 之类的名字')
    p.add_argument('--match', default=None, help='群名包含的关键字；与 --season 至少给一个')
    p.add_argument('--account', help='微信账号目录名（默认自动选最近活跃的账号）')
    p.add_argument('--db-dir', help='微信数据目录（默认自动探测）')
    p.add_argument('--out', default=str(Path.cwd() / 'out'), help='输出目录（默认 ./out）')
    p.add_argument('--groups', help='discovery 清单或上一份 export 的 manifest.json；给了就执行导出')
    p.add_argument('--list-accounts', action='store_true', help='列出本机可读的微信账号目录后退出')
    args = p.parse_args(argv)

    logging.disable(logging.CRITICAL)
    out_root = Path(args.out).resolve()

    if args.list_accounts:
        db_dir = args.db_dir or reader.auto_detect_db_dir()
        accounts = reader.list_accounts(db_dir) if db_dir else []
        print(json.dumps({'db_dir': db_dir, 'accounts': [
            {'account': a['account'], 'wxid': a['wxid'], 'last_activity': a['last_activity']} for a in accounts]},
            ensure_ascii=False, indent=2))
        return 0

    out_root.mkdir(parents=True, exist_ok=True)
    report_wechat_version()
    root = out_root / 'runs'
    db = conn = candidates = scratch = None
    try:
        with open(os.devnull, 'w') as devnull, \
                contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull):
            db, conn, scratch, candidates = open_db(args.db_dir, args.account, scratch_root=root)
        if not args.groups:
            if not args.match and args.season is None:
                raise RuntimeError('请至少给 --match（群名关键词）或 --season（期号）')
            rows = search_sessions(conn, 'group', args.match, limit=None)
            if args.season is not None:
                rx = season_regex(args.season)
                rows = [r for r in rows if rx.search(r['name'] + ' ' + r['remark'])]
            result = {'account': db.account, 'wxid': db.wxid, 'snapshot_time': now_iso(),
                      'groups': rows,
                      'related_group_names': [r['name'] for r in rows] if args.match else []}
            manifest = out_root / ('discovery-' + datetime.now(TZ).strftime('%Y%m%d-%H%M%S') + '.json')
            manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps({'manifest': str(manifest),
                              'groups': [{'nick_name': r['nick_name'], 'remark': r['remark']} for r in rows],
                              'related_group_count': len(rows)}, ensure_ascii=False, indent=2))
            return 0
        baseline = json.loads(Path(args.groups).read_text(encoding='utf-8'))
        if baseline.get('account') and baseline['account'] != db.account:
            raise RuntimeError(f"清单账号 {baseline['account']} 与本机账号 {db.account} 不一致")
        sessions = []
        for g in baseline['groups']:
            rows = conn.execute('SELECT username,nick_name,remark FROM contact WHERE username=?',
                                (g['username'],)).fetchall()
            if len(rows) != 1:
                raise RuntimeError('Group identity ambiguous')
            r = rows[0]
            sessions.append({'username': r[0], 'kind': session_kind(r[0]), 'name': r[2] or r[1] or r[0],
                             'nick_name': r[1] or '', 'remark': r[2] or ''})
        result = export_sessions(db, conn, sessions, out_root)
        manifest = Path(result['export_directory']) / 'manifest.json'
        manifest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'manifest': str(manifest), 'groups': [
            {k: v for k, v in g.items() if k not in ('username', 'coverage')} for g in result['groups']]},
            ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            if db is not None:
                close_db(db, [conn] if conn is not None else [], candidates or set(), scratch, root)
            try:
                root.rmdir()
            except OSError:
                pass
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# 新命令（子命令）
# ---------------------------------------------------------------------------

def cmd_accounts(argv):
    p = argparse.ArgumentParser(prog='collect.py accounts')
    p.add_argument('--db-dir')
    a = p.parse_args(argv)
    db_dir = a.db_dir or reader.auto_detect_db_dir()
    accounts = reader.list_accounts(db_dir) if db_dir else []
    print(json.dumps({'db_dir': db_dir, 'accounts': [
        {'account': x['account'], 'wxid': x['wxid'], 'last_activity': x['last_activity']} for x in accounts]},
        ensure_ascii=False, indent=2))
    return 0


def cmd_sessions(argv):
    p = argparse.ArgumentParser(prog='collect.py sessions')
    p.add_argument('--kind', choices=['group', 'direct'], default='group')
    p.add_argument('--match', dest='q', default=None)
    p.add_argument('--limit', type=int, default=50)
    p.add_argument('--data', default=str(DEFAULT_DATA))
    p.add_argument('--db-dir')
    p.add_argument('--account')
    a = p.parse_args(argv)
    ws = Workspace(a.data)
    root = default_scratch_root(ws)
    db = conn = scratch = cands = None
    try:
        with open(os.devnull, 'w') as dn, \
                contextlib.redirect_stdout(dn), contextlib.redirect_stderr(dn):
            db, conn, scratch, cands = open_db(a.db_dir, a.account, scratch_root=root)
        rows = search_sessions(conn, a.kind, a.q, limit=a.limit)
        print(json.dumps({'kind': a.kind, 'items': rows}, ensure_ascii=False, indent=2))
        return 0
    finally:
        try:
            close_db(db, [conn] if conn is not None else [], cands or set(), scratch, root)
            root.rmdir()
        except Exception:  # noqa: BLE001
            pass


def cmd_scan(argv):
    p = argparse.ArgumentParser(prog='collect.py scan')
    p.add_argument('--data', default=str(DEFAULT_DATA))
    p.add_argument('--quiet', action='store_true')
    p.add_argument('--keep-exports', action='store_true')
    a = p.parse_args(argv)
    ws = Workspace(a.data)
    res = do_scan(ws, quiet=a.quiet, keep_exports=a.keep_exports)
    if a.quiet and not res.get('ok', True):
        return 2
    return 0


def cmd_status(argv):
    p = argparse.ArgumentParser(prog='collect.py status')
    p.add_argument('--data', default=str(DEFAULT_DATA))
    a = p.parse_args(argv)
    ws = Workspace(a.data)
    print(json.dumps(_web_state(ws), ensure_ascii=False, indent=2))
    return 0


def cmd_web(argv):
    p = argparse.ArgumentParser(prog='collect.py web')
    p.add_argument('--data', default=str(DEFAULT_DATA))
    p.add_argument('--port', type=int, default=8765)
    a = p.parse_args(argv)
    serve_web(Workspace(a.data), port=a.port)
    return 0


COMMANDS = {'accounts': cmd_accounts, 'sessions': cmd_sessions, 'scan': cmd_scan,
            'status': cmd_status, 'web': cmd_web}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    logging.disable(logging.CRITICAL)
    if argv and argv[0] in COMMANDS:
        return COMMANDS[argv[0]](argv[1:])
    return legacy_main(argv)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f'[error] {exc}', file=sys.stderr)
        sys.exit(2)
