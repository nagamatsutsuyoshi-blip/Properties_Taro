# -*- coding: utf-8 -*-
"""
日本橋30分圏 物件リスト 更新スクリプト（GitHub Actions で実行）
- config.json の条件で SUUMO を検索し、新着を追加・掲載終了を記録
- 物件ごとに住所の位置から最寄りの首都高入口までの距離（直線×倍率）を計算
- docs/data.json と docs/listings.csv を出力（docs/index.html が読み込んで表示）
"""
import re, json, time, os, sys, math, unicodedata, datetime, traceback, urllib.parse
from zoneinfo import ZoneInfo
import requests
from bs4 import BeautifulSoup

ROOT = os.path.dirname(os.path.abspath(__file__))
P = lambda *a: os.path.join(ROOT, *a)
JST = ZoneInfo('Asia/Tokyo')
NOW = datetime.datetime.now(JST)
TODAY = NOW.date().isoformat()
CFG = json.load(open(P('config.json'), encoding='utf-8'))
LOG_LINES = []

def log(msg):
    line = f"[{datetime.datetime.now(JST):%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True); LOG_LINES.append(line)

def z2h(s): return unicodedata.normalize('NFKC', s or '')
def norm(s): return z2h(s).replace('ヶ', 'ケ').replace('ヵ', 'カ').strip()

def load(path, default):
    try: return json.load(open(path, encoding='utf-8'))
    except Exception: return default
