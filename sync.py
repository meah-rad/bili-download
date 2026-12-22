"""Anonymous Bilibili subscription worker. Container working directory: /app."""
import argparse
import random
import json
import hashlib
import hmac
import os
import logging
import re
import signal
import subprocess
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from yt_dlp import YoutubeDL

LOG = logging.getLogger('bili')
ROOT = Path('rw')
STATE = Path('state')
OPTIONS = dict(quiet=True, noprogress=True, cachedir=False, socket_timeout=30,
               retries=2, fragment_retries=2, extractor_retries=1, ignoreerrors=False)
BV = re.compile(r'BV[0-9A-Za-z]{10}')
VISITOR = None


def uid(value):
    match = re.fullmatch(r'(?:(?:https?://)?space\.bilibili\.com/)?([1-9][0-9]{0,19})(?:[/?#].*)?', str(value).strip())
    if not match:
        raise ValueError(f'无效 UID 或空间地址 {value!r}')
    return match[1]


def settings():
    config = tomllib.loads(Path('config/settings.toml').read_text(encoding='utf-8-sig'))
    raw_users = os.getenv('BILIBILI_UP_UIDS')
    users = [part.strip() for part in raw_users.split(',') if part.strip()] if raw_users is not None else config['uploaders']
    count = config['initial_count']
    at = config['check_at']
    if not isinstance(users, list) or type(count) is not int or not 0 <= count <= 30:
        raise ValueError('uploaders 应为数组，initial_count 应为 0 至 30 的整数')
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', at):
        raise ValueError('check_at 应为 HH:MM')
    return list(dict.fromkeys(map(uid, users))), count, at, ZoneInfo(config['timezone'])


def slot(now, at):
    day = now.date() - timedelta(days=now.strftime('%H:%M') < at)
    return f'{now.tzinfo}/{day}/{at}'


def visitor_session():
    """Create the lightweight anonymous cookie + WBI keys used by public Bili clients."""
    global VISITOR
    if VISITOR and VISITOR[0] > time.time():
        return VISITOR[1], VISITOR[2]
    configured_cookie = os.getenv('BILIBILI_COOKIE', '').strip()
    if configured_cookie:
        nav_response = request_json('https://api.bilibili.com/x/web-interface/nav',
                                    headers={'Referer': 'https://www.bilibili.com/',
                                             'Cookie': configured_cookie})
        nav = (nav_response.get('data') or {}).get('wbi_img') or {}
        if nav_response.get('code') or not nav.get('img_url') or not nav.get('sub_url'):
            raise RuntimeError(f"登录态 WBI 密钥获取失败: {nav_response.get('code')} {nav_response.get('message')}")
        names = ''.join(url.rsplit('/', 1)[-1].split('.', 1)[0]
                        for url in (nav['img_url'], nav['sub_url']))
        table = [46,47,18,2,53,8,23,32,15,50,10,31,58,3,45,35,27,43,5,49,33,9,42,19,29,28,14,39,12,38,41,13,37,48,7,16,24,55,40,61,26,17,0,1,60,51,30,4,22,25,54,21,56,59,6,63,57,62,11,36,20,34,44,52]
        mixin = ''.join(names[index] for index in table if index < len(names))[:32]
        VISITOR = (time.time() + 1800, configured_cookie, mixin)
        return configured_cookie, mixin
    finger = request_json('https://api.bilibili.com/x/frontend/finger/spi',
                          headers={'Referer': 'https://www.bilibili.com/'})
    if finger.get('code') or not finger.get('data', {}).get('b_3'):
        raise RuntimeError(f"匿名指纹接口失败: {finger.get('code')} {finger.get('message')}")
    now = int(time.time())
    key = ''.join(chr(ord(ch) - 1) for ch in 'YhxToH[2q').encode()
    signature = hmac.new(key, f'ts{now}'.encode(), hashlib.sha256).hexdigest()
    ticket_url = ('https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket'
                  f'?key_id=ec02&hexsign={signature}&context%5Bts%5D={now}&csrf=')
    ticket = request_json(ticket_url, data=b'', headers={'Referer': 'https://www.bilibili.com/'})
    data = ticket.get('data') or {}
    nav = data.get('nav') or {}
    ticket_value = data.get('ticket')
    if ticket.get('code') or not ticket_value or not nav.get('img') or not nav.get('sub'):
        raise RuntimeError(f"匿名访客票据失败: {ticket.get('code')} {ticket.get('message')}")
    cookies = (f"buvid3={finger['data']['b_3']}; buvid4={finger['data']['b_4']}; "
               f"bili_ticket={ticket_value}; bili_ticket_expires={now + int(data.get('ttl', 259200))}")
    names = ''.join(url.rsplit('/', 1)[-1].split('.', 1)[0] for url in (nav['img'], nav['sub']))
    table = [46,47,18,2,53,8,23,32,15,50,10,31,58,3,45,35,27,43,5,49,33,9,42,19,29,28,14,39,12,38,41,13,37,48,7,16,24,55,40,61,26,17,0,1,60,51,30,4,22,25,54,21,56,59,6,63,57,62,11,36,20,34,44,52]
    mixin = ''.join(names[index] for index in table if index < len(names))[:32]
    VISITOR = (time.time() + min(int(data.get('ttl', 259200)), 3600), cookies, mixin)
    return cookies, mixin


