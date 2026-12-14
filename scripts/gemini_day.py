"""Gemini daily writer for the SQL Study Daily app (replaces the Claude 06:17 task, free).

Each run: read RULES.md + concepts_index.txt + today's trends -> ask Gemini for 15 questions + 1 lesson in 3 parts
-> run every SQL answer in DuckDB and keep it only if the real result matches its "output" -> merge with
scripts/add_day.py (drops any question it rejects) -> feed/feed.json + concepts_index.txt.

usage: GEMINI_API_KEY=... python3 scripts/gemini_day.py
"""
import datetime as dt, json, math, os, re, subprocess, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = os.environ.get('GEMINI_API_KEY', '')
MODELS = ['gemini-3.8-flash', 'gemini-3.6-flash', 'gemini-4-hydrogen']   # fast model first: 5 small calls in parallel
IST = dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)
if os.environ.get('DAY'):                       # e.g. DAY=2026-12-15 to write another day's set
    IST = dt.datetime.strptime(os.environ['DAY'], '%Y-%m-%d') + dt.timedelta(hours=6)
TODAY = IST.strftime('%Y%m%d')
BLOCK = ('movie', 'film', 'box office', 'trailer', 'actor', 'actress', 'cinema', 'bigg boss', 'lottery', 'result',
         'rashi', 'horoscope', 'death', 'dies', 'died', 'murder', 'rape', 'killed', 'accident', 'arrest', 'election',
         'bjp', 'congress', 'war', 'attack', 'ott', 'web series', 'song', 'album')

def log(*a):
    print(*a, flush=True)

# ---------------------------------------------------------------- trends
def rss_titles(url, n):
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        root = ET.fromstring(urllib.request.urlopen(req, timeout=30).read())
        out = [re.sub(r'\s+-\s+[^-]+$', '', (i.findtext('title') or '')).strip() for i in root.iter('item')]
        return [t for t in out if t and t.isascii() and not any(b in t.lower() for b in BLOCK)][:n]
    except Exception as e:
        log('trend feed failed:', url[:60], e); return []

def trends():
    general = rss_titles('https://trends.google.com/trending/rss?geo=IN', 12)
    markets = rss_titles('https://news.google.com/rss/search?q=gold+OR+silver+OR+sensex+OR+nifty+OR+rupee+OR+crude+OR+IPO'
                         '+when:1d&hl=en-IN&gl=IN&ceid=IN:en', 8)
    return general, markets

# ---------------------------------------------------------------- Gemini
def ask(prompt, search=False):
    req_body = {'contents': [{'parts': [{'text': prompt}]}],
                'generationConfig': {'temperature': 0.9} if search else
                {'responseMimeType': 'application/json', 'temperature': 0.9}}
    if search:                                   # Google Search grounding (cannot be combined with JSON mode)
        req_body['tools'] = [{'google_search': {}}]
    body = json.dumps(req_body).encode()
    for model in MODELS:
        for attempt in range(3):
            req = urllib.request.Request(
                f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={KEY}',
                data=body, headers={'Content-Type': 'application/json'})
            try:
                d = json.load(urllib.request.urlopen(req, timeout=240))
                text = ''.join(p.get('text', '') for p in d['candidates'][0]['content']['parts'])
                m = re.search(r'\{.*\}', text, re.S)
                log(f'{model}: {len(text)} chars')
                return json.loads(m.group(0)), model
            except urllib.error.HTTPError as e:
                log(f'{model}: HTTP {e.code}')
                if e.code in (429, 500, 503):
                    time.sleep(20 * (attempt + 1)); continue
                break
            except Exception as e:
                log(f'{model}: {e}'); break
    return None, None

# ---------------------------------------------------------------- normalising values for comparison
DATE_FMTS = ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y-%m-%d %H:%M:%S', '%d-%b-%Y', '%d-%b-%y', '%Y/%m/%d')

def as_date(s):
    for f in DATE_FMTS:
        try:
            return dt.datetime.strptime(s, f)
        except ValueError:
            pass
    return None

