"""每日科技晨報：抓新聞 → 依熱度排序 → Gemini 摘要 → 找學術資料 → 寫出 data/*.json

只用 Python 標準函式庫，GitHub Actions 上不用安裝任何套件。
需要環境變數 GEMINI_API_KEY（存在 GitHub Secrets）。
"""
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.stdout.reconfigure(line_buffering=True)  # 進度即時顯示在 GitHub 記錄裡
DATA = ROOT / "data"
TPE = timezone(timedelta(hours=8))
PER_CAT = 5          # 每類幾篇
KEEP_DAYS = 30       # 保留幾天的紀錄
UA = {"User-Agent": "tech-brief/1.0 (GitHub Actions)"}

CATS = {
    "semi":  ["semiconductor chip", "TSMC OR Samsung foundry OR Intel foundry", "DRAM OR NAND OR HBM memory chip"],
    "optic": ["optical transceiver", "silicon photonics OR co-packaged optics", "optical networking data center"],
    "equip": ["semiconductor equipment", "ASML OR \"Applied Materials\" OR \"Lam Research\" OR \"Tokyo Electron\" OR KLA", "lithography EUV"],
    "pkg":   ["advanced packaging chip", "CoWoS OR chiplet OR \"hybrid bonding\"", "SoIC OR \"fan-out\" packaging"],
    "ai":    ["artificial intelligence", "OpenAI OR Anthropic OR \"Google DeepMind\" OR Nvidia AI", "AI model launch"],
}
CAT_EN = {"semi": "semiconductors", "optic": "optical communications", "equip": "semiconductor equipment",
          "pkg": "advanced chip packaging", "ai": "artificial intelligence"}


def get(url, data=None, headers=None, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            print(f"  ! HTTP {e.code} ({url[:90]})", file=sys.stderr)
            if e.code in (400, 401, 403, 404):
                return None          # 重試也沒用，直接放棄
            if e.code == 429 and "generativelanguage" in url:
                return None          # 這個模型今天額度用完，直接換下一個模型
            time.sleep(15 * (i + 1))  # 429 / 503：伺服器忙，等久一點
        except Exception as e:
            print(f"  ! {e} ({url[:90]})", file=sys.stderr)
            time.sleep(10 * (i + 1))
    return None


# ---------- 1. 抓新聞 ----------
def google_news(q):
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{q} when:1d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
    raw = get(url)
    if not raw:
        return []
    out, cutoff = [], datetime.now(timezone.utc) - timedelta(hours=24)
    for it in ET.fromstring(raw).iter("item"):
        title = (it.findtext("title") or "").strip()
        src_el = it.find("source")
        src = (src_el.text or "").strip() if src_el is not None else ""
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate"))
        except Exception:
            pub = datetime.now(timezone.utc)
        if pub < cutoff or not title:
            continue
        out.append({"title": title, "src": src, "url": it.findtext("link") or "", "pub": pub.isoformat()})
    return out


# 可信度：主要媒體／產業專業媒體／官方新聞稿（以 Google News 顯示的媒體名稱比對）
MAJOR = ["reuters", "bloomberg", "financial times", "wall street journal", "wsj", "nikkei", "associated press",
         "ap news", "cnbc", "new york times", "the economist", "barron", "marketwatch", "bbc", "the guardian",
         "focus taiwan", "central news agency", "taipei times", "economic daily", "經濟日報", "工商時報", "中央社"]
TRADE = ["ee times", "eetimes", "semiconductor engineering", "ieee spectrum", "digitimes", "trendforce",
         "tom's hardware", "anandtech", "the register", "ars technica", "the verge", "techcrunch", "wired",
         "mit technology review", "light reading", "lightwave", "fierce", "datacenterdynamics", "data center dynamics",
         "the information", "semianalysis", "eenews", "electronics weekly", "techinsights", "zdnet", "venturebeat"]
OFFICIAL = ["business wire", "businesswire", "pr newswire", "prnewswire", "globenewswire", "newsroom", "investor"]


def tier(src):
    s = (src or "").lower()
    if any(k in s for k in MAJOR): return 3
    if any(k in s for k in OFFICIAL): return 2
    if any(k in s for k in TRADE): return 2
    return 0


def kind(src):
    s = (src or "").lower()
    if any(k in s for k in MAJOR): return "主要媒體"
    if any(k in s for k in OFFICIAL): return "官方新聞稿"
    if any(k in s for k in TRADE): return "產業專業媒體"
    return ""


STOP = set("a an the of to in on for and or with by at from as is are be its it this that new says said will after over".split())


def words(t):
    return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if w not in STOP and len(w) > 2}