def request_json(url, data=None, headers=None):
    req = Request(url, data=data, headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*', **(headers or {})})
    with urlopen(req, timeout=25) as response:
        return json.load(response)


def upload_page(mid, page, cookies, mixin):
    x = 1245
    y = 1285
    params = dict(mid=mid, ps=30, tid=0, pn=page, keyword='', order='pubdate',
                  platform='web', web_location=1550101, order_avoided='true',
                  dm_img_list='[{\"x\":' + str(3*x+2*y) + ',\"y\":' + str(4*x-5*y) + ',\"z\":0,\"timestamp\":30,\"type\":0}]',
                  dm_img_str='bm8gd2ViZ2w', dm_cover_img_str='bm8gd2ViZ2w')
    for attempt in range(2):
        params['wts'] = int(time.time())
        safe = {k: ''.join(ch for ch in str(v) if ch not in "!'()*") for k, v in params.items() if k != 'w_rid'}
        canonical = urlencode(sorted(safe.items()))
        params['w_rid'] = hashlib.md5(f'{canonical}{mixin}'.encode()).hexdigest()
        url = 'https://api.bilibili.com/x/space/wbi/arc/search?' + urlencode(params)
        result = request_json(url, headers={'Referer': f'https://space.bilibili.com/{mid}/video',
                                           'Origin': 'https://space.bilibili.com', 'Cookie': cookies})
        if result.get('code') != -352 or attempt == 1:
            break
        time.sleep(1)
    if result.get('code') != 0 or not isinstance(result.get('data'), dict):
        raise RuntimeError(f"投稿列表接口失败: {result.get('code')} {result.get('message')}")
    return result['data']


def dynamic_uploads(mid, cookies=''):
    """Fallback to the public space-dynamic feed, without requiring an account cookie."""
    x = max(round(random.gauss(1245, 5)), 0)
    y = max(round(random.gauss(1285, 5)), 0)
    params = {
        'offset': '', 'host_mid': mid, 'platform': 'web',
        'features': 'itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote',
        'dm_img_list': json.dumps([{
            'x': 3*x + 2*y, 'y': 4*x - 5*y, 'z': 0,
            'timestamp': max(round(random.gauss(30, 5)), 0), 'type': 0,
        }], separators=(',', ':')),
        'dm_img_str': 'bm8gd2ViZ2w', 'dm_cover_img_str': 'bm8gd2ViZ2w',
    }
    url = 'https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?' + urlencode(params)
    result = request_json(url, headers={
        'Referer': f'https://space.bilibili.com/{mid}/',
        **({'Cookie': cookies} if cookies else {}),
    })
    if result.get('code') != 0:
        raise RuntimeError(f"动态接口失败: {result.get('code')} {result.get('message')}")
    found = []
    for post in (result.get('data') or {}).get('items') or []:
        if post.get('type') != 'DYNAMIC_TYPE_AV':
            continue
        modules = post.get('modules') or {}
        if (modules.get('module_tag') or {}).get('text') == '置顶':
            continue
        archive = ((modules.get('module_dynamic') or {}).get('major') or {}).get('archive') or {}
        bv = archive.get('bvid')
        if bv and BV.fullmatch(bv) and bv not in found:
            found.append(bv)
    if not found:
        raise RuntimeError('动态第一页没有可用的视频投稿')
    return found


def archive_search_uploads(mid, cookies='', previous=None):
    """Fallback to the public archive-search endpoint; fetch pages only to checkpoint."""
    found = []
    previous = previous or set()
    for page in range(1, 11):
        params = {'mid': mid, 'keywords': '', 'ps': 30, 'pn': page, 'orderby': 'senddate'}
        url = 'https://api.bilibili.com/x/series/recArchivesByKeywords?' + urlencode(params)
        result = request_json(url, headers={
            'Referer': f'https://space.bilibili.com/{mid}/',
            **({'Cookie': cookies} if cookies else {}),
        })
        if result.get('code') != 0:
            raise RuntimeError(f"投稿搜索接口失败: {result.get('code')} {result.get('message')}")
        archives = (result.get('data') or {}).get('archives') or []
        for item in archives:
            bv = item.get('bvid')
            if bv and BV.fullmatch(bv):
                found.append(bv)
                if bv in previous:
                    return found
        if not archives or len(archives) < 30 or not previous:
            return found
    return found


def browser_uploads(mid):
    """Last-resort read of the public space page in Chromium; never signs in or solves CAPTCHAs."""
    from playwright.sync_api import sync_playwright

    target = f'https://space.bilibili.com/{mid}/video'
    api_path = '/x/space/wbi/arc/search'
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=['--no-sandbox'])
        try:
            context = browser.new_context(locale='zh-CN')
            configured_cookie = os.getenv('BILIBILI_COOKIE', '').strip()
            if configured_cookie:
                parsed = []
                for pair in configured_cookie.split(';'):
                    name, sep, value = pair.strip().partition('=')
                    if sep and name:
                        parsed.append({'name': name, 'value': value,
                                       'domain': '.bilibili.com', 'path': '/'})
                if parsed:
                    context.add_cookies(parsed)
            page = context.new_page()
            predicate = lambda response: (api_path in response.url
                                           and response.request.method == 'GET')
            with page.expect_response(predicate, timeout=20_000) as pending:
                try:
                    page.goto(target, wait_until='domcontentloaded', timeout=25_000)
                except Exception as error:
                    # Navigation can continue after the page has already issued the list request.
                    LOG.debug('UID %s public page navigation ended early: %s', mid, error)
            response = pending.value
            if response.status != 200:
                raise RuntimeError(f'浏览器读取投稿列表返回 HTTP {response.status}')
            result = response.json()
            if result.get('code') != 0 or not isinstance(result.get('data'), dict):
                raise RuntimeError(f"浏览器投稿列表失败: {result.get('code')} {result.get('message')}")
            entries = result['data'].get('list', {}).get('vlist') or []
            return [item['bvid'] for item in entries
                    if item.get('bvid') and BV.fullmatch(item['bvid'])]
        finally:
            browser.close()


