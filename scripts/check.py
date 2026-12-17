#!/usr/bin/env python3
"""公開前チェック。index.html と README.md の食い違いや古い情報を探す。ファイルは書き換えない。

  python3 scripts/check.py            すべて確認（ネット接続が必要）
  python3 scripts/check.py --offline  ネットを使わない項目だけ

終了コード: 0 = 問題なし / 1 = NG あり / 2 = NG はないが確認できなかった項目あり
"""
import html
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))
UA = {'User-Agent': 'harbor-guide-check/1.0'}

PIN_LIMIT_M = 200        # 番地まで特定できた住所とピンの許容差
PIN_LIMIT_ROUGH_M = 500  # 「丁目」までしか特定できない住所の許容差
WALK_M_PER_MIN = 80      # 徒歩1分 = 80m、端数切り上げ
WALK_LIMIT_MIN = 1       # 徒歩分数の許容差
# 読みがながなくても検索に困らない漢字
KANJI_OK = re.compile('本店|店|肉|鴨|燻製|系列')

results = []  # (状態, 項目, 説明)


def report(title, problems, ok, state='NG'):
    """problems が空なら OK、あれば 1 件ずつ state として記録する"""
    if problems:
        results.extend((state, title, p) for p in problems)
    else:
        results.append(('OK', title, ok))


def text(fragment):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', fragment))).strip()


def get_json(url):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                return json.load(r)
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def meters(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2)
    return 2 * 6371000 * math.asin(math.sqrt(h))


def git(*args):
    return subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True, text=True).stdout.strip()


# ---------- 読み取り ----------

def load_shops(page):
    """地図用の shops 配列"""
    body = re.search(r'const shops = \[(.*?)\n  \];', page, re.S)[1]
    shops = []
    for line in re.findall(r'\{ name:.*\}', body):
        f = dict(re.findall(r"(\w+):'([^']*)'", line))
        f['pos'] = tuple(float(re.search(k + r':([\d.]+)', line)[1]) for k in ('lat', 'lng'))
        shops.append(f)
    return shops


def load_cards(page):
    """店舗カード"""
    cards = []
    for sec in re.findall(r'<section class="section" id="[^"]+">.*?</section>', page, re.S):
        area = re.search(r'id="([^"]+)"', sec)[1]
        for c in re.findall(r'<article class="shop-card">(.*?)</article>', sec, re.S):
            addr = re.search(r'住所</span>\s*<span class="info-value">(.*?)<a ', c, re.S)
            cards.append({
                'area': area,
                'en': text(re.search(r'card-name-en">(.*?)</p>', c, re.S)[1]),
                'jp': text(re.search(r'card-name-jp">(.*?)</p>', c, re.S)[1]),
                'addr': text(addr[1]) if addr else '',
                'links': [html.unescape(u) for u in re.findall(r'href="(https?://[^"]+)"', c)],
                'chips': [text(x) for x in re.findall(r'<span class="stat-chip[^"]*">(.*?</span>.*?)</span>', c, re.S)],
            })
    return cards


def pair(shops, cards):
    """地図とカードで店名の表記が少し違うので、同じエリア内で単語が含まれるものを対にする"""
    def words(name):
        return set(re.findall(r'[A-Z0-9]+', re.sub(r'（.*?）', '', name).upper()))
    rest, pairs, missing = list(cards), [], []
    # 単語の多い店名から決める（THRASH ZONE より THRASH ZONE BREW LAB を先に）
    for s in sorted(shops, key=lambda s: -len(words(s['name']))):
        hit = [c for c in rest if c['area'] == s['id'] and words(s['name']) <= words(c['en'])]
        if hit:
            best = min(hit, key=lambda c: len(words(c['en'])))
            rest.remove(best)
            pairs.append((s, best))
        else:
            missing.append(s)
    return pairs, missing, rest


# ---------- ネットを使わない確認 ----------

def check_counts(page, readme, shops, cards):
    n = len(cards)
    found = {
        '地図の shops 配列': len(shops),
        'meta description': re.search(r'<meta name="description"[^>]*?(\d+)店舗', page),
        'トップのリード文': re.search(r'class="hero-lead">.*?全(\d+)店舗', page),
        'README.md': re.search(r'^全(\d+)店舗', readme, re.M),
    }
    bad = []
    for place, v in found.items():
        v = int(v[1]) if isinstance(v, re.Match) else v
        if v is None:
            bad.append(f'{place} に店舗数の表記が見つかりません')
        elif v != n:
            bad.append(f'{place} は {v}、店舗カードは {n} 枚')
    report('店舗数', bad, f'5か所とも {n}')


def check_pairs(missing, rest, count):
    report('カードと地図の対応',
           [f'{s["name"]} は地図にあるがカードがない（またはエリアが違う）' for s in missing]
           + [f'{c["en"]} はカードにあるが地図にない（またはエリアが違う）' for c in rest],
           f'{count}店すべて一致')