# ---------- 2. 合併同一事件、依報導家數排序 ----------
def cluster(items):
    groups = []
    for it in items:
        w = words(it["title"])
        for g in groups:
            inter = len(w & g["w"])
            if w and inter / max(1, min(len(w), len(g["w"]))) >= 0.5 and inter >= 2:
                g["items"].append(it); g["w"] |= w
                break
        else:
            groups.append({"w": set(w), "items": [it]})
    for g in groups:
        g["n"] = len({i["src"] or i["url"] for i in g["items"]})
        g["lead"] = max(g["items"], key=lambda i: tier(i["src"]))
        g["trusted"] = sorted({i["src"] for i in g["items"] if tier(i["src"])})
        g["score"] = g["n"] + 2 * min(len(g["trusted"]), 2)
    groups.sort(key=lambda g: (g["score"], g["lead"]["pub"]), reverse=True)
    return groups


# ---------- 3. Gemini 摘要 ----------
MODELS = []


def pick_models():
    """向 Gemini 問目前有哪些模型可用，挑 Flash 系列，避免模型改名或下架造成 404。"""
    key = os.environ["GEMINI_API_KEY"]
    raw = get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200", headers={"x-goog-api-key": key})
    names = []
    if raw:
        for m in json.loads(raw).get("models", []):
            n = m.get("name", "").replace("models/", "")
            if ("generateContent" in m.get("supportedGenerationMethods", []) and "flash" in n
                    and not any(x in n for x in ("image", "tts", "audio", "live", "thinking", "exp", "embedding"))):
                names.append(n)
    def score(n):
        v = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)", n)[:1]] or [0]
        return (n.endswith("-latest"), "preview" not in n, "lite" not in n, v[0])
    names.sort(key=score, reverse=True)
    if os.environ.get("GEMINI_MODEL"):
        names.insert(0, os.environ["GEMINI_MODEL"])
    print("可用模型：", names[:5])
    return names[:5] or ["gemini-flash-latest"]


def gemini(prompt):
    key = os.environ["GEMINI_API_KEY"]
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}).encode()
    for m in MODELS:
        raw = get(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent", body,
                  {"Content-Type": "application/json", "x-goog-api-key": key}, tries=3)
        if raw:
            try:
                txt = json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(txt)
            except Exception as e:
                print(f"  ! parse {m}: {e}", file=sys.stderr)
    return None


PROMPT = """You are an editor writing a morning tech brief for a Taiwanese reader learning English (TOEIC ~550).
Category: {cat}. Below are {n} news events from the past 24 hours. Each event lists headlines from different outlets.
Only use facts present in these headlines; do not invent numbers or details.

{events}

Return a JSON object {{"items": [...]}} with exactly {n} items, in the same order as the events. Each item has:
"te": a clear English headline (max 14 words)
"t": the same headline in Traditional Chinese (Taiwan usage)
"en": an English summary of about 60-90 words, plain B1-B2 English. Wrap 3-5 useful vocabulary words in **double asterisks**.
"zh": a Traditional Chinese summary (Taiwan usage), 2-3 sentences.
"v": list of the starred words, each as [word, part of speech like "n."/"v."/"adj.", Traditional Chinese meaning, a short new example sentence]
"q": 3-5 English keywords for searching related academic papers (technical terms, no company names)"""


# ---------- 4. 免費學術資料 ----------
def arxiv(q, n=2):
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": "all:" + q, "start": 0, "max_results": n, "sortBy": "relevance"})
    raw = get(url)
    if not raw:
        return []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(raw).findall("a:entry", ns):
        t = re.sub(r"\s+", " ", e.findtext("a:title", "", ns)).strip()
        link = e.findtext("a:id", "", ns).replace("http://", "https://")
        year = e.findtext("a:published", "", ns)[:4]
        if t and link:
            out.append([t, f"arXiv 預印本 · {year} · 尚未經過同行審查", link, "pre"])
    return out