def uploads(mid, previous):
    """Try independent public feeds, retaining useful source-specific errors."""
    errors = []
    cookies, mixin = '', ''
    try:
        cookies, mixin = visitor_session()
    except Exception as error:
        errors.append(f'访客会话: {error}')
        LOG.warning('%s 匿名会话暂不可用，继续尝试备用公开接口', mid)

    if cookies and mixin:
        try:
            found = []
            for page in range(1, 11):
                data = upload_page(mid, page, cookies, mixin)
                archives = data.get('list', {}).get('vlist') or []
                for item in archives:
                    bv = item.get('bvid')
                    if bv and BV.fullmatch(bv):
                        found.append(bv)
                        if previous and bv in previous:
                            return found
                if not archives:
                    if page == 1:
                        raise RuntimeError('WBI 投稿列表为空')
                    break
                if len(archives) < 30 or not previous:
                    break
            if found:
                return found
        except Exception as error:
            errors.append(f'WBI 投稿列表: {error}')
            LOG.warning('%s WBI 投稿列表不可用，尝试动态接口: %s', mid, error)

    try:
        found = dynamic_uploads(mid, cookies)
        LOG.info('%s 投稿列表由动态备用接口取得 (%d 条)', mid, len(found))
        return found
    except Exception as error:
        errors.append(f'动态投稿列表: {error}')
        LOG.warning('%s 动态备用接口不可用，尝试投稿搜索: %s', mid, error)

    try:
        found = archive_search_uploads(mid, cookies, previous)
        if found or not previous:
            LOG.info('%s 投稿列表由搜索备用接口取得 (%d 条)', mid, len(found))
            return found
        raise RuntimeError('搜索结果为空，但已有投稿检查点')
    except Exception as error:
        errors.append(f'投稿搜索: {error}')
        LOG.warning('%s 投稿搜索接口不可用，最后尝试公开页面: %s', mid, error)

    try:
        found = browser_uploads(mid)
        if not found and previous:
            raise RuntimeError('公开页面列表为空，但已有投稿检查点')
        LOG.info('%s 投稿列表由公开页面取得 (%d 条)', mid, len(found))
        return found
    except Exception as error:
        errors.append(f'公开页面: {error}')

    raise RuntimeError('所有匿名投稿接口均不可用；' + '；'.join(errors))

