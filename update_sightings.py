#!/usr/bin/env python3
"""目撃情報（sightings.json）を自動で更新します。

「ご当地ころころにゃんこマップ」(https://www.gotouchi-nyanko-map.jp/) に集まっている
売り場とXの投稿を読み、投稿に出てくるにゃんこの名前から「どこで見かけたか」をまとめます。

・投稿の本文はリポジトリに保存しません（判定結果＝にゃんこのIDと日付だけをキャッシュします）
・一度読んだ投稿はキャッシュ（sightings_cache.json）を使うので、毎日読むのは新しい投稿だけです
・手で確かめた目撃情報は sightings_manual.json に書いておくと、毎回まぜて載せます（このファイルは自動では書き換えません）
・取得に失敗したときは sightings.json を書き換えずに終了します

使い方: python update_sightings.py [--out sightings.json] [--cache sightings_cache.json]
"""
import argparse, datetime, html, json, os, re, sys, time, urllib.parse, urllib.request

SITE = "https://www.gotouchi-nyanko-map.jp/"
SITE_JS = SITE + "src/script.js"
FALLBACK_DATA = "https://script.google.com/macros/s/AKfycbyyGCjXMej8yEdP4GjRV6cGwYFrrWLBQILPY1BK1ubf4XwVBfyvFJrW6CcrGOPMLvxj/exec"
OEMBED = "https://publish.twitter.com/oembed?omit_script=1&url="
UA = "korokoro-map sightings updater (+https://github.com/meikei1709-netizen/korokoro-map)"
JST = datetime.timezone(datetime.timedelta(hours=9))
PER_CAT = 3            # 1種あたり載せる件数
MAX_AGE_DAYS = 400     # これより古い目撃情報は載せない
MAX_FETCH = 400        # 1回に読む新しい投稿の上限
CACHE_VERSION = 3      # 名前の判定方法を変えたら上げる（キャッシュを作り直す）

# 名前だけでは拾いにくいにゃんこの別名
ALIASES = {
    "しんせんぐみにゃん 五稜郭Ver.": ["五稜郭"],
    "伊達政宗にゃん": ["政宗", "伊達"],
    "しんしゅうりんごにゃん": ["信州りんご", "信州リンゴ"],
    "しずおかいちごにゃん": ["静岡いちご", "静岡イチゴ"],
    "しずおかみかんにゃん": ["静岡みかん", "静岡ミカン"],
    "わかやまみかんにゃん": ["和歌山みかん", "和歌山ミカン"],
    "ひろしまかきにゃん": ["広島かき", "広島カキ", "広島牡蠣"],
    "ひろしましかにゃん": ["広島しか", "広島シカ", "広島鹿"],
    "ふくしまももにゃん": ["福島もも", "福島モモ", "福島桃"],
    "さんりくかきにゃん": ["三陸かき", "三陸カキ", "三陸牡蠣"],
    "あきたいぬにゃん": ["秋田犬"],
    "桔梗信玄餅にゃん": ["信玄餅"],
    "こうべぎゅうにゃん": ["神戸牛"],
    "江ノ電にゃん": ["江ノ電"],
    "おきなわしーさーにゃん あか": ["しーさーにゃんあか", "しーさーにゃん（あか", "しーさーにゃん(あか", "あかしーさー", "シーサー赤", "赤シーサー"],
    "おきなわしーさーにゃん あお": ["しーさーにゃんあお", "しーさーにゃん（あお", "しーさーにゃん(あお", "あおしーさー", "シーサー青", "青シーサー"],
    "いりおもてやまねこにゃん": ["いりおもて", "西表"],
    "おきなわじんべえにゃん": ["じんべえにゃん", "じんべいにゃん", "じんべいざめにゃん"],
}
# 名前のすぐ後にこれがあれば「無かった」とみなす
NEG = re.compile(r"^.{0,12}?(品切|品薄で無|売り?切|入荷未定|入荷待|いなかった|居なかった|いません|おらず|居ない|いない|不在|なかった|無かった|ありませ|なし)")


