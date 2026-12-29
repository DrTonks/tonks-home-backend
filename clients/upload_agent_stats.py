#!/usr/bin/env python3
# coding: utf-8
"""
上传 Claude Code / Codex 使用统计到 Sleepy 服务器。
启动时按变动的会话重算每日统计，保留跨文件去重，更新 stats-cache.json 后上传。

用法:
    python upload_agent_stats.py
    python upload_agent_stats.py --rebuild-index  # 忽略索引，从完整日志重算
    python upload_agent_stats.py --no-compute   # 跳过重新计算，直接上传已有缓存
    python upload_agent_stats.py --dry-run      # 仅显示即将上传的数据

可配合 Windows 任务计划程序或 cron 定时执行。
"""

import json
import os
import platform
import sys
import urllib.request
import urllib.error
import argparse
import hashlib
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from collections import Counter, defaultdict


# === 路径工具 ===

def get_claude_dir():
    home = os.path.expanduser('~')
    return os.path.join(home, '.claude')


def get_stats_cache_path():
    return os.path.join(get_claude_dir(), 'stats-cache.json')


def get_projects_dir():
    return os.path.join(get_claude_dir(), 'projects')


def get_codex_sessions_dir():
    """Return the Codex CLI/Desktop session-log directory."""
    codex_home = os.environ.get('CODEX_HOME') or os.path.join(os.path.expanduser('~'), '.codex')
    return os.path.join(os.path.expanduser(codex_home), 'sessions')


# === stats-cache.json 读写 ===

def load_stats_cache(cache_path=None):
    path = cache_path or get_stats_cache_path()
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_stats_cache(cache, cache_path=None):
    path = cache_path or get_stats_cache_path()
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode='w', dir=folder, encoding='utf-8', delete=False)
    try:
        with tmp as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


# === JSONL 会话文件解析 ===

TRANSCRIPT_TYPES = {'user', 'assistant', 'attachment', 'system'}

def _valid_day(value):
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def is_transcript_message(entry):
    return isinstance(entry.get('type'), str) and entry['type'] in TRANSCRIPT_TYPES


def find_session_files():
    """扫描 ~/.claude/projects/ 下所有 JSONL 文件。
    返回 [(filepath, is_subagent, parent_session_id)]
    """
    projects_dir = get_projects_dir()
    if not os.path.isdir(projects_dir):
        return []

    files = []
    for project_name in os.listdir(projects_dir):
        project_path = os.path.join(projects_dir, project_name)
        if not os.path.isdir(project_path):
            continue

        for entry_name in os.listdir(project_path):
            entry_path = os.path.join(project_path, entry_name)

            if os.path.isfile(entry_path) and entry_name.endswith('.jsonl'):
                # 主会话文件: {sessionId}.jsonl
                session_id = entry_name[:-6]
                files.append((entry_path, False, session_id))

                # 子 agent 文件: {sessionId}/subagents/agent-*.jsonl
                subagents_dir = os.path.join(entry_path[:-6], 'subagents')
                if os.path.isdir(subagents_dir):
                    for sf in os.listdir(subagents_dir):
                        if sf.startswith('agent-') and sf.endswith('.jsonl'):
                            files.append((
                                os.path.join(subagents_dir, sf),
                                True,
                                session_id  # 父会话 ID
                            ))

    return files


def process_session_file(filepath, is_subagent, parent_session_id):
    """解析单个 JSONL 文件，返回按日期聚合的临时统计。
    返回: {date: {'msg': int, 'tool': int, 'sids': set}}
    """
    daily = defaultdict(lambda: {'msg': 0, 'tool': 0, 'sids': set()})

    try:
        with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    continue

                if not isinstance(entry, dict) or not is_transcript_message(entry):
                    continue

                # 主会话文件：排除子 agent 的旁链消息
                if not is_subagent and entry.get('isSidechain'):
                    continue

                ts = entry.get('timestamp', '')
                if not isinstance(ts, str) or not ts:
                    continue
                date_key = ts[:10]  # YYYY-MM-DD
                if not _valid_day(date_key):
                    continue

                msg_type = entry.get('type', '')

                # messageCount: 仅主会话的非侧链消息 (user + assistant)
                if not is_subagent and msg_type in ('user', 'assistant'):
                    daily[date_key]['msg'] += 1

                # toolCallCount: 主会话 + 子 agent 的 assistant 消息
                if msg_type == 'assistant':
                    message = entry.get('message')
                    content = message.get('content', []) if isinstance(message, dict) else []
                    if isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get('type') == 'tool_use':
                                daily[date_key]['tool'] += 1

                # 标记该 parentSessionId 在当天有活动
                daily[date_key]['sids'].add(parent_session_id)

    except OSError as e:
        print(f'  警告: 处理文件失败 {filepath}: {type(e).__name__}')
        return None

    return daily