def details(bv):
    url = f'https://api.bilibili.com/x/web-interface/view?bvid={bv}'
    headers = {'Referer': f'https://www.bilibili.com/video/{bv}/'}
    if cookie := os.getenv('BILIBILI_COOKIE', '').strip():
        headers['Cookie'] = cookie
    result = request_json(url, headers=headers)
    if result['code'] in (-404, 62002):
        return None
    if result['code'] or result.get('data', {}).get('bvid') != bv:
        raise RuntimeError(f"无法获取视频详情 {result.get('code')} {result.get('message')}")
    return result['data']

def restricted(info):
    if info is None:
        return '视频已失效或不可见'
    if info.get('state') != 0:
        return '未公开'
    for flag in ('is_upower_exclusive', 'is_upower_preview', 'is_upower_exclusive_with_qa',
                 'is_upower_play', 'is_chargeable_season', 'is_preview'):
        if info.get(flag):
            return f'充电、付费或试看 ({flag})'
    rights = info['rights']
    for flag in ('pay', 'ugc_pay', 'ugc_pay_preview', 'arc_pay', 'movie'):
        if rights.get(flag):
            return f'付费或影视内容 ({flag})'
    if 'is_upower_exclusive' not in info or 'pay' not in rights:
        raise ValueError('缺少关键付费标记，暂停下载')
    if rights.get('download') != 1:
        return '未开放下载'
    return None


def verify(path, expected):
    probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                            'format=duration:stream=codec_type', '-of', 'json', str(path)],
                           check=True, capture_output=True, timeout=60)
    media = json.loads(probe.stdout)
    duration = float(media['format']['duration'])
    if not any(s['codec_type'] == 'video' for s in media['streams']):
        raise ValueError('文件缺少视频流')
    if expected <= 0 or duration <= 0 or duration + 2 < expected:
        raise ValueError(f'疑似试看或不完整文件 {duration:.1f}/{expected} 秒')


def write_cookiefile(cookie):
    """Write optional cookies in Netscape format, scoped to bilibili.com only."""
    if not cookie:
        return None
    STATE.mkdir(exist_ok=True)
    path = STATE / 'bilibili.cookies.txt'
    lines = ['# Netscape HTTP Cookie File']
    for pair in cookie.split(';'):
        name, sep, value = pair.strip().partition('=')
        if not sep or not name or any(ch in name + value for ch in '\t\r\n'):
            continue
        lines.append(f'.bilibili.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}')
    if len(lines) == 1:
        raise ValueError('BILIBILI_COOKIE 中没有可用 Cookie 项')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return str(path)


def download(mid, info):
    bv = info['bvid']
    pages = info['pages']
    if not pages or len(pages) != info['videos']:
        raise ValueError('分 P 信息不完整')
    folder = ROOT / mid
    folder.mkdir(parents=True, exist_ok=True)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', info['title']).strip(' .')
    title = title.encode()[:160].decode(errors='ignore')
    date = datetime.fromtimestamp(info['pubdate'], ZoneInfo('Asia/Shanghai')).date()
    for page in pages:
        n = int(page['page'])
        key = f'{bv}_P{n:02}'
        if any(folder.glob(f'*_{key}.mp4')):
            continue  # Already published before a restart or another part failed.
        work = folder / '.tmp' / key
        work.mkdir(parents=True, exist_ok=True)
        output = work / 'video.mp4'
        params = dict(OPTIONS, noplaylist=True, format='bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]',
                      merge_output_format='mp4', outtmpl=str(work / 'video.%(ext)s'))
        if cookie := os.getenv('BILIBILI_COOKIE', '').strip():
            params['cookiefile'] = write_cookiefile(cookie)
        with YoutubeDL(params) as ydl:
            ydl.extract_info(f'https://www.bilibili.com/video/{bv}/?p={n}', download=True)
        try:
            verify(output, int(page['duration']))
        except Exception:
            output.unlink(missing_ok=True)
            raise
        target = folder / f'{date}_{title}_{key}.mp4'
        output.replace(target)
        if not any(work.iterdir()):
            work.rmdir()
        LOG.info('已保存 %s', target)