def check_date(page):
    m = re.search(r'最終更新: (\d+)年(\d+)月(\d+)日', page)
    if not m:
        return report('最終更新日', ['フッターに最終更新日が見つかりません'], '')
    shown = '%04d-%02d-%02d' % tuple(map(int, m.groups()))
    if git('status', '--porcelain', '--', 'index.html'):
        want, why = datetime.now(JST).strftime('%Y-%m-%d'), 'index.html に未コミットの変更があるので今日の日付'
    else:
        want, why = git('log', '-1', '--format=%cs', '--', 'index.html'), 'index.html の最後のコミット日'
    report('最終更新日', [] if shown == want else [f'表示は {shown}、正しくは {want}（{why}）'], shown)


def check_walk_text(page, pairs):
    bad, by_area = [], {}
    for s, c in pairs:
        m = re.fullmatch(r'徒歩約(\d+)分', s['walk'])
        if not m:
            continue  # 駅からの分数で載せている店
        by_area.setdefault(s['id'], []).append(int(m[1]))
        chip = next((x for x in c['chips'] if '🚶' in x), '')
        if s['walk'] not in chip:
            bad.append(f'{s["name"]}: 地図は「{s["walk"]}」、カードは「{chip or "表記なし"}」')
    for area, mins in by_area.items():
        head = re.search(rf'id="{area}">.*?walk-range">(.*?)</span>', page, re.S)[1]
        m = re.search(r'(\d+)(?:〜(\d+))?分', head)
        lo, hi = int(m[1]), int(m[2] or m[1])
        # 駅からの分数で載せている店が端になることもあるので、3分までの余裕は許す
        if not (lo <= min(mins) <= lo + 3 and hi - 3 <= max(mins) <= hi):
            bad.append(f'{area} の見出しは「{head}」、店の分数は {min(mins)}〜{max(mins)}分')
    report('徒歩分数の表記', bad, '地図・カード・エリア見出しが一致')


def check_pins_overlap(shops):
    bad = [f'{a["name"]} と {b["name"]} のピンが重なって片方が押せません'
           for i, a in enumerate(shops) for b in shops[i + 1:] if meters(a['pos'], b['pos']) < 8]
    report('ピンの重なり', bad, 'なし')


def check_wording(page, readme):
    bad = []
    for name, body in (('index.html', page), ('README.md', readme)):
        for i, line in enumerate(body.splitlines(), 1):
            if re.search('(?<!樽)生クラフトビール', line):
                bad.append(f'{name}:{i} 「生クラフトビール」→「樽生」か「タップ」に')
    report('言葉づかい', bad, '「生クラフトビール」なし')


def check_readings(page, cards):
    block = re.search(r'const READINGS = \{(.*?)\};', page, re.S)
    if not block:
        return report('検索の読みがな', ['READINGS が見つかりません'], '')
    keys = sorted(re.findall(r"'([^']+)':", block[1]), key=len, reverse=True)
    bad = []
    for c in cards:
        left = c['jp']
        for k in keys:
            left = left.replace(k, ' ')
        left = re.findall(r'[一-鿿々]+', KANJI_OK.sub(' ', left))
        if left:
            bad.append(f'{c["jp"]}: 「{"」「".join(left)}」の読みが READINGS にありません（ひらがなで探せない）')
    report('検索の読みがな', bad, '漢字の店名はすべて登録済み')


def check_js(page):
    if not shutil.which('node'):
        return report('JavaScript の構文', ['node がないため未確認'], '', '未確認')
    bad = []
    for js in re.findall(r'<script>(.*?)</script>', page, re.S):
        with tempfile.NamedTemporaryFile('w', suffix='.js', encoding='utf-8') as f:
            f.write(js)
            f.flush()
            r = subprocess.run(['node', '--check', f.name], capture_output=True, text=True)
        if r.returncode:
            bad.append(next((x for x in r.stderr.splitlines() if 'Error' in x), '構文エラー'))
    report('JavaScript の構文', bad, '正常')


# ---------- ネットを使う確認 ----------

def check_pin_positions(pairs):
    bad, unknown = [], []

    def one(sc):
        s, c = sc
        m = re.match(r'(?:神奈川県)?(横浜市[^\s（]+)', c['addr'])
        if not m:
            return unknown.append(f'{s["name"]}: カードの住所を読み取れません')
        q = urllib.parse.quote(re.sub(r'-\d+F$', '', m[1]))
        try:
            hits = get_json('https://msearch.gsi.go.jp/address-search/AddressSearch?q=' + q)
        except (OSError, ValueError) as e:
            return unknown.append(f'{s["name"]}: 住所検索に失敗（{e}）')
        if not hits:
            return unknown.append(f'{s["name"]}: 住所「{m[1]}」が見つかりません')
        lng, lat = hits[0]['geometry']['coordinates']
        rough = hits[0]['properties']['title'].endswith('丁目')
        d = meters(s['pos'], (lat, lng))
        if d > (PIN_LIMIT_ROUGH_M if rough else PIN_LIMIT_M):
            bad.append(f'{s["name"]}: 住所から {d:.0f}m ずれています（住所の座標 {lat:.5f}, {lng:.5f}）')

    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, pairs))
    if bad or not unknown:
        report('ピンの位置', bad, f'全店が住所から{PIN_LIMIT_M}m以内（丁目までの住所は{PIN_LIMIT_ROUGH_M}m以内）')
    if unknown:
        report('ピンの位置', unknown, '', '未確認')