def find_codex_session_files():
    """Find active and archived rollouts (including custom CODEX_HOME)."""
    sessions_dir = get_codex_sessions_dir()
    archive_dir = os.path.join(os.path.dirname(sessions_dir), 'archived_sessions')
    files = set()
    for directory in (sessions_dir, archive_dir):
        for root, _, names in os.walk(directory):
            for name in names:
                if name.endswith('.jsonl'):
                    files.add(os.path.realpath(os.path.join(root, name)))
    return sorted(files)


def _fingerprint(value):
    # Retain only hashes for deduplication, never message text in the cache/upload.
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(encoded).digest()


def _codex_message(payload):
    """Return a visible role and content fingerprint, or None for context/reasoning."""
    role = payload.get('role')
    if role not in ('user', 'assistant'):
        return None
    if role == 'assistant' and (
        payload.get('channel') in ('analysis', 'summary')
        or payload.get('phase') in ('analysis', 'summary')
    ):
        return None
    content = payload.get('content', [])
    if not isinstance(content, list):
        return None
    text = '\n'.join(
        block['text'] for block in content
        if isinstance(block, dict) and isinstance(block.get('text'), str)
    ).strip()
    if role == 'user':
        metadata = payload.get('internal_chat_message_metadata_passthrough')
        kinds = metadata.get('content_item_kinds') if isinstance(metadata, dict) else None
        if isinstance(kinds, list) and kinds and not any(
            isinstance(kind, str) and (kind.startswith('user.') or kind == 'unknown')
            for kind in kinds
        ):
            return None
        if text.startswith(('# AGENTS.md instructions', '<environment_context>',
                            '<permissions instructions>', '<turn_aborted>',
                            '<user_instructions>', '<subagent_notification>')):
            return None
    if not content:
        return None
    return role, _fingerprint(text if text else content)


# Canonical Codex rollouts keep the type fields first. Skip only known
# non-counting records before decoding their (sometimes multi-MB) bodies.
# Other field orders, whitespace or unknown formats use the normal parser.
_SKIP_LOG = re.compile(
    rb'^\{"timestamp":"[^"\\]+",(?:"ordinal":\d+,)?"type":'
    rb'(?:"(?:compacted|turn_context)"|"(?:event_msg|response_item)","payload":\{"type":'
    rb'"(?:reasoning|function_call_output|custom_tool_call_output|token_count)")'
)