def norm(v):
    if v is None:
        return 'NULL'
    if isinstance(v, (dt.date, dt.datetime)):
        return v.strftime('%Y-%m-%d %H:%M:%S') if isinstance(v, dt.datetime) and (v.hour or v.minute) else v.strftime('%Y-%m-%d')
    if hasattr(v, 'item'):
        v = v.item()
    s = str(v).strip()
    if s.upper() in ('NULL', 'NONE', 'NAN', '') or (isinstance(v, float) and math.isnan(v)):
        return 'NULL'
    if s.lower() in ('true', 'false'):
        return s.lower()
    try:
        f = float(s.replace(',', ''))
        return f'{round(f, 2):g}'
    except ValueError:
        pass
    d = as_date(s)
    if d:
        return norm(d)
    return s

def same_rows(a, b, ordered):
    A = [[norm(x) for x in r] for r in a]
    B = [[norm(x) for x in r] for r in b]
    if not ordered:
        A, B = sorted(A), sorted(B)
    return A == B

# ---------------------------------------------------------------- run SQL in DuckDB
def typed_frame(t):
    import pandas as pd
    df = pd.DataFrame(t['rows'], columns=t['cols'])
    for c in df.columns:
        vals = [v for v in df[c] if v is not None and str(v).strip().upper() not in ('', 'NULL')]
        if not vals:
            continue
        try:
            nums = [float(str(v).replace(',', '')) for v in vals]
            df[c] = [None if v is None or str(v).strip().upper() in ('', 'NULL') else
                     (int(float(str(v))) if all(n.is_integer() for n in nums) else float(str(v))) for v in df[c]]
            continue
        except ValueError:
            pass
        if all(as_date(str(v)) for v in vals):
            df[c] = [None if v is None or str(v).strip().upper() in ('', 'NULL') else as_date(str(v)) for v in df[c]]
        else:
            df[c] = [None if v is None or str(v).strip().upper() in ('', 'NULL') else str(v) for v in df[c]]
    return df

def run_sql(q):
    import duckdb
    con = duckdb.connect()
    for i, t in enumerate(q.get('data', [])):
        df = typed_frame(t)
        con.register(f'_t{i}', df)
        con.execute(f'CREATE TABLE "{t["name"]}" AS SELECT * FROM _t{i}')
    res = con.execute(q['duckdb_sql'].strip().rstrip(';')).fetchall()
    return res

def verify_sql(q):
    if not q.get('duckdb_sql'):
        return 'no duckdb_sql'
    try:
        res = run_sql(q)
    except Exception as e:
        return f'DuckDB error: {str(e)[:120]}'
    ordered = 'order by' in q['duckdb_sql'].lower()
    if not same_rows(res, q['output'].get('rows', []), ordered):
        return f'output differs from the real result {[[norm(x) for x in r] for r in res][:4]}'
    return None


# ---------------------------------------------------------------- the day
PARTS = [   # 5 small parts, asked in parallel (fast); 15 questions + 1 lesson in total
    ('3 questions with "lvl":"E" (kind sql), each a different basic concept, non-banking domains. '
     'Also 1 lesson (id fl{d}) in "lessons".', True),
    ('3 questions with "lvl":"M" (kind sql); one is the TRENDING (non-movie) question built on one of TODAY\'S TRENDS.', False),
    ('2 questions with "lvl":"M" (kind sql) and 1 with "lvl":"A" (kind sql) that is the MARKETS trending question built '
     'on one of TODAY\'S MARKET NEWS.', False),
    ('3 questions with "lvl":"A" and "kind":"plsql" (bulk binds, collections, triggers, exceptions, dynamic SQL...).', False),
    ('3 questions with "lvl":"A" (kind sql); one is the tech-interview question with "tech".', False),
]