def kata2hira(s):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def norm(s):
    s = kata2hira(s)
    s = s.replace("ー", "ー").replace(" ", "").replace("　", "")
    return s


def get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def load_cats():
    try:
        j = json.load(open("cats.json", encoding="utf-8"))
        if j.get("cats"):
            return j["cats"]
    except Exception:
        pass
    src = open("index.html", encoding="utf-8").read()
    m = re.search(r"const EMBEDDED=(\{.*?\});/\*CATS_END", src, re.S)
    return json.loads(m.group(1))["cats"]


def build_patterns(cats):
    """(パターン, cat_id) を長い順に。長い名前を先に取り、取った部分は消して短い名前の誤検出を防ぐ"""
    pats = []
    for c in cats:
        cid, name = c["id"], c["name"]
        if " " in name:  # 「〜にゃん あか」「五稜郭Ver.」などは別名だけで拾う
            forms = []
        else:
            stem = name[:-3] if name.endswith("にゃん") else name
            forms = [name]
            has_kanji = re.search(r"[一-鿿]", stem)
            if len(stem) >= 4 or (has_kanji and len(stem) >= 3):
                forms.append(stem)
        forms += ALIASES.get(cid, [])
        for f in forms:
            pats.append((norm(f), cid))
    pats.sort(key=lambda p: -len(p[0]))
    return pats


def match_cats(text, pats):
    t = norm(text)
    found = []
    for p, cid in pats:
        start = 0
        while True:
            i = t.find(p, start)
            if i < 0:
                break
            after = t[i + len(p):]
            # 前が漢字なら、別のにゃんこの名前の一部（例：信州りんごにゃん）とみなして数えない
            if i > 0 and not re.match(r"[\u4e00-\u9fff]", p) and re.match(r"[\u4e00-\u9fff]", t[i - 1]):
                start = i + 1
                continue
            # 否定の言葉を探すのは、次のにゃんこ名や区切りの手前まで
            after = re.split(r"にゃん|\0|[、,・#。!！?？\n]", after, maxsplit=1)[0]
            if after.startswith("しか"):  # 「〜にゃんしかなかった」は、あったという意味
                after = ""
            # しんせんぐみにゃん（京都）は、五稜郭の話なら数えない
            if cid == "しんせんぐみにゃん" and "五稜郭" in t:
                pass
            elif not NEG.match(after) and cid not in found:
                found.append(cid)
            t = t[:i] + "\0" * len(p) + t[i + len(p):]
            start = i + len(p)
    return found


def parse_oembed(h):
    """oEmbed の HTML から本文と投稿日を取り出す"""
    m = re.search(r"&mdash;.*<a[^>]*>([^<]+)</a>\s*</blockquote>", h, re.S)
    date = None
    if m:
        try:
            date = datetime.datetime.strptime(m.group(1).strip(), "%B %d, %Y").date().isoformat()
        except ValueError:
            pass
    body = re.sub(r"&mdash;.*$", "", h, flags=re.S)
    body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    body = re.sub(r"pic\.twitter\.com/\S+|https?://\S+", " ", body)
    return re.sub(r"\s+", " ", body).strip(), date


def canon(url):
    u = url.split("?")[0].split("#")[0]
    m = re.search(r"(?:twitter|x)\.com/([^/]+)/status/(\d+)", u)
    return f"https://x.com/{m.group(1)}/status/{m.group(2)}" if m else None