def _codex_records(filepath):
    session_id = os.path.splitext(os.path.basename(filepath))[0]
    background_review = False
    occurrences = Counter()
    try:
        with open(filepath, 'rb', buffering=256 * 1024) as f:
            for line in f:
                if _SKIP_LOG.match(line):
                    continue
                try:
                    entry = json.loads(line.decode('utf-8', errors='replace'))
                except (ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(entry, dict):
                    continue
                payload = entry.get('payload')
                if not isinstance(payload, dict):
                    continue
                entry_type = entry.get('type')
                if entry_type == 'session_meta':
                    if isinstance(payload.get('id'), str) and payload['id']:
                        session_id = payload['id']
                    source = payload.get('source')
                    subagent = source.get('subagent') if isinstance(source, dict) else None
                    background_review = (
                        payload.get('thread_source') == 'guardian_review'
                        or isinstance(subagent, dict) and subagent.get('other') == 'guardian'
                    )
                    continue
                if background_review:
                    continue
                timestamp = entry.get('timestamp')
                if not isinstance(timestamp, str):
                    continue
                try:
                    parsed_time = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                except ValueError:
                    continue
                if parsed_time.tzinfo is None:
                    parsed_time = parsed_time.replace(tzinfo=timezone.utc)
                date_key = parsed_time.astimezone(timezone.utc).strftime('%Y-%m-%d')
                kind = payload.get('type')
                message = None
                tool = entry_type == 'response_item' and kind in ('custom_tool_call', 'function_call')
                if entry_type == 'event_msg' and kind in ('user_message', 'agent_message'):
                    role = 'user' if kind == 'user_message' else 'assistant'
                    content = payload.get('message')
                    if isinstance(content, str):
                        message = role, _fingerprint(content.strip())
                elif entry_type == 'response_item' and kind == 'message':
                    message = _codex_message(payload)
                if not tool and message is None:
                    continue

                record_id = payload.get('call_id') if tool else payload.get('id')
                if isinstance(record_id, str) and record_id:
                    record_key = (session_id, 'tool' if tool else entry_type, record_id)
                else:
                    # Multiplicity preserves repeated identical records within one
                    # file, while avoiding counting a copied file a second time.
                    digest = _fingerprint(entry)
                    key = session_id, digest
                    occurrences[key] += 1
                    record_key = (session_id, digest, occurrences[key])
                yield (session_id, record_key, date_key, parsed_time.timestamp(), entry_type, message)
    except OSError as e:
        print(f'  Warning: unable to process Codex session {filepath}: {e}')
        raise


def _count_codex(records):
    """Deduplicate copied records before reconciling mirrored message formats."""
    daily = defaultdict(lambda: {'msg': 0, 'tool': 0, 'sids': set()})
    seen = set()
    messages = defaultdict(lambda: {'event_msg': [], 'response_item': []})
    for session_id, record_key, date_key, timestamp, entry_type, message in records:
        if record_key in seen:
            continue
        seen.add(record_key)
        daily[date_key]['sids'].add(session_id)
        if message is None:
            daily[date_key]['tool'] += 1
        else:
            messages[(session_id, *message)][entry_type].append((timestamp, date_key))
    for sources in messages.values():
        legacy = sorted(sources['event_msg'])
        responses = sorted(sources['response_item'])
        left = right = 0
        while left < len(legacy) and right < len(responses):
            old, new = legacy[left], responses[right]
            if abs(old[0] - new[0]) <= 5:
                # Codex emits the visible event and response record together.
                daily[min(old, new)[1]]['msg'] += 1
                left += 1
                right += 1
            elif old < new:
                daily[old[1]]['msg'] += 1
                left += 1
            else:
                daily[new[1]]['msg'] += 1
                right += 1
        for _, date_key in legacy[left:] + responses[right:]:
            daily[date_key]['msg'] += 1
    return daily


def process_codex_session_files(filepaths):
    """Count active, archived and resumed copies together without an index."""
    def records():
        for path in filepaths:
            try:
                yield from _codex_records(path)
            except OSError:
                continue
    return _count_codex(records())


# Bump when filtering or counting rules change. The index contains only opaque
# file/session keys and daily totals. Never persist the message fingerprints.
_INDEX_VERSION = 2


def _key(value):
    return _fingerprint(value).hex()


def _file_key(path, *, codex=False):
    try:
        stat = os.stat(path)
    except OSError as e:
        print(f'  跳过不可读的会话 ({type(e).__name__})')
        return None
    # Archiving/restoring normally moves the rollout to another directory
    # on the same volume. Keep the basename (fallback session ID), but not
    # the directory when a stable filesystem ID is available.
    if codex and stat.st_ino:
        return _key((os.path.basename(path), stat.st_dev, stat.st_ino,
                     getattr(stat, 'st_birthtime_ns', None), stat.st_size, stat.st_mtime_ns))
    return _key((os.path.normcase(os.path.abspath(path)), stat.st_ino, stat.st_size, stat.st_mtime_ns))


def _index_path(cache_path):
    if cache_path:
        return os.fspath(cache_path) + '.sleepy-index'
    # Both the compatibility launcher and a standalone copy use a local file.
    folder = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(folder) == 'clients':
        folder = os.path.dirname(folder)
    return os.path.join(folder, '.agent-activity-index.json')


def _load_index(path):
    try:
        data = load_stats_cache(path)
        if (isinstance(data, dict) and data.get('version') == _INDEX_VERSION
                and isinstance(data.get('index'), dict) and data.get('digest') == _key(data['index'])):
            return data['index']
    except (OSError, ValueError):
        pass
    return {}


def _totals(daily):
    return {day: [v['msg'], v['tool']] for day, v in daily.items()}


def _merge_counts(daily, sid, totals):
    for day, (messages, tools) in totals.items():
        daily[day]['msg'] += messages
        daily[day]['tool'] += tools
        daily[day]['sids'].add(sid)


def _indexed_codex(paths, previous, current, aggregate):
    """Index file -> sessions, then reuse totals only for identical sets of files.

    A rollout can contain multiple session_meta records, or duplicate part of
    another rollout. Discover IDs from records, never from the filename/date.
    Newly overlapping files must be deduplicated together on changes.
    """
    files = current['files'] = {}
    sessions = current['sessions'] = {}
    loaded = {}
    groups = defaultdict(list)
    failed = set()

    def read(key, path):
        if key not in loaded:
            grouped = defaultdict(list)
            ids = {}
            try:
                for record in _codex_records(path):
                    sid = record[0]
                    if sid not in ids:
                        ids[sid] = _key(sid)
                    grouped[ids[sid]].append(record)
            except OSError:
                # A rollover or lock must not cache an incomplete file as empty.
                grouped.clear()
                failed.add(key)
            loaded[key] = grouped
        return loaded[key]

    for path in paths:
        key = _file_key(path, codex=True)
        if key is None:
            continue
        ids = previous.get('files', {}).get(key)
        if ids is None:
            ids = sorted(read(key, path))
        files[key] = ids
        for sid in ids:
            groups[sid].append((key, path))

    for sid, sources in groups.items():
        # A move can change the discovery order of archived and active
        # copies without changing group membership or any of the records.
        group_id = _key((sid, sorted(key for key, _ in sources)))
        counts = previous.get('sessions', {}).get(group_id)
        if counts is None:
            records = (record for key, path in sources for record in read(key, path)[sid])
            counts = _totals(_count_codex(records))
        if not any(key in failed for key, _ in sources):
            sessions[group_id] = counts
        _merge_counts(aggregate, 'codex:' + sid, counts)
    print(f'  Codex 复用 {len(files) - len(loaded)} 个文件，解析 {len(loaded)} 个文件')
    for key in failed:
        del files[key]


def process_codex_session_file(filepath):
    """Compatibility helper for callers parsing one rollout."""
    return process_codex_session_files([filepath])


# === 统计计算 ===

def compute_daily_activity(previous=None, current=None):
    """从所有 JSONL 会话文件重新计算 dailyActivity。
    返回与 stats-cache.json 兼容的 dailyActivity 列表。
    """
    claude_files = find_session_files()
    codex_files = find_codex_session_files()
    if not claude_files and not codex_files:
        return []

    print(f'  Found {len(claude_files)} Claude Code and {len(codex_files)} Codex session files...')

    aggregated = defaultdict(lambda: {'msg': 0, 'tool': 0, 'sids': set()})

    if previous is None:
        previous = {}
    if current is None:
        current = {}
    claude = current['claude'] = {}
    for filepath, is_subagent, parent_sid in claude_files:
        key = _file_key(filepath)
        if key is None:
            continue
        key = _key((key, is_subagent, parent_sid))
        counts = previous.get('claude', {}).get(key)
        if counts is None:
            daily = process_session_file(filepath, is_subagent, parent_sid)
            if daily is None:
                continue
            counts = _totals(daily)
        claude[key] = counts
        _merge_counts(aggregated, parent_sid, counts)

    _indexed_codex(codex_files, previous, current, aggregated)

    result = []
    for date_key in sorted(aggregated.keys()):
        stats = aggregated[date_key]
        result.append({
            'date': date_key,
            'messageCount': stats['msg'],
            'sessionCount': len(stats['sids']),
            'toolCallCount': stats['tool'],
        })

    return result


def update_stats_cache(cache_path=None, *, write=True, index_path=None, rebuild=False):
    """重新计算统计并更新 stats-cache.json。
    返回更新后的 dailyActivity 列表。
    """
    print('[1/3] 按变动会话计算统计数据...')
    started = time.perf_counter()
    cache_file = os.fspath(cache_path or get_stats_cache_path())
    index_path = index_path or _index_path(cache_path)
    if os.path.normcase(os.path.realpath(index_path)) == os.path.normcase(os.path.realpath(cache_file)):
        raise ValueError('统计缓存和扫描索引不能使用同一文件')
    previous = {} if rebuild else _load_index(index_path)
    current = {}
    new_activities = compute_daily_activity(previous, current)
    print(f'  本机统计耗时 {time.perf_counter() - started:.2f} 秒')
    if not new_activities:
        print('  未找到任何活动数据')
        return []

    date_range = f"{new_activities[0]['date']} ~ {new_activities[-1]['date']}"
    total_msgs = sum(a['messageCount'] for a in new_activities)
    total_sessions = sum(a['sessionCount'] for a in new_activities)
    total_tools = sum(a['toolCallCount'] for a in new_activities)
    print(f'  计算完成: {len(new_activities)} 天, {total_msgs} 消息, {total_sessions} 会话, {total_tools} 工具调用')
    print(f'  日期范围: {date_range}')

    # 加载已有缓存并合并
    print('[2/3] 更新缓存...' if write else '[2/3] 合并缓存（只读预览）...')
    existing = load_stats_cache(cache_path)

    if existing and existing.get('dailyActivity'):
        merged = {}
        for a in existing['dailyActivity']:
            merged[a['date']] = a
        for a in new_activities:
            date = a['date']
            if date in merged:
                # 只升不降：保留旧缓存和新计算中的较大值
                merged[date]['messageCount'] = max(
                    merged[date]['messageCount'], a['messageCount'])
                merged[date]['sessionCount'] = max(
                    merged[date]['sessionCount'], a['sessionCount'])
                merged[date]['toolCallCount'] = max(
                    merged[date]['toolCallCount'], a['toolCallCount'])
            else:
                merged[date] = a
        merged_activities = sorted(merged.values(), key=lambda x: x['date'])
    else:
        merged_activities = new_activities

    # 构建/更新缓存
    if existing:
        cache = existing
    else:
        cache = {'version': 7}

    cache['lastComputedDate'] = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    cache['dailyActivity'] = merged_activities

    if write:
        save_stats_cache(cache, cache_path)
        if current != previous or rebuild:
            try:
                save_stats_cache({'version': _INDEX_VERSION, 'index': current,
                                  'digest': _key(current)}, index_path)
            except OSError as e:
                print(f'  无法保存扫描索引，下次重新计算 ({type(e).__name__})')
        print(f'  缓存已更新: {len(merged_activities)} 条记录')

    return merged_activities


# === 上传 ===

def get_machine_id():
    """返回本机标识，优先读取环境变量 SLEEPY_MACHINE_ID，否则使用 hostname"""
    env_id = os.environ.get('SLEEPY_MACHINE_ID')
    if env_id:
        return env_id
    return platform.node()


def upload_stats(server_url, secret, machine_id, activities):
    """上传 dailyActivity 到服务器（携带 machineId）"""
    url = f"{server_url.rstrip('/')}/agent-activity"
    # The shared Claude cache may contain unrelated fields. Only these
    # counters belong in the upload, even on --no-compute.
    fields = ('messageCount', 'sessionCount', 'toolCallCount')
    rows = []
    for item in activities:
        values = {name: item.get(name, 0) for name in fields}
        if _valid_day(item.get('date')) and all(type(v) is int and v >= 0 for v in values.values()):
            rows.append({'date': item['date'], **values})
    if not rows:
        return {'success': False, 'code': 'invalid_activity', 'message': '没有可用的每日统计'}
    payload = {
        "machineId": machine_id,
        "dailyActivity": rows,
    }
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')

    req = urllib.request.Request(
        url,
        data=data,
        headers={'Content-Type': 'application/json', 'X-Admin-Secret': secret},
        method='POST'
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode('utf-8'))
        return result
    except urllib.error.HTTPError as e:
        error_body = e.read().decode('utf-8', errors='replace')
        return {'success': False, 'code': f'HTTP {e.code}', 'message': error_body}
    except urllib.error.URLError as e:
        return {'success': False, 'code': 'connection error', 'message': str(e.reason)}


# === 主流程 ===

def main():
    parser = argparse.ArgumentParser(description='上传 Claude Code / Codex 使用统计到 Sleepy 服务器')
    parser.add_argument('--server', default=os.environ.get('SLEEPY_SERVER_URL', 'http://127.0.0.1:9010'),
                        help='服务器地址（默认读取 SLEEPY_SERVER_URL）')
    parser.add_argument('--secret', default=os.environ.get('SLEEPY_ADMIN_SECRET'),
                        help='管理员密钥（默认读取 SLEEPY_ADMIN_SECRET）')
    parser.add_argument('--days', type=int, default=30,
                        help='仅上传最近 N 天的数据 (默认: 30)')
    parser.add_argument('--no-compute', action='store_true',
                        help='跳过会话文件扫描，直接使用已有缓存上传')
    parser.add_argument('--dry-run', action='store_true',
                        help='仅显示即将上传的数据，不写缓存、不实际发送')
    parser.add_argument('--cache-file', default=None,
                        help='stats-cache.json 路径 (默认自动查找)')
    parser.add_argument('--index-file', help='增量索引路径，默认放在项目根目录，指定缓存时放在该缓存旁')
    parser.add_argument('--rebuild-index', action='store_true', help='忽略索引并重新扫描所有会话')
    args = parser.parse_args()

    if not args.secret and not args.dry_run:
        parser.error('需要 --secret 或环境变量 SLEEPY_ADMIN_SECRET')

    cache_path = args.cache_file

    # === Step 1: 更新 stats-cache.json ===
    if args.no_compute:
        print('[跳过] 统计计算 (--no-compute)')
        cache = load_stats_cache(cache_path)
        if not cache:
            print('错误: 找不到 stats-cache.json，且 --no-compute 下不会自动创建')
            sys.exit(1)
        activities = cache.get('dailyActivity', [])
    else:
        activities = update_stats_cache(cache_path, write=not args.dry_run, index_path=args.index_file,
                                        rebuild=args.rebuild_index)

    if not activities:
        print('没有 dailyActivity 数据，无需上传')
        return

    # === Step 2: 筛选最近 N 天 ===
    cutoff = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime('%Y-%m-%d')
    recent = [a for a in activities if a.get('date', '') >= cutoff]
    if not recent:
        print(f'最近 {args.days} 天内没有活动数据，无需上传')
        return

    date_range = f"{recent[0]['date']} ~ {recent[-1]['date']}" if recent else 'N/A'
    total_msgs = sum(a.get('messageCount', 0) for a in recent)
    total_sessions = sum(a.get('sessionCount', 0) for a in recent)
    total_tool_calls = sum(a.get('toolCallCount', 0) for a in recent)

    print(f'\n[3/3] 准备上传:')
    machine_id = get_machine_id()
    print(f'  机器标识: {machine_id}')
    print(f'  日期范围: {date_range}')
    print(f'  记录数: {len(recent)}')
    print(f'  总消息数: {total_msgs}')
    print(f'  总会话数: {total_sessions}')
    print(f'  总工具调用: {total_tool_calls}')

    if args.dry_run:
        print(f'\n[dry-run] 未实际发送。')
        print(f'将 POST 到: {args.server.rstrip("/")}/agent-activity')
        return

    print(f'\n上传到: {args.server}')
    started = time.perf_counter()
    result = upload_stats(args.server, args.secret, machine_id, recent)
    print(f'  网络上传耗时 {time.perf_counter() - started:.2f} 秒')

    if result.get('success'):
        new = result.get('new', result.get('count', '?'))
        total = result.get('total', '?')
        removed = result.get('removed', 0)
        print(f'[OK] Upload success: {new} new, {total} total stored, {removed} expired cleaned')
    else:
        print(f'[FAIL] Upload failed: {result.get("code", "unknown")} - {result.get("message", "")}')
        sys.exit(1)


if __name__ == '__main__':
    main()