def prompt(part, general, markets, done):
    rules = open(os.path.join(ROOT, 'RULES.md')).read()
    idx = open(os.path.join(ROOT, 'concepts_index.txt')).read().split('\n')
    concepts = [(l.split('|')[2] if l.split('|')[1] == 'lesson' else l.split('|')[3]) for l in idx if l.count('|') >= 2][-150:]
    recent_trends = [l for l in idx[-120:] if 'TREND' in l]
    feed = json.load(open(os.path.join(ROOT, 'feed', 'feed.json')))
    ex = [q for q in feed['questions'] if q.get('kind') == 'sql' and q.get('steps')][-1]
    ex_pl = [q for q in feed['questions'] if q.get('kind') == 'plsql' and q.get('steps')][-1]
    d = IST.strftime('%Y%m%d')
    return (rules + f"\n\n=== TODAY: {IST.strftime('%d-%m-%Y')} (ids f{d}-1, f{d}-2, ... any numbers, renumbered later) ===\n"
            f"Write {part.format(d=d)}\n"
            "Every question with kind sql MUST also have \"duckdb_sql\": the same query rewritten for DuckDB (a robot runs "
            "it on your data and rejects the question if the result differs from your \"output\"). Write data and output "
            "dates as DD-MM-YYYY. You cannot search the web here: use the trend lists given.\n"
            f"TODAY'S TRENDS (India): {general}\nTODAY'S MARKET NEWS: {markets}\n"
            f"Recent trend topics (do not repeat): {recent_trends[-10:]}\n"
            f"Concepts already used (never repeat the same concept + twist): {concepts}\n"
            f"Already written today: {done}\n"
            "STYLE EXAMPLE:\n" + json.dumps(ex_pl if 'plsql' in part else ex, ensure_ascii=False)[:7000] +
            '\n\nReturn ONE JSON object {"questions": [...], "lessons": [...]} and nothing else.')

def main():
    if not KEY:
        sys.exit('GEMINI_API_KEY missing')
    feed = json.load(open(os.path.join(ROOT, 'feed', 'feed.json')))
    if any(q['id'].startswith(f'f{TODAY}-') for q in feed['questions']):
        log('today already written'); return
    general, markets = trends()
    log('trends:', general[:6], markets[:4])
    kept, lessons, done = [], [], []
    from concurrent.futures import ThreadPoolExecutor
    t0 = time.time()
    def one(part):
        return ask(prompt(part[0], general, markets, []))
    todo = list(PARTS)
    for rnd in range(2):                       # second round only for parts that returned nothing usable
        with ThreadPoolExecutor(len(todo)) as ex:
            results = list(ex.map(one, todo))
        again = []
        for (part, want_lesson), (data, model) in zip(todo, results):
            got = 0
            for q in (data or {}).get('questions', []) or []:
                if not isinstance(q, dict) or q.get('concept') in done:
                    continue
                err = verify_sql(q) if q.get('kind') == 'sql' else None
                if err:
                    log(f"  reject {q.get('title')}: {err}"); continue
                q.pop('duckdb_sql', None)
                kept.append(q); done.append(q.get('concept')); got += 1
                log(f"  keep ({model}) {q.get('lvl')} {q.get('kind')} {q.get('title')}")
            if want_lesson and not lessons and data:
                lessons = [l for l in data.get('lessons', []) if isinstance(l, dict)][:1]
            if got == 0:
                again.append((part, want_lesson))
        log(f'round {rnd + 1}: {len(kept)} kept after {time.time() - t0:.0f}s')
        todo = again
        if not todo:
            break
    for i, q in enumerate(kept, 1):
        q['id'] = f'f{TODAY}-{i}'
    for l in lessons:
        l['id'] = f'fl{TODAY}'
    tmp = os.path.join(ROOT, 'new_day.json')
    for rnd in range(6):
        json.dump({'questions': kept, 'lessons': lessons}, open(tmp, 'w'), ensure_ascii=False, indent=1)
        r = subprocess.run([sys.executable, os.path.join(ROOT, 'scripts', 'add_day.py'), tmp], capture_output=True, text=True)
        log(r.stdout[-1500:], r.stderr[-1500:])
        if r.returncode == 0:
            break
        bad = set(re.findall(r'(f\d{8}-\d+|fl\d{8})', r.stdout + r.stderr))
        if not bad:
            break
        kept = [q for q in kept if q['id'] not in bad]
        lessons = [l for l in lessons if l['id'] not in bad]
    os.remove(tmp) if os.path.exists(tmp) else None
    log(f'RESULT: {len(kept)} questions, {len(lessons)} lesson')

if __name__ == '__main__':
    main()
