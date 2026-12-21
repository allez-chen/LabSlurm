import re, hmac, hashlib, time, sys, secrets, collections, threading

_SIGNING_KEY = secrets.token_bytes(32)
from urllib.parse import urlsplit
import lab_notice_jobs as jobs, lab_notice_settings as settings, lab_notice_state as state, lab_notice_ui as ui
import lab_notice_disk as disk
import lab_direct_warning

# Keep only anonymous member digests, never account names or job payloads.
# A click on an older page must not hide a newer completion or retry.
_batches = collections.OrderedDict()
_batch_lock = threading.Lock()


def batch_token(scope, csrf, rows):
    members = tuple(sorted((row['id'][1:41], row.get('until')) for row in rows))
    rid = state.digest([scope, 'batch', members])[:40]
    with _batch_lock:
        _batches[rid] = members
        _batches.move_to_end(rid)
        if len(_batches) > 256:
            _batches.popitem(last=False)
    return signed(scope, csrf, 'g', rid)


def signed(scope, csrf, mode, rid):
    mac = hmac.new(
        _SIGNING_KEY, (csrf + '|' + scope + mode + rid).encode(), hashlib.sha256
    ).hexdigest()[:32]
    return mode + rid + mac


def concise(scope, csrf, rows):
    cards = []
    tasks = []
    disks = []
    for row in rows:
        if row.get('job'):
            tasks.append(row)
        elif row.get('dismiss') == '暂时忽略':
            disks.append(row)
        else:
            cards.append(row)
    if len(disks) > 1:
        names = '、'.join(x['title'].split(' 系统盘')[0] for x in disks)
        cards.append(
            dict(
                id=batch_token(scope, csrf, disks),
                kind='error' if any(x['kind'] == 'error' for x in disks) else 'warn',
                title=f'{len(disks)} 台服务器的主目录占用偏高',
                detail=names + ' · 请及时清理缓存或迁移大文件。',
                href='/account/disk',
                cta='查看占用',
                dismiss='暂时忽略',
            )
        )
    else:
        cards.extend(disks)
    if len(tasks) == 1 and tasks[0].get('until'):
        tasks[0] = dict(tasks[0], id=batch_token(scope, csrf, tasks))
    if len(tasks) <= 1:
        return cards + tasks
    counts = collections.Counter(x['group'] for x in tasks)
    parts = []
    for status, label in [('failed', '失败'), ('done', '完成'), ('cancel', '取消')]:
        if counts[status]:
            unit = '个任务' if not parts else '个'
            parts.append(f"{counts[status]} {unit}{label}")
    resources = []
    for prefix, name in [('gpu-', '显存'), ('ram-', '内存')]:
        total = len({x['job'] for x in tasks if x['group'].startswith(prefix)})
        if total:
            resources.append(f'{total} 个任务需检查{name}')
    reviews = sum(bool(x.get('ram_review')) for x in tasks)
    if reviews:
        resources.append(f'{reviews} 个已完成任务可复核主机内存预留')
    title = '，'.join(parts) if parts else '，'.join(resources)
    tone = (
        'error' if counts['failed'] or counts['ram-oom'] else 'warn' if resources else 'info' if counts['cancel'] else 'ok'
    )
    cards.append(
        dict(
            id=batch_token(scope, csrf, tasks),
            kind=tone,
            title=title,
            detail='，'.join(resources) if parts else '',
            href='/account?events=recent#job-history',
            cta='查看记录',
            dismiss='忽略',
        )
    )
    return cards


def recent_history(sess, api, history):
    # Only existing entries in this session's private history can be shown.
    scope = state.owner(sess, api)
    if not scope:
        return []
    hidden = state.snapshot().get(scope, {})
    own = {(str(r['id']), r.get('submitted')): r for r in history}
    chosen = {}
    for x in jobs.build(sess, api):
        job = (x['job'], x.get('submitted'))
        if job not in own or state.digest([scope, x['id']])[:40] in hidden:
            continue
        row = chosen.setdefault(job, dict(own[job]))
        if x.get('ram_review'):
            row.setdefault('advice', []).append(x['detail'])
        elif not x.get('ended'):
            row.setdefault('advice', []).append(x['title'].split(' ', 2)[-1] + '。' + x['detail'])
    return list(chosen.values())


def token(scope, csrf, key):
    mode = 'p' if key.startswith(('email-', 'servers-')) else 'd' if key.startswith('disk-') else 'e'
    rid = state.digest([scope, key])[:40]
    return signed(scope, csrf, mode, rid)


def dismiss(sess, form, api):
    if not sess or not sess.get('is_personal'):
        return 401
    csrf = sess.get('csrf', '')
    if not csrf or not hmac.compare_digest(csrf.encode(), form.get('csrf', '').encode()):
        return 403
    val = form.get('id', '')
    if not re.fullmatch('[pegd][a-f0-9]{72}', val):
        return 400
    scope = state.owner(sess, api)
    if not scope:
        return 403
    expected = hmac.new(
        _SIGNING_KEY, (csrf + '|' + scope + val[:41]).encode(), hashlib.sha256
    ).hexdigest()[:32]
    if not hmac.compare_digest(expected, val[41:]):
        return 403
    rid = val[1:41]
    if val[0] == 'g':
        with _batch_lock:
            members = _batches.get(rid)
        if not members:
            return 409
    else:
        members = ((rid, None),)
    expiry = 0 if val[0] == 'p' else int(time.time()) + 7 * 86400
    state.merge({scope: {key: expiry if until is None else until for key, until in members}})
    return 200


def render(sess, path, api):
    alerts = []
    direct = ()
    try:
        scope = state.owner(sess, api)
        if scope and sess.get('csrf'):
            try:
                direct = lab_direct_warning.cards(sess, api)
            except Exception as exc:
                print('direct warning unavailable', type(exc).__name__, file=sys.stderr)
            hidden = state.snapshot().get(scope, {})
            for provider in (settings, jobs):
                try:
                    for row in provider.build(sess, api):
                        url = urlsplit(row['href'])
                        if url.path == urlsplit(path).path and url.path in (
                            '/account/email',
                            '/account/servers',
                            '/account/disk',
                        ):
                            continue
                        ident = token(scope, sess['csrf'], row['id'])
                        if ident[1:41] in hidden:
                            continue
                        if ident[0] == 'd':
                            row = dict(row, dismiss='暂时忽略')
                        alerts.append(dict(row, id=ident))
                except Exception as e:
                    print(
                        'notice provider skipped', provider.__name__, type(e).__name__, file=sys.stderr
                    )
            alerts = concise(scope, sess['csrf'], alerts)
            alerts.sort(
                key=lambda item: {'error': 0, 'warn': 1, 'info': 2, 'ok': 3}.get(item['kind'], 4)
            )
            try:
                disk.schedule(sess, api)
            except Exception as exc:
                print('notice home summary unavailable', type(exc).__name__, file=sys.stderr)
    except Exception as e:
        print('notices unavailable', type(e).__name__, file=sys.stderr)
    return ui.render(sess, path, alerts, direct=direct)