def openalex(q, n=1):
    url = "https://api.openalex.org/works?" + urllib.parse.urlencode(
        {"search": q, "per-page": n, "sort": "relevance_score:desc",
         # 只要：開放取用、未撤稿、有 DOI、期刊論文或回顧文、至少被引用 5 次
         "filter": "is_oa:true,is_retracted:false,has_doi:true,type:article|review,cited_by_count:>4"})
    raw = get(url)
    if not raw:
        return []
    out = []
    for w in json.loads(raw).get("results", []):
        link = (w.get("open_access") or {}).get("oa_url") or w.get("doi") or w.get("id")
        venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "OpenAlex"
        if w.get("title") and link:
            out.append([w["title"], f"{venue} · {w.get('publication_year', '')} · 被引用 {w.get('cited_by_count', 0)} 次", link, "peer"])
    return out


def papers(keys):
    q = " ".join(keys[:3]) if keys else ""
    if not q:
        return []
    res = openalex(q, 2)          # 已發表的期刊論文排前面
    res += arxiv(q, 1)
    time.sleep(3)  # arXiv 要求請求之間要間隔
    seen, out = set(), []
    for p in res:
        k = p[0].lower()
        if k not in seen:
            seen.add(k); out.append(p)
    return out[:3]


# ---------- 主流程 ----------
def main():
    today = datetime.now(TPE).strftime("%Y-%m-%d")
    result = {"date": today, "generated": datetime.now(TPE).isoformat(timespec="minutes"), "cats": {}}
    used = []   # 已用過的新聞事件（關鍵字集合），避免同一事件出現在兩個類別
    MODELS[:] = pick_models()
    for cid, queries in CATS.items():
        print(f"== {cid}")
        items, seen = [], set()
        for q in queries:
            for it in google_news(q):
                if it["title"] not in seen:
                    seen.add(it["title"]); items.append(it)
            time.sleep(1)
        def seen_before(g):
            return any(len(g["w"] & u) >= 3 and len(g["w"] & u) / max(1, min(len(g["w"]), len(u))) >= 0.5 for u in used)
        groups = [g for g in cluster(items) if not seen_before(g)][:PER_CAT]
        for g in groups:
            used.append(set(g["w"]))
        events = "\n\n".join(
            f"Event {k+1}:\n" + "\n".join(f"- {i['title']} ({i['src']})" for i in g["items"][:8])
            for k, g in enumerate(groups))
        res = gemini(PROMPT.format(cat=CAT_EN[cid], n=len(groups), events=events)) if groups else None
        if isinstance(res, dict):
            res = res.get("items", [])
        if not isinstance(res, list):
            res = []
        time.sleep(10)  # 免費額度：放慢請求速度
        arts = []
        for k, g in enumerate(groups):
            s = res[k] if k < len(res) and isinstance(res[k], dict) else {}
            if not s.get("en"):
                s = {"te": g["lead"]["title"], "t": s.get("t") or g["lead"]["title"], "en": "",
                     "zh": "（今天的 AI 摘要失敗，請看原文）", "v": [], "q": []}
            q = s.get("q") if isinstance(s.get("q"), list) else []
            arts.append({
                "t": str(s.get("t", "")), "te": str(s.get("te", "")), "src": g["lead"]["src"], "n": g["n"],
                "kind": kind(g["lead"]["src"]), "trusted": g["trusted"][:4],
                "url": g["lead"]["url"], "en": str(s.get("en", "")), "zh": str(s.get("zh", "")),
                "v": [[str(x) for x in v[:4]] for v in (s.get("v") or []) if isinstance(v, list) and len(v) >= 4][:6],
                "p": papers([str(x) for x in q]),
                "more": [[i["title"], i["src"], i["url"]] for i in g["items"] if i is not g["lead"]][:3],
            })
            print(f"  [{g['n']}] {arts[-1]['te']}")
        result["cats"][cid] = arts

    DATA.mkdir(exist_ok=True)
    (DATA / f"{today}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    (DATA / "latest.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    days = sorted((p.stem for p in DATA.glob("20*.json")), reverse=True)
    for old in days[KEEP_DAYS:]:
        (DATA / f"{old}.json").unlink()
    (DATA / "index.json").write_text(json.dumps(days[:KEEP_DAYS]), "utf-8")
    print("done", today)


if __name__ == "__main__":
    main()