def check_walk_routes(page, pairs):
    origin = tuple(map(float, re.search(r'const OSANBASHI = \[([\d.]+), ([\d.]+)\]', page).groups()))
    targets = [(s, int(m[1])) for s, _ in pairs if (m := re.fullmatch(r'徒歩約(\d+)分', s['walk']))]
    points = ';'.join(f'{lng},{lat}' for lat, lng in [origin] + [s['pos'] for s, _ in targets])
    try:
        dist = get_json('https://routing.openstreetmap.de/routed-foot/table/v1/foot/'
                        f'{points}?sources=0&annotations=distance')['distances'][0][1:]
    except (OSError, ValueError, KeyError) as e:
        return report('徒歩分数の計算', [f'ルート検索に失敗（{e}）'], '', '未確認')
    bad = []
    for (s, shown), d in zip(targets, dist):
        if d is None:
            bad.append(f'{s["name"]}: 徒歩ルートが見つかりません')
        elif abs(shown - (real := math.ceil(d / WALK_M_PER_MIN))) > WALK_LIMIT_MIN:
            bad.append(f'{s["name"]}: 表示は{shown}分、道のり{d:.0f}mなので約{real}分')
    report('徒歩分数の計算', bad, f'{len(targets)}店とも道のりと一致（±{WALK_LIMIT_MIN}分）')


def check_links(cards):
    # Google マップと Instagram は、ページがなくても 200 を返すため確認できない
    skip = ('maps.google.com', 'www.instagram.com')
    urls = {}
    for c in cards:
        for u in c['links']:
            if urllib.parse.urlsplit(u).netloc not in skip:
                urls.setdefault(u, c['en'])
    ua = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/140 Safari/537.36'

    def one(item):
        url, shop = item
        r = subprocess.run(['curl', '-sL', '-o', '/dev/null', '-A', ua, '--max-time', '20', '--retry', '1',
                            '-w', '%{http_code}', '--', url], capture_output=True, text=True)
        code = r.stdout.strip()[-3:]
        if r.returncode == 0 and code.startswith('2'):
            return None
        if code in ('404', '410'):
            return 'NG', f'{shop}: {url} が {code}（ページなし）'
        if r.returncode == 6:
            return 'NG', f'{shop}: {url} のドメインが見つかりません'
        if r.returncode in (51, 60):
            return 'NG', f'{shop}: {url} は証明書エラー（ブラウザで警告が出ます）'
        why = f'curl エラー {r.returncode}' if r.returncode else f'応答 {code}'
        return '未確認', f'{shop}: {url} を確認できません（{why}）。ブラウザで開いてください'

    with ThreadPoolExecutor(8) as ex:
        out = [r for r in ex.map(one, urls.items()) if r]
    if out and len(out) == len(urls):
        return report('リンク', ['すべて失敗しました。ネット接続を確認してください'], '', '未確認')
    for state, msg in sorted(out):
        report('リンク', [msg], '', state)
    if not out:
        report('リンク', [], f'{len(urls)}件すべて開ける（Google マップと Instagram は対象外）')


# ---------- 実行 ----------

def main():
    offline = '--offline' in sys.argv[1:]
    page = (ROOT / 'index.html').read_text(encoding='utf-8')
    readme = (ROOT / 'README.md').read_text(encoding='utf-8')
    shops, cards = load_shops(page), load_cards(page)
    pairs, missing, rest = pair(shops, cards)

    check_counts(page, readme, shops, cards)
    check_pairs(missing, rest, len(pairs))
    check_date(page)
    check_walk_text(page, pairs)
    check_pins_overlap(shops)
    check_wording(page, readme)
    check_readings(page, cards)
    check_js(page)
    if not offline:
        check_pin_positions(pairs)
        check_walk_routes(page, pairs)
        check_links(cards)

    width = lambda t: sum(2 if unicodedata.east_asian_width(ch) in 'WFA' else 1 for ch in t)
    for state, title, msg in results:
        print(state + ' ' * (8 - width(state)) + title + ' ' * (22 - width(title)) + msg)
    ng = sum(r[0] == 'NG' for r in results)
    unknown = sum(r[0] == '未確認' for r in results)
    print()
    if ng:
        print(f'NG が {ng} 件あります。直してから公開してください。')
    elif unknown:
        print(f'NG はありません。ただし {unknown} 件は確認できていません。')
    else:
        print('問題ありません。' + ('（ネットを使う確認は省略）' if offline else ''))
    return 1 if ng else 2 if unknown else 0


if __name__ == '__main__':
    sys.exit(main())