def data_url():
    try:
        js = get(SITE_JS)
        m = re.search(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec", js)
        if m:
            return m.group(0)
    except Exception as e:
        print("script.js を読めませんでした:", e)
    return FALLBACK_DATA


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="sightings.json")
    ap.add_argument("--cache", default="sightings_cache.json")
    ap.add_argument("--manual", default="sightings_manual.json")
    a = ap.parse_args()

    cats = load_cats()
    ids = {c["id"] for c in cats}
    pats = build_patterns(cats)

    shops = json.loads(get(data_url() + "?v=" + str(int(time.time() * 1000)), timeout=60))
    if not isinstance(shops, list) or len(shops) < 20:
        sys.exit(f"売り場データが少なすぎます（{len(shops) if isinstance(shops, list) else '形式違い'}）。更新を中止します")
    print("売り場:", len(shops))

    try:
        c = json.load(open(a.cache, encoding="utf-8"))
        cache = c["posts"] if c.get("version") == CACHE_VERSION else {}
    except Exception:
        cache = {}

    fetched = failed = 0
    posts = {}  # url -> [date, [cat ids], [売り場]]
    for s in shops:
        name = str(s.get("name") or "").strip()
        for raw in s.get("xUrls") or []:
            url = canon(str(raw))
            if not name or not url:
                continue
            ent = cache.get(url)
            if ent is None and fetched < MAX_FETCH:
                fetched += 1
                try:
                    j = json.loads(get(OEMBED + urllib.parse.quote(url, safe="")))
                    text, date = parse_oembed(j.get("html", ""))
                    ent = cache[url] = {"d": date, "c": match_cats(text, pats)}
                except Exception as e:
                    failed += 1
                    print("投稿を読めませんでした:", url, e)
                time.sleep(0.3)
            if ent and ent.get("d"):
                posts.setdefault(url, [ent["d"], [c for c in ent["c"] if c in ids], []])
                if name not in posts[url][2]:
                    posts[url][2].append(name)
    # 1つの投稿が複数の売り場に付いているとき（まとめ投稿など）は、売り場を並べて1件にする
    posts = [(url, "・".join(v[2]), v[0], v[1]) for url, v in posts.items()]
    print(f"新しく読んだ投稿: {fetched}（失敗 {failed}） / 対象の投稿: {len(posts)}")

    # 手書きのメモを引き継ぐ
    try:
        old = json.load(open(a.out, encoding="utf-8"))
    except Exception:
        old = {"items": {}}
    notes = {(cid, e.get("url")): e.get("note") for cid, v in old.get("items", {}).items() for e in v if e.get("note")}

    today = datetime.datetime.now(JST).date()
    limit = (today - datetime.timedelta(days=MAX_AGE_DAYS)).isoformat()
    # 手で確かめた目撃情報（古くても載せる）
    try:
        manual = json.load(open(a.manual, encoding="utf-8")).get("items", {})
    except Exception:
        manual = {}
    cand = {}
    for cid, v in manual.items():
        for e in v:
            if isinstance(e, dict) and e.get("place") and cid in ids:
                cand.setdefault(cid, []).append(dict(e))
    for url, shop, date, cs in posts:
        if date < limit:
            continue
        for cid in cs:
            lst = cand.setdefault(cid, [])
            if any(e.get("url") == url for e in lst):
                continue
            e = {"place": shop, "date": date}
            if notes.get((cid, url)):
                e["note"] = notes[(cid, url)]
            e["url"] = url
            lst.append(e)
    items = {}
    for cid, lst in cand.items():
        out_l = []
        for e in sorted(lst, key=lambda e: e.get("date") or "", reverse=True):
            if len(out_l) < PER_CAT and not any(o["place"] == e["place"] for o in out_l):
                out_l.append(e)
        items[cid] = out_l
    # 並びを公式の順に
    items = {c["id"]: items[c["id"]] for c in cats if c["id"] in items}

    json.dump({"version": CACHE_VERSION, "posts": cache}, open(a.cache, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    if items == old.get("items"):
        print("目撃情報に変更はありません")
        return
    out = {"version": 1, "updated": today.isoformat(),
           "source": SITE + " に集まったXの投稿（毎日自動更新）", "items": items}
    json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"目撃情報を更新しました: {len(items)}種")


if __name__ == "__main__":
    main()