def save(path, obj):
    tmp = path + '.tmp'
    json.dump(obj, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    os.replace(tmp, path)

# ---------------- 条件 ----------------
RENT_MAX = float(CFG.get('家賃上限_万円_管理費込', 30)) * 10000
WALK_MAX = int(CFG.get('駅徒歩_分以内', 10))
AGE_MAX = int(CFG.get('築年数_年以内', 15))
AREA_MIN = float(CFG.get('専有面積_平米以上', 0) or 0)
MADORI_MIN = z2h(CFG.get('間取り_以上', '1LDK'))
NB_MAX = int(CFG.get('日本橋まで_分以内', 30))
SHUTOKO_MAX = float(CFG.get('首都高入口まで_km以内_道路換算', 3.0))
FACTOR = float(CFG.get('道路換算の倍率_直線距離に掛ける', 1.3))
DETAIL_CAP = int(CFG.get('詳細ページ取得_1回あたり上限', 250))

def madori_rank(m):
    """間取りを比較用の数値に（1K=10,1DK=11,1LDK=12,2K=20,…、Sは同等扱い）"""
    m = z2h(m or '').upper().replace('S', '')
    mm = re.match(r'^(\d+)(LDK|DK|K|R)?', m)
    if not mm: return -1
    n = int(mm.group(1)); t = mm.group(2) or 'R'
    return n * 10 + {'R': 0, 'K': 0, 'DK': 1, 'LDK': 2}[t]
MADORI_MIN_RANK = madori_rank(MADORI_MIN)

# SUUMO の検索パラメータ（家賃上限は SUUMO の選択肢に合わせて切り上げ、最終判定はコード側）
SUUMO_CT = [3.0,3.5,4.0,4.5,5.0,5.5,6.0,6.5,7.0,7.5,8.0,8.5,9.0,9.5,10.0,10.5,11.0,11.5,12.0,12.5,13.0,13.5,14.0,14.5,15.0,15.5,16.0,16.5,17.0,17.5,18.0,18.5,19.0,19.5,20.0,21.0,22.0,23.0,24.0,25.0,26.0,27.0,28.0,29.0,30.0,35.0,40.0,50.0,100.0]
SUUMO_CN = [1,3,5,7,10,15,20,25,30]
SUUMO_ET = [1,3,5,7,10,15,20]
def ceil_choice(v, choices):
    for c in choices:
        if c >= v: return c
    return None
MD_CODES = {'1LDK': '04', '2K': '05', '2DK': '06', '2LDK': '07', '3K': '08', '3DK': '09', '3LDK': '10', '4K': '11', '4DK': '12', '4LDK': '13', '5K以上': '14'}
MD_PARAMS = ''.join(f'&md={c}' for k, c in MD_CODES.items() if (madori_rank(k) if k != '5K以上' else 50) >= MADORI_MIN_RANK)
if MADORI_MIN_RANK <= 11: MD_PARAMS = '&md=03' + MD_PARAMS   # 1DK 以上を指定した場合
WARDS23 = {'千代田区':'13101','中央区':'13102','港区':'13103','新宿区':'13104','文京区':'13105','台東区':'13106','墨田区':'13107','江東区':'13108','品川区':'13109','目黒区':'13110','大田区':'13111','世田谷区':'13112','渋谷区':'13113','中野区':'13114','杉並区':'13115','豊島区':'13116','北区':'13117','荒川区':'13118','板橋区':'13119','練馬区':'13120','足立区':'13121','葛飾区':'13122','江戸川区':'13123'}

# ---------------- 駅・首都高入口 ----------------
STATIONS = load(P('data', 'stations.json'), [])
ENTRANCES = load(P('data', 'shutoko_entrances.json'), [])
def dist_km(a, b):
    R = 6371.0; la1, lo1 = map(math.radians, a); la2, lo2 = map(math.radians, b)
    return R * math.hypot((lo2 - lo1) * math.cos((la1 + la2) / 2), la2 - la1)
def nearest_entrance(lat, lon):
    e = min(ENTRANCES, key=lambda e: dist_km((lat, lon), (e['lat'], e['lon'])))
    return e, dist_km((lat, lon), (e['lat'], e['lon']))
ONLY23 = CFG.get('対象エリア', '23区') == '23区'
CAND = {norm(s['station']): s for s in STATIONS
        if s['nb_min'] is not None and s['nb_min'] <= NB_MAX and s['shutoko_km'] * FACTOR <= SHUTOKO_MAX
        and (not ONLY23 or s.get('ward', '').endswith('区'))}
log(f'候補駅 {len(CAND)}駅（日本橋{NB_MAX}分以内・駅から首都高入口まで道路換算{SHUTOKO_MAX}km以内）')

# ---------------- 取得 ----------------
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36", "Accept-Language": "ja"}
S = requests.Session(); S.headers.update(UA)
NET_ERR = {'n': 0}
def get(url, pause=1.2, tries=3):
    for i in range(tries):
        try:
            r = S.get(url, timeout=60, allow_redirects=('/chintai/jnc_' not in url))
            if '/chintai/jnc_' in url and 300 <= r.status_code < 400: return None   # 掲載終了（転送）
            if r.status_code in (404, 410): return None
            if r.status_code == 200: time.sleep(pause); return r.text
            log(f'HTTP {r.status_code} {url[:90]}')
        except Exception as e:
            log(f'取得エラー {str(e)[:100]} {url[:90]}'); NET_ERR['n'] += 1
        time.sleep(15 * (i + 1))
    return None

def money(s):
    s = (s or '').replace(',', '').replace('円', '').strip()
    m = re.search(r'([\d.]+)万', s)
    if m: return float(m.group(1)) * 10000
    m = re.search(r'([\d.]+)', s)
    return float(m.group(1)) if m else 0.0

def parse_traffic(txt):
    out = []
    for t in txt:
        t = t.strip()
        m = re.search(r'(?:^|/|\s)([^/\s]+?)駅\s*(?:歩|徒歩)\s*(\d+)分', t)
        if m: out.append({'line': re.split(r'[/ ]', t)[0], 'station': norm(m.group(1)), 'walk': int(m.group(2))})
    return out

def age_num(a):
    a = z2h(a or '')
    if '新築' in a: return 0
    m = re.search(r'(\d+)', a); return int(m.group(1)) if m else None

def suumo_ward(sc, known=None):
    """known を渡すと差分取得: 新着順で読み、新しい部屋がないページが出たら打ち切る"""
    rows = []; page = 1
    ct = ceil_choice(RENT_MAX / 10000, SUUMO_CT); cn = ceil_choice(AGE_MAX, SUUMO_CN); et = ceil_choice(WALK_MAX, SUUMO_ET)
    while True:
        url = (f"https://suumo.jp/jj/chintai/ichiran/FR301FC001/?ar=030&bs=040&ta=13&sc={sc}&cb=0.0&ct={ct}"
               f"&mb={int(AREA_MIN)}&mt=9999999{MD_PARAMS}&et={et}&cn={cn}&shkr1=03&shkr2=03&shkr3=03&shkr4=03&sngz=&po1=09&pc=50&page={page}")
        h = get(url)
        if not h: break
        soup = BeautifulSoup(h, 'html.parser'); items = soup.select('div.cassetteitem')
        if not items:
            if soup.title and 'エラー' in soup.title.get_text(): log(f'SUUMO エラーページ（条件の指定を確認）: {url[:120]}')
            break
        for it in items:
            try:
                name = it.select_one('.cassetteitem_content-title').text.strip()
                addr = it.select_one('.cassetteitem_detail-col1').text.strip()
                traffic = parse_traffic([d.text for d in it.select('.cassetteitem_detail-col2 .cassetteitem_detail-text')])
                col3 = [d.text.strip() for d in it.select('.cassetteitem_detail-col3 div')]
                age = col3[0] if col3 else ''; bfl = col3[1] if len(col3) > 1 else ''
            except Exception as e:
                log(f'解析失敗: {e}'); continue
            for tr in it.select('table.cassetteitem_other tbody tr.js-cassette_link'):
                try:
                    tds = tr.find_all('td'); a = tr.select_one('a.js-cassette_link_href')
                    adm = tr.select_one('.cassetteitem_price--administration').text.strip()
                    rows.append(dict(name=name, addr=addr, traffic=traffic, age=age, bfloors=bfl, floor=tds[2].text.strip(),
                        rent=money(tr.select_one('.cassetteitem_price--rent').text), adm=0.0 if '-' in adm else money(adm),
                        shiki=tr.select_one('.cassetteitem_price--deposit').text.strip(), rei=tr.select_one('.cassetteitem_price--gratuity').text.strip(),
                        madori=tr.select_one('.cassetteitem_madori').text.strip(),
                        area=float(re.search(r'[\d.]+', tr.select_one('.cassetteitem_menseki').text).group(0)),
                        url='https://suumo.jp' + a['href'] if a else ''))
                except Exception as e:
                    log(f'部屋の解析失敗 {name}: {e}')
        if known is not None:
            page_rows = rows[-sum(len(it.select('table.cassetteitem_other tbody tr.js-cassette_link')) for it in items):]
            if page_rows and all(make_key(r) in known for r in page_rows): break
        if not soup.find('a', string=re.compile('次へ')): break
        page += 1
    return rows

def pick_station(traffic):
    c = [t for t in traffic if t['station'] in CAND and t['walk'] <= WALK_MAX]
    return min(c, key=lambda t: (t['walk'], CAND[t['station']]['nb_min'])) if c else None

def ok(r):
    if r['rent'] + r['adm'] > RENT_MAX: return False
    if madori_rank(r['madori']) < MADORI_MIN_RANK: return False
    if r['area'] < AREA_MIN: return False
    a = age_num(r['age'])
    if a is not None and a > AGE_MAX: return False
    return pick_station(r['traffic']) is not None

def chome_key(addr):
    a = z2h(addr).replace(' ', ''); a = re.sub(r'^東京都', '', a)
    m = re.match(r'(.+?区)([^\d]+?)(\d+)?', a)
    return f"{m.group(1)}{m.group(2)}{m.group(3) or ''}" if m else a
def fl_num(f):
    m = re.search(r'\d+', z2h(f or '')); return m.group(0) if m else ''
def make_key(r): return '|'.join([chome_key(r['addr']), fl_num(r['floor']), str(round(r['area'], 1)), z2h(r['madori']).replace('S', ''), str(int(r['rent']))])

# ---------------- 詳細ページ ----------------
REFORM_RE = re.compile(r'(フルリフォーム|フルリノベ(?:ーション)?|スケルトンリフォーム|リノベーション(?:済み?|物件|実施|完了)|リノベ済み?|リフォーム(?:済み?|完了|実施|後|歴|有り?|あり)|全面改装|内装(?:全面)?(?:改装|一新))')
def detail(url):
    h = get(url, pause=1.0)
    if not h: return None
    s = BeautifulSoup(h, 'html.parser'); d = {}
    for tb in s.select('table'):
        for tr in tb.select('tr'):
            for th, td in zip(tr.find_all('th'), tr.find_all('td')):
                k = th.get_text(' ', strip=True); v = td.get_text(' ', strip=True)
                if k and k not in d: d[k] = v
    parts = [e.get_text(' ', strip=True) for sel in ['h1', '.property_view_note', '#bkdt-option', '.bgc-whitesmoke', 'table.property_view_table'] for e in s.select(sel)]
    txt = z2h(' '.join(parts + [d.get('備考', ''), d.get('条件', '')]))
    ref = []
    for m in REFORM_RE.finditer(txt):
        if m.group(1) not in ref: ref.append(m.group(1))
    d['_reform'] = ' / '.join(ref[:3])
    return d

def pet_from(t):
    t = t or ''
    if re.search(r'ペット(相談|可|応相談|OK)', t): return 'ペット相談可'
    if 'ペット不可' in t: return '不可'
    return '記載なし'

def parse_rooms(raw):
    t = z2h(raw or '')
    if not t.strip() or t.strip() in ('-', '－'): return None, None, None
    ldk = None; rooms = []
    for m in re.finditer(r'(LDK|LD|DK|洋|和)\s*([\d]+(?:\.\d+)?)', t):
        k, v = m.group(1), float(m.group(2))
        if k in ('LDK', 'LD', 'DK'): ldk = max(ldk or 0, v)
        else: rooms.append(v)
    return ldk, (max(rooms) if rooms else None), (min(rooms) if rooms else None)

def apply_detail(m, d):
    if d is None: m['detail'] = 'none'; return
    contract = d.get('契約期間', '')
    kind = '定期借家' if '定期' in contract else '普通借家'
    rest = re.sub(r'(定期借家|普通借家)\s*', '', contract).strip()
    m['contract'] = kind + (f'（{rest}）' if rest else '')
    m['pet'] = pet_from(d.get('条件', '') + ' ' + d.get('備考', ''))
    m['reg'] = d.get('情報更新日', '')
    m['rooms_raw'] = d.get('間取り詳細', '')
    m['ldk'], m['room_max'], m['room_min'] = parse_rooms(m['rooms_raw'])
    m['reform'] = d.get('_reform', '')
    bf = d.get('階建', '')
    if '/' in bf: m['floor_txt'] = bf
    m['detail'] = 'ok'

# ---------------- 位置 ----------------
GEO = load(P('data', 'geo_cache.json'), {})
def geocode(addr):
    full = z2h(addr).replace(' ', '')
    for c in [full, re.sub(r'(\d+).*$', r'\1丁目', full), re.sub(r'\d.*$', '', full)]:
        if not c: continue
        if c in GEO:
            if GEO[c]: return GEO[c]
            continue
        try:
            j = S.get('https://msearch.gsi.go.jp/address-search/AddressSearch', params={'q': c}, timeout=20).json()
            GEO[c] = [j[0]['geometry']['coordinates'][1], j[0]['geometry']['coordinates'][0]] if j else None
            time.sleep(0.2)
            if GEO[c]: return GEO[c]
        except Exception as e:
            log(f'位置取得失敗 {c}: {e}')
    return None

def floor_num(f):
    m = re.search(r'(\d+)', z2h(f or '').split('/')[0]); return int(m.group(1)) if m else None

def ward_of(addr):
    m = re.match(r'(?:東京都)?(.+?区)', z2h(addr or '')); return m.group(1) if m else ''

# ---------------- 更新 ----------------
def slot_idx(dt, history=()):
    # その日の何回目の更新か（GitHub の実行が遅れても実際の回数で数える）
    return 1 + sum(1 for x in history if str(x).startswith(dt.strftime('%Y-%m-%d')))

def main():
    master = load(P('data', 'master.json'), {})
    state = load(P('data', 'state.json'), {'history': []})
    run_id = NOW.strftime('%Y-%m-%d %H:%M'); idx = slot_idx(NOW, state.get('history', []))
    full = (state.get('last_full') != TODAY) or ('--full' in sys.argv)   # その日の最初の回は全件、2回目以降は新着のみ
    log(f"更新開始（{TODAY} {idx}回目・{'全件取得' if full else '新着のみ取得'}）")
    found = []
    for w, sc in WARDS23.items():
        rows = suumo_ward(sc, None if full else master); found += rows
        if not rows and full: NET_ERR['n'] += 1; log(f'{w}: 0件（取得失敗の可能性）')
    log(f'SUUMO 取得 {len(found)}件')
    cand = [r for r in found if ok(r)]
    log(f'条件合致 {len(cand)}件（重複含む）')
    seen = set(); new = {}
    for r in cand:
        k = make_key(r)
        if k in master:
            seen.add(k); m = master[k]; m['last_seen'] = TODAY
            if r['url'] and r['url'] != m.get('url'): m['url'] = r['url']
            if abs(m['total'] - (r['rent'] + r['adm'])) > 0:
                m['note'] = (m.get('note', '') + f" {TODAY} 家賃変更 {m['total']/10000:.1f}→{(r['rent']+r['adm'])/10000:.1f}万円").strip()
                m['rent'], m['adm'], m['total'] = r['rent'], r['adm'], r['rent'] + r['adm']
            continue
        if k not in new: new[k] = r
    # 新着の追加
    nxt = max([m['no'] for m in master.values()], default=0) + 1
    for k, r in new.items():
        st = pick_station(r['traffic']); c = CAND[st['station']]
        others = [f"{t['station']}駅 {t['walk']}分" for t in r['traffic'] if t['station'] != st['station'] and t['walk'] <= 15]
        m = dict(no=nxt, name=r['name'], addr=r['addr'], ward=ward_of(r['addr']), rent=r['rent'], adm=r['adm'], total=r['rent'] + r['adm'],
                 madori=r['madori'], area=r['area'], floor=r['floor'], floor_num=floor_num(r['floor']), floor_txt=f"{r['floor']}/{r['bfloors']}",
                 age=r['age'], age_num=age_num(r['age']), station=st['station'], line=st['line'], walk=st['walk'], nb_min=c['nb_min'], nb_transfer=c.get('nb_transfer'),
                 others=' / '.join(others), shiki=r['shiki'], rei=r['rei'], url=r['url'], added=TODAY, added_run=run_id,
                 last_seen=TODAY, status='掲載中', ended='', miss_date='', note='', detail='pending',
                 contract='', pet='', reg='', rooms_raw='', ldk=None, room_max=None, room_min=None, reform='')
        g = geocode(r['addr'])
        if g:
            e, dk = nearest_entrance(*g)
            m.update(lat=g[0], lon=g[1], shutoko_km=round(dk * FACTOR, 2), shutoko_name=e.get('name') or '名称なし')
        else:
            m.update(lat=None, lon=None, shutoko_km=None, shutoko_name='')
        master[k] = m; nxt += 1
    log(f'新規追加 {len(new)}件')
    # 詳細ページ（借家条件・ペット・部屋の広さ など）を上限つきで取得
    todo = [m for m in master.values() if m.get('detail') == 'pending' and m.get('status') == '掲載中']
    dv = CFG.get('地図の初期表示', {}); drank = madori_rank(dv.get('間取り', '2LDK')); dfl = int(dv.get('階数_以上', 2) or 0)
    todo.sort(key=lambda m: (not (madori_rank(m['madori']) >= drank and (m.get('floor_num') or 0) >= dfl), -m['no']))
    for m in todo[:DETAIL_CAP]:
        apply_detail(m, detail(m['url']))
    log(f'詳細取得 {min(len(todo), DETAIL_CAP)}件（未取得 残り {max(0, len(todo) - DETAIL_CAP)}件）')
    # 掲載終了（2日連続で見つからなければ終了。終了日は最初に見つからなかった日）
    reliable = full and NET_ERR['n'] == 0 and len(found) > 0
    ended = revived = 0
    for k, m in master.items():
        if k in seen:
            if m.get('status') == '掲載終了':
                m['status'] = '掲載中'; m['note'] = (m.get('note', '') + f" {TODAY} 再掲載").strip(); m['ended'] = ''; revived += 1
            m['miss_date'] = ''; continue
        if k in new or not reliable or m.get('status') == '掲載終了': continue
        first = m.get('miss_date') or ''
        if first and first < TODAY: m['status'] = '掲載終了'; m['ended'] = first; ended += 1
        elif not first: m['miss_date'] = TODAY
    if not full: log('新着のみ取得の回のため、掲載終了の判定はしていません')
    elif not reliable: log('取得エラーがあったため、今回は掲載終了の判定をしていません')
    log(f'掲載終了 {ended}件 / 再掲載 {revived}件')
    # 状態と出力
    hist = [run_id] + [x for x in state.get('history', []) if x != run_id]
    state = {'history': hist[:30], 'last_run': run_id, 'last_idx': idx, 'last_full': TODAY if (full and reliable) else state.get('last_full', '')}
    save(P('data', 'master.json'), master); save(P('data', 'state.json'), state); save(P('data', 'geo_cache.json'), GEO)
    write_outputs(master, state)
    log(f'更新完了: 追加 {len(new)}件 / 掲載確認 {len(seen)}件 / 掲載終了 {ended}件 / 合計 {len(master)}件')

def write_outputs(master, state):
    tr = {norm(s['station']): s.get('nb_transfer') for s in STATIONS}
    for m in master.values():
        if m.get('nb_transfer') is None: m['nb_transfer'] = tr.get(norm(m.get('station')))
    rows = sorted(master.values(), key=lambda m: m['no'])
    pub = {'updated': state['last_run'], 'run_idx': state['last_idx'], 'recent_runs': state['history'][:6], 'today': TODAY,
           'conditions': {k: v for k, v in CFG.items() if not k.startswith('_')}, 'listings': rows}
    json.dump(pub, open(P('docs', 'data.json'), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    import csv
    cols = [('no', 'No'), ('status', '掲載状態'), ('added', '追加日'), ('name', '物件名'), ('addr', '所在地'), ('total', '家賃(管理費込)'), ('rent', '賃料'), ('adm', '管理費'),
            ('madori', '間取り'), ('area', '専有面積'), ('floor_txt', '階/階建'), ('age_num', '築年数'), ('station', '最寄駅'), ('walk', '徒歩(分)'), ('nb_min', '日本橋まで(分)'), ('nb_transfer', '日本橋まで乗換(回)'),
            ('shutoko_km', '首都高入口まで(km・道路換算)'), ('shutoko_name', '最寄り首都高入口'), ('contract', '借家条件'), ('shiki', '敷金'), ('rei', '礼金'), ('pet', 'ペット'),
            ('rooms_raw', '間取り詳細'), ('ldk', 'LDK帖'), ('room_max', '最大居室(帖)'), ('reform', 'リフォーム'), ('ended', '掲載終了日'), ('url', 'URL'), ('note', '備考')]
    with open(P('docs', 'listings.csv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f); w.writerow([c[1] for c in cols])
        for m in rows: w.writerow([m.get(c[0], '') if m.get(c[0]) is not None else '' for c in cols])
    with open(P('data', 'last_log.txt'), 'w', encoding='utf-8') as f: f.write('\n'.join(LOG_LINES))

if __name__ == '__main__':
    try: main()
    except Exception as e:
        log(f'エラー: {e}\n{traceback.format_exc()}')
        with open(P('data', 'last_log.txt'), 'w', encoding='utf-8') as f: f.write('\n'.join(LOG_LINES))
        sys.exit(1)