def save(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def sync_user(mid, count, preview):
    path = STATE / f'{mid}.json'
    old = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    before = set(old.get('recent', []))
    started = int(time.time())
    pending = dict(old.get('pending', {}))
    ok = True
    try:
        current = uploads(mid, before)
        if not current and before:
            raise ValueError('列表意外为空，保留原进度')
    except Exception as error:
        LOG.error('%s 读取投稿失败，保留进度，下次检查重试。%s', mid, error)
        return False
    # Only use the date fallback when the previous checkpoint has disappeared.
    cutoff = old['checked'] - 86400 if old and before.isdisjoint(current) else 0
    for bv in current:
        if bv in before:
            break
        pending.setdefault(bv, cutoff)
    remaining = None if old else count
    LOG.info('UID %s  检查 %d 条候选投稿', mid, len(pending) if remaining != 0 else 0)
    for bv, cutoff in list(pending.items()):
        if remaining == 0:
            del pending[bv]
            continue
        try:
            info = details(bv)
            reason = restricted(info)
            if reason or info['pubdate'] < cutoff:
                LOG.info('跳过 %s  %s', bv, reason or '早于订阅范围')
                del pending[bv]
                continue
            LOG.info('%s %s  %s  %s', '计划下载' if preview else '开始下载', bv,
                     info['owner']['name'], info['title'])
            if not preview:
                download(mid, info)
            del pending[bv]
        except Exception as error:
            LOG.error('%s %s 失败，下次重试。%s', mid, bv, error)
            ok = False
        if remaining is not None:
            remaining -= 1
    if not preview:
        save(path, dict(recent=current[:30], checked=started, pending=pending))
    return ok


def run(mode, override, config=None):
    import fcntl  # Linux container. One writer, including manual runs.
    users, count, at, tz = config or settings()
    users = override or users
    if not users:
        if mode != 'serve':
            LOG.warning('请先填写 config/settings.toml 中的 uploaders 或 BILIBILI_UP_UIDS')
        return True
    STATE.mkdir(exist_ok=True)
    with (STATE / '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if mode != 'serve':
                LOG.warning('已有同步任务在执行')
            return False
        schedule = STATE / 'schedule.json'
        raw = json.loads(schedule.read_text(encoding='utf-8')) if schedule.exists() else {}
        # Migrate the previous format, which stored only UID -> daily slot.
        if isinstance(raw.get('last'), dict):
            state = raw
        else:
            state = {'last': {}, 'failures': {}, 'retry_after': {}}
        state.setdefault('last', {})
        state.setdefault('failures', {})
        state.setdefault('retry_after', {})
        period = slot(datetime.now(tz), at)
        ok = True
        for mid in users:
            now = int(time.time())
            retry_after = int(state['retry_after'].get(mid, 0))
            if mode == 'serve' and retry_after > now:
                continue
            if mode == 'serve' and state['last'].get(mid) == period:
                continue
            try:
                succeeded = sync_user(mid, count, mode == 'preview')
            except Exception:
                LOG.exception('UID %s 同步失败', mid)
                succeeded = False
            if not succeeded:
                ok = False
            if mode != 'preview':
                if succeeded:
                    state['last'][mid] = period
                    state['failures'].pop(mid, None)
                    state['retry_after'].pop(mid, None)
                else:
                    failures = int(state['failures'].get(mid, 0)) + 1
                    state['failures'][mid] = failures
                    # 15m, 30m, 1h, 2h ... capped at 6h to avoid hammering risk controls.
                    delay = min(6 * 3600, 15 * 60 * (2 ** min(failures - 1, 5)))
                    state['retry_after'][mid] = now + delay
                    LOG.warning('UID %s 将在约 %d 分钟后自动重试（连续失败 %d 次）',
                                mid, delay // 60, failures)
                save(schedule, state)
            LOG.info('UID %s 本轮检查结束', mid)
        return ok

def main():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S %z',
    )
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['serve', 'once', 'preview'], nargs='?', default='serve')
    parser.add_argument('users', type=uid, nargs='*')
    args = parser.parse_args()
    if args.mode != 'serve':
        return 0 if run(args.mode, args.users) else 1
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    last_config = None
    while True:
        try:
            config = settings()
            if last_config != config:
                users, _, at, tz = config
                LOG.info('已加载 %d 个订阅，每天 %s %s 检查。新增 UID 立即检查。', len(users), at, tz)
                last_config = config
            run('serve', args.users, config)
        except Exception:
            LOG.exception('执行失败，稍后重新加载')
        time.sleep(30)


if __name__ == '__main__':
    raise SystemExit(main())




