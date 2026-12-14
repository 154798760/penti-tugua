# -*- coding: utf-8 -*-
"""每日自动更新入口（GitHub Actions 调用）：
1) 抓列表页取最新 id；列表页故障时按 id 向后兜底探测正文期；
2) 已收录则无更新退出；3) 抓新期并入 _raw.json；
4) 重建 data.json 与 index.html（保留最近 30 天）。
容错：任何单期/列表失败都不中断整体流程，不把 workflow 标红；现有数据保留，次日重试。
"""
import datetime, html as _html, io, json, os, re, subprocess, sys, time
import urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__)) + '/'
RAW = BASE + '_raw.json'
LIST_URL = 'https://www.dapenti.com/blog/blog.asp?subjectid=70&name=xilei'
ISSUE_URL = 'https://www.dapenti.com/blog/more.asp?name=xilei&id=%s'
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
BODY_RE = re.compile(r'【喷嚏图卦(\d{6,8})】')
RETRY_STATUSES = {500, 502, 503, 504, 429}
PROBE_MAX_OFF = 130  # 兜底向后探测的 id 跨度


def get(url, retries=3):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in RETRY_STATUSES:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1))
    raise last


def dec(t):
    return _html.unescape(t or '')


def parse_seg(seg):
    """按 <p> 序列解析一段条目；微博作者段（个人主页链接）开启新组，拆成多条。
    话题标签（weibo?q=）不是作者，不拆分。<br> 转真实换行，保留原文排版。"""
    seg2 = re.sub(r'<br\s*/?>', '\n', seg)
    ps = re.findall(r'<p[^>]*>(.*?)</p>', seg2, re.S)
    groups = []
    cur = None
    for t in ps:
        inner = re.sub(r'<[^>]+>', '', t).strip()
        a = re.search(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', t, re.S)
        href = a.group(1) if a else ''
        atext = dec(re.sub(r'<[^>]+>', '', a.group(2))).strip() if a else ''
        is_author = a and atext and len(atext) <= 6 and not re.search(r'[\d，。！？、：:；;#]', atext) \
            and ('weibo.com/u/' in href or 'm.weibo.cn/u/' in href)
        if is_author:
            cur = {'author': atext, 'texts': [], 'imgs': []}
            groups.append(cur)
            continue
        if cur is None:
            cur = {'author': '', 'texts': [], 'imgs': []}
            groups.append(cur)
        inner = dec(inner)
        if inner:
            cur['texts'].append(inner)
        cur['imgs'] += re.findall(r'<img[^>]+src="([^"]+)"', t)
    return groups


def fetch_issue(iid):
    html = get(ISSUE_URL % iid).decode('gb2312', errors='replace')
    m = re.search(r'<title>([^<]+)</title>', html)
    title = (m.group(1).strip() if m else '').rstrip(' -_')
    start = html.find('每天一图卦')
    if start < 0:
        start = html.find('一图卦')
    # 页脚"来源：喷嚏网"取最后一次出现（条目标题里可能带"（来源：xxx）"）
    end = html.rfind('来源：')
    if start < 0 or end < 0 or end <= start:
        return {'id': iid, 'title': title, 'items': [], 'raw_len': len(html)}
    body = html[start:end]
    parts = re.split(r'【(\d+)】', body)
    items = []
    for k in range(1, len(parts) - 1, 2):
        n = int(parts[k])
        seg = parts[k + 1]
        added = False
        for g in parse_seg(seg):
            added = True
            plain = g['author'] or ''
            for t in g['texts']:
                if t.strip():
                    plain = t.strip()
                    break
            if not plain:
                all_text = re.sub(r'<[^>]+>', ' ', seg)
                lines = [ln.strip() for ln in re.split(r'[\n\r]', all_text) if ln.strip()]
                plain = dec(lines[0]) if lines else ''
            body_text = '\n'.join(g['texts'])
            body_text = body_text.strip()[:6000]
            items.append({'n': n, 'title': dec(plain), 'body': body_text, 'imgs': g['imgs'], 'author': g['author']})
        if not added:
            # 该条被 <br>/<img> 拆散成不完整 <p> 时，退回按纯文本兜底，避免整条丢失
            plain_all = dec(re.sub(r'<[^>]+>', '\n', seg))
            lines = [ln.strip() for ln in plain_all.splitlines() if ln.strip()]
            items.append({'n': n, 'title': lines[0] if lines else '',
                          'body': '\n'.join(lines)[:6000],
                          'imgs': re.findall(r'<img[^>]+src="([^"]+)"', seg), 'author': ''})
    return {'id': iid, 'title': title, 'items': items}


def list_latest_ids():
    """列表页取最新期 id；故障时返回空列表走兜底探测。"""
    try:
        html = get(LIST_URL).decode('gb2312', errors='replace')
        ids = []
        for i in re.findall(r'more\.asp\?name=xilei&id=(\d+)', html):
            if i not in ids:
                ids.append(i)
        return ids
    except Exception as e:
        print('列表页暂不可用，改用 id 兜底探测:', repr(e)[:80])
        return []


def probe_future_ids(raw):
    """列表页不可用时，从已收录最新 id 向后扫描，找出未收录的正文期。"""
    latest = max((int(k) for k in raw), default=0)
    found = []
    for off in range(1, PROBE_MAX_OFF + 1):
        iid = str(latest + off)
        if iid in raw:
            continue
        try:
            html = get(ISSUE_URL % iid, retries=1).decode('gb2312', errors='replace')
            m = re.search(r'<title>([^<]+)</title>', html)
            t = m.group(1).strip() if m else ''
            if BODY_RE.search(t):
                found.append(iid)
        except Exception:
            continue
    return found


def issue_date(raw, iid):
    m = BODY_RE.search(raw[iid].get('title') or '')
    if not m:
        return None
    s = m.group(1)
    if len(s) == 7:  # 个别期标题少一位数字（如 2261019）
        for i in range(1, 8):
            t = s[:i] + '0' + s[i:]
            if t[:4].isdigit() and 1 <= int(t[4:6]) <= 12 and 1 <= int(t[6:8]) <= 31:
                s = t
                break
    try:
        return datetime.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def probe_gap_ids(raw):
    """已收录期之间存在日期空档时，扫描相邻 id 之间漏掉的正文期（id 早于最新期的情况）。"""
    dated = sorted(((issue_date(raw, k) or datetime.date(1970, 1, 1)), int(k)) for k in raw)
    found = []
    for (d1, i1), (d2, i2) in zip(dated, dated[1:]):
        if (d2 - d1).days <= 1 or i2 - i1 <= 1:
            continue
        for iid in range(i1 + 1, i2):
            sid = str(iid)
            if sid in raw:
                continue
            try:
                html = get(ISSUE_URL % sid, retries=1).decode('gb2312', errors='replace')
                m = re.search(r'<title>([^<]+)</title>', html)
                t = m.group(1).strip() if m else ''
                if BODY_RE.search(t):
                    found.append(sid)
            except Exception:
                continue
    return found


def main():
    raw = {}
    if os.path.exists(RAW):
        with io.open(RAW, encoding='utf-8') as f:
            raw = json.load(f)

    ids = list_latest_ids()
    candidates = [i for i in ids if i not in raw]
    if not candidates:
        candidates = probe_future_ids(raw)
    if not candidates:
        candidates = probe_gap_ids(raw)

    if not candidates:
        print('already up to date')
        return

    new_count = 0
    for iid in candidates:
        try:
            issue = fetch_issue(iid)
            if not issue['items']:
                print('skip empty issue', iid)
                continue
            raw[iid] = issue
            new_count += 1
            print('fetched', iid, issue['title'][:50], 'items:', len(issue['items']))
        except Exception as e:
            print('fetch failed', iid, repr(e)[:80])

    if new_count == 0:
        print('no new issue saved; keep current data')
        return

    with io.open(RAW, 'w', encoding='utf-8') as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)

    # 纯图条目 OCR（Actions 环境已装 tesseract；缺 tesseract 时自动跳过）
    try:
        subprocess.check_call([sys.executable, os.path.join(BASE, '_ocr.py')])
    except Exception as e:
        print('ocr skipped:', e)
    subprocess.check_call([sys.executable, os.path.join(BASE, '_build.py')])
    subprocess.check_call([sys.executable, os.path.join(BASE, '_render.py')])
    print('updated OK, new issues:', new_count)


if __name__ == '__main__':
    main()
