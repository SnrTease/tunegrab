"""Собирает дискографию исполнителя, скачивает недостающие треки (по умолчанию с music.hitmo.net)
и раскладывает всё по альбомам с обложками и текстами.

    python music.py                         спросит имя; пустой ввод разберёт всю папку по тегам
    python music.py "OG Buda" heronwater    сразу несколько (сначала «Входящие», остальное докачает)
    python music.py "OG Buda" --workers 4   параллельное скачивание (по умолчанию 4 потока)
    python music.py "OG Buda" --musicbrainz добрать фиты и релизы через MusicBrainz (без ИИ)
    python music.py "OG Buda" --refresh     обновить кэш дискографии
    python music.py "OG Buda" --no-download только разложить файлы из «Входящие»
    python music.py "OG Buda" --cmd "my-dl {artist} - {title} -o {out}"
    python music.py "D:\\Загрузки"           разобрать другую папку (её можно перетащить на music.bat)

Источники поиска: Apple Music (iTunes), Deezer, MusicBrainz (по желанию), WellFlow AI (по желанию), hitmo.net.
Исходники во «Входящих» не меняются и не удаляются: в папку исполнителя кладутся копии.
"""

import argparse, asyncio, base64, collections, difflib, json, os, re, shutil, ssl, subprocess, sys, tempfile, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import certifi
import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, SYLT, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, USLT
from mutagen.mp4 import MP4, MP4Cover

ROOT = Path(__file__).resolve().parent
INBOX = ROOT / "Входящие"
AUDIO = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav"}


def load_env(path=None):
    """Загружает переменные из .env без перезаписи уже заданных в окружении."""
    env_path = Path(path) if path else ROOT / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


load_env()


# ---------- сеть ----------

# в хранилище Windows нет корневого сертификата CDN, где лежат обложки Deezer
TLS = ssl.create_default_context(cafile=certifi.where())
CACHE_DIR = ROOT / ".cache"
CACHE_TTL = 24 * 3600

_print_lock = threading.Lock()
_it_lock = threading.Lock()
_last_it_call = 0.0
_mb_lock = threading.Lock()
_last_mb_call = 0.0
_cover_locks_guard = threading.Lock()
_cover_locks = {}


def _log(msg, on_progress=None):
    with _print_lock:
        print(msg, flush=True)
    if on_progress:
        on_progress("log", None, msg)


def _cover_lock(key):
    with _cover_locks_guard:
        if key not in _cover_locks:
            _cover_locks[key] = threading.Lock()
        return _cover_locks[key]


def fetch(url, headers=None, timeout=40, **params):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req_headers = {"User-Agent": "MusicSorter/1.0"}
    if headers:
        req_headers.update(headers)
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout, context=TLS) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or attempt == 5:
                raise
        except OSError:
            if attempt == 5:
                raise
        time.sleep(2 * 2**attempt)


def api(url, headers=None, timeout=40, **params):
    for _ in range(6):
        data = json.loads(fetch(url, headers=headers, timeout=timeout, **params))
        # Deezer сообщает о превышении лимита в теле ответа с кодом 200
        if not (isinstance(data, dict) and data.get("error")):
            return data
        time.sleep(3)
    raise RuntimeError(f"{url}: {data['error']}")


def itunes(path, **params):
    global _last_it_call
    # адаптивная пауза ~1.0 с вместо слепых 3 с; при 429 fetch() сам отступит
    with _it_lock:
        wait = 1.0 - (time.monotonic() - _last_it_call)
        if wait > 0:
            time.sleep(wait)
        _last_it_call = time.monotonic()
    return api(f"https://itunes.apple.com/{path}", **params)["results"]


def mb_api(path, **params):
    """Запрос к MusicBrainz API с соблюдением лимита 1 запрос/с."""
    global _last_mb_call
    params.setdefault("fmt", "json")
    with _mb_lock:
        wait = 1.1 - (time.monotonic() - _last_mb_call)
        if wait > 0:
            time.sleep(wait)
        _last_mb_call = time.monotonic()
    headers = {"User-Agent": "TuneGrab/1.0 (https://github.com/SnrTease/tunegrab)"}
    return api(f"https://musicbrainz.org/ws/2/{path}", headers=headers, timeout=30, **params)


def deezer_all(path):
    items, index = [], 0
    while True:
        page = api(f"https://api.deezer.com/{path}", limit=100, index=index)
        items += page["data"]
        index += 100
        if not page.get("next"):
            return items


# ---------- сравнение названий ----------

LOOKALIKE = str.maketrans("aceopxykmhbt", "асеорхукмнвт")
TRANSLIT = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "c",
        "ч": "ch",
        "ш": "sh",
        "щ": "sch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "ju",
        "я": "ja",
    }
)
FEAT = re.compile(
    r"[(\[]\s*(?:feat|ft|prod|при уч)\b[^)\]]*[)\]]|\s(?:feat|ft)\.?\s.*$", re.I
)
FEAT_NAMES = re.compile(r"\b(?:feat|ft)\b\.?\s*([^)\]]+)", re.I)
VERSION = re.compile(
    r"remix|acoustic|live|instrumental|slow|sped|speed|clean|radio|mix|demo|cover|ремикс|акустик",
    re.I,
)
HITS = re.compile(r"\bhits\b|best of|лучшее|антология", re.I)


def norm(s):
    s = FEAT.sub("", s).lower()
    s = "".join(
        c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)
    )
    # «Cкучаю» с латинской C: внутри русского слова латинские двойники считаем кириллицей
    words = [
        w.translate(LOOKALIKE) if re.search("[а-я]", w) else w
        for w in re.findall(r"\w+", s)
    ]
    return " ".join(words).translate(TRANSLIT) or s.strip()


def ratio(a, b):
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def alike(a, b):
    # длинный общий хвост «(ROCK REMIX)» не должен делать похожими разные песни
    head = ratio(
        *(norm(re.split(r"(?<=\S)\s*[(\[]", FEAT.sub("", x))[0]) for x in (a, b))
    )
    a, b = norm(a), norm(b)
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return 0
    if set(VERSION.findall(a)) != set(VERSION.findall(b)):
        return 0
    return min(head, ratio(a, b))


def names(text):
    """'A, B & C feat. D' -> нормализованные имена."""
    parts = re.split(r"\s*(?:,|&|;|/|\bfeat\b\.?|\bft\b\.?|\sx\s)\s*", text, flags=re.I)
    return {norm(p) for p in parts if p.strip()}


def performers(track):
    return names(track["artist"]) | {
        n for m in FEAT_NAMES.findall(track["title"]) for n in names(m)
    }


def share(a, b):
    """Есть общий исполнитель; 0.87 принимает heroinwater = heronwater, но не «Felix Morgenshtern»."""
    return any(ratio(x, y) >= 0.87 for x in a for y in b)


def same(a, b, tol=3):
    return abs(a["dur"] - b["dur"]) <= tol and alike(a["title"], b["title"]) >= 0.85


# ---------- дискография ----------


def find_artist(query):
    """(имя, id в Deezer, все id в iTunes); неточное совпадение печатается, чтобы ошибку было видно."""
    dz = api("https://api.deezer.com/search/artist", q=query, limit=10)["data"]
    exact = [a for a in dz if norm(a["name"]) == norm(query)]
    # поклонники отличают настоящего артиста от пустого однофамильца
    best = max(
        exact or [a for a in dz if ratio(norm(query), norm(a["name"])) >= 0.8],
        key=lambda a: a["nb_fan"],
        default=None,
    )
    name = best["name"] if best else query
    if best and not exact:
        print(f"  «{query}» нет, похоже, это {name}")
    it = [
        a
        for a in itunes(
            "search", term=name, entity="musicArtist", limit=10, country="RU"
        )
        if norm(a["artistName"]) == norm(name)
    ]
    if not best and not it:
        near = ", ".join(a["name"] for a in dz[:5])
        raise LookupError(
            f"исполнитель «{query}» не найден"
            + (f"; может быть: {near}" if near else "")
        )
    return (
        (it[0]["artistName"] if it else name),
        best and best["id"],
        [a["artistId"] for a in it],
    )


def it_track(t):
    return dict(
        n=t.get("trackNumber", 1),
        disc=t.get("discNumber", 1),
        title=t["trackName"],
        artist=t["artistName"],
        dur=t.get("trackTimeMillis", 0) / 1000,
        url=re.sub(
            r"/album/[^/]+/(\d+\?i=\d+).*", r"/album/\1", t.get("trackViewUrl", "")
        ),
    )


def it_release(c, tracks, artist):
    title = c["collectionName"]
    kind = (
        "single"
        if title.endswith(" - Single")
        else "ep"
        if title.endswith(" - EP")
        else "album"
    )
    credit = c.get("collectionArtistName") or c["artistName"]
    if norm(artist) not in names(credit):
        kind = "feat"
    return dict(
        src="it",
        kind=kind,
        title=re.sub(r" - (Single|EP)$", "", title),
        artist=credit,
        date=c.get("releaseDate", "")[:10],
        genre=c.get("primaryGenreName", ""),
        cover=c["artworkUrl100"].replace("100x100bb", "1200x1200bb"),
        tracks=tracks,
    )


def itunes_releases(artist, aid):
    out, seen = [], set()
    for country in ("RU", "US"):  # в US бывает то, что снято с российской витрины
        albums = [
            c
            for c in itunes(
                "lookup", id=aid, entity="album", limit=200, country=country
            )
            if c["wrapperType"] == "collection" and c["collectionId"] not in seen
        ]
        seen |= {c["collectionId"] for c in albums}
        batch, size = [], 0
        batches = [batch]
        for c in albums:  # ответ ограничен 200 строками, поэтому альбомы идут порциями
            if size + c["trackCount"] + 1 > 190:
                batch, size = [], 0
                batches.append(batch)
            batch.append(c)
            size += c["trackCount"] + 1
        tracks = {}
        for b in filter(None, batches):
            for t in itunes(
                "lookup",
                id=",".join(str(c["collectionId"]) for c in b),
                entity="song",
                limit=200,
                country=country,
            ):
                if t["wrapperType"] == "track" and t.get("kind") == "song":
                    tracks.setdefault(t["collectionId"], []).append(it_track(t))
        out += [
            it_release(c, tracks[c["collectionId"]], artist)
            for c in albums
            if c["collectionId"] in tracks
        ]
        # фиты, спрятанные внутри чужих альбомов
        songs = itunes("lookup", id=aid, entity="song", limit=200, country=country)
        songs += itunes(
            "lookup", id=aid, entity="song", limit=200, country=country, sort="recent"
        )
        songs += itunes(
            "search", term=artist, entity="song", limit=200, country=country
        )
        for t in songs:
            if (
                t["wrapperType"] == "track"
                and t.get("kind") == "song"
                and t.get("collectionId") not in seen
                and norm(artist) in performers(it_track(t))
            ):
                r = it_release(t, [it_track(t)], artist)
                r["kind"] = "feat"
                out.append(r)
    return out


def deezer_releases(artist, aid):
    out, own = [], set()
    track = lambda t: dict(
        n=t.get("track_position", 1),
        disc=t.get("disk_number", 1),
        title=t["title"],
        artist=", ".join(c["name"] for c in t.get("contributors", []))
        or t["artist"]["name"],
        dur=t["duration"],
        url=t["link"],
        dz=None if t.get("contributors") else t["id"],
    )
    albums = deezer_all(f"artist/{aid}/albums")
    with ThreadPoolExecutor(6) as pool:
        listings = list(
            pool.map(lambda a: deezer_all(f"album/{a['id']}/tracks"), albums)
        )
    for a, listing in zip(albums, listings):
        own.add(a["id"])
        if tracks := [track(t) for t in listing]:
            kind = {"single": "single", "ep": "ep"}.get(a["record_type"], "album")
            out.append(
                dict(
                    src="dz",
                    kind=kind,
                    title=a["title"],
                    artist=artist,
                    date=a["release_date"],
                    genre="",
                    cover=a["cover_xl"],
                    tracks=tracks,
                )
            )
    for t in deezer_all(f"artist/{aid}/top"):
        if t["album"]["id"] not in own and norm(artist) in performers(track(t)):
            out.append(
                dict(
                    src="dz",
                    kind="feat",
                    title=t["album"]["title"],
                    artist=t["artist"]["name"],
                    date="",
                    genre="",
                    cover=t["album"]["cover_xl"],
                    tracks=[track(t)],
                )
            )
    return out


def same_release(a, b):
    days = (
        abs((date.fromisoformat(a["date"]) - date.fromisoformat(b["date"])).days)
        if a["date"] and b["date"]
        else 999
    )
    if alike(a["title"], b["title"]) >= 0.9 and (
        days <= 60 or len(a["tracks"]) == len(b["tracks"])
    ):
        return any(same(x, y, 6) for x in a["tracks"] for y in b["tracks"])
    # «2DNL» и «2 DAYS NO LEAN»: названия разные, но дата и длительности всех треков совпали;
    # внутри одного источника верим этому только на альбомах, у синглов возможна случайность
    return (
        (a["src"] != b["src"] or len(a["tracks"]) > 3)
        and days <= 3
        and len(a["tracks"]) == len(b["tracks"])
        and all(abs(x["dur"] - y["dur"]) <= 3 for x, y in zip(a["tracks"], b["tracks"]))
    )


def uncensor(old, new):
    """Apple прячет мат звёздочками; берём название из Deezer."""
    if "**" in old["title"] and "**" not in new["title"]:
        old["title"] = new["title"]


def merge(releases):
    releases = [r for r in releases if "DJ Mix" not in r["title"]]
    # Deezer записывает чужие синглы и на гостя; если Apple считает трек фитом, верим Apple
    guest = [
        t
        for r in releases
        if r["kind"] == "feat" and r["src"] == "it"
        for t in r["tracks"]
    ]
    home = [
        t
        for r in releases
        if r["kind"] != "feat" and r["src"] == "it"
        for t in r["tracks"]
    ]
    guest = [t for t in guest if not any(same(t, h) for h in home)]
    own = []
    for r in (r for r in releases if r["kind"] != "feat"):
        if (
            r["src"] == "dz"
            and r["kind"] == "single"
            and all(any(same(t, g) for g in guest) for t in r["tracks"])
        ):
            continue
        r["tracks"].sort(key=lambda t: (t["disc"], t["n"]))
        twin = next((o for o in own if same_release(o, r)), None)
        if not twin:
            own.append(r)
            continue
        uncensor(twin, r)
        if len(r["tracks"]) > len(twin["tracks"]):
            twin["tracks"] = r["tracks"]
        elif len(r["tracks"]) == len(twin["tracks"]):
            for x, y in zip(twin["tracks"], r["tracks"]):
                uncensor(x, y)
    # сингл, вошедший в альбом, отдельно не храним; сборники хитов синглы не вытесняют
    main = [
        t
        for r in own
        if r["kind"] != "single" and not HITS.search(r["title"])
        for t in r["tracks"]
    ]
    for r in own:
        if r["kind"] == "single":
            r["tracks"] = [
                t for t in r["tracks"] if not any(same(t, m, 6) for m in main)
            ]
    own = [r for r in own if r["tracks"]]
    known = [t for r in own for t in r["tracks"]] + main
    for r in (r for r in releases if r["kind"] == "feat"):
        new = [t for t in r["tracks"] if not any(same(t, k, 6) for k in known)]
        if new:
            own.append({**r, "tracks": new})
            known += new
    return sorted(own, key=lambda r: r["date"])


# ---------- WellFlow AI-поиск всех треков ----------

_WF_CACHE = {}
_WF_WARNED = False


def _wf_fetch(endpoint, body=None):
    """Запрос к WellFlow API (OpenAI-compatible). Ключ берётся из WELLFLOW_API_KEY (.env)."""
    global _WF_WARNED
    load_env()
    wf_key = os.environ.get("WELLFLOW_API_KEY", "").strip()
    wf_base = os.environ.get("WELLFLOW_BASE_URL", "https://api.wellflow.dev").rstrip("/")
    if not wf_key:
        if not _WF_WARNED:
            print("  ! WELLFLOW_API_KEY не задан — скопируй .env.example в .env и добавь ключ")
            _WF_WARNED = True
        return None
    cache_key = (endpoint, json.dumps(body, sort_keys=True, ensure_ascii=False) if body else "")
    if cache_key in _WF_CACHE:
        return _WF_CACHE[cache_key]
    for attempt in range(3):
        try:
            url = wf_base + endpoint
            headers = {
                "Authorization": f"Bearer {wf_key}",
                "User-Agent": "Danya-WF/1.0",
            }
            if body:
                headers["Content-Type"] = "application/json"
                req = urllib.request.Request(
                    url, data=json.dumps(body).encode(), headers=headers, method="POST"
                )
            else:
                req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=45, context=TLS) as resp:
                raw = json.loads(resp.read())
            _WF_CACHE[cache_key] = raw
            return raw
        except (urllib.error.URLError, OSError):
            if attempt < 2:
                time.sleep(2**attempt)
    return None


def ai_find_missing_tracks(artist, model="deepseek-v4.1-flash-1017-free"):
    """AI-поиск: находит треки артиста, которые могут отсутствовать в Apple Music/Deezer."""
    system_prompt = (
        f"Ты музыкальный аналитик. Артист: {artist}.\n\n"
        "Найди ВСЕ известные треки артиста. Включай: официальные альбомы/синглы (Apple Music/Deezer), фиты, демки, "
        "треки с SoundCloud/YouTube/VK/Bandcamp, слитые релизы.\n\n"
        'Ответь JSON-массивом: [{"title": "Название", "artist": "Исполнитель", "type": "альбом|сингл|фит|демка|слитый|другое", "year": 2024, "source": "Apple Music|Deezer|SoundCloud|YouTube|VK|Bandcamp|leak"}]'
    )

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Найди все треки {artist}. Ответь только JSON-массивом без объяснений.",
            },
        ],
        "max_tokens": 1024,
        "temperature": 0.5,
    }

    endpoint = "/v1/chat/completions"
    result = _wf_fetch(endpoint, body)
    if not result or "choices" not in result:
        return []

    content = result["choices"][0]["message"]["content"]
    try:
        json_start = content.find("[")
        json_end = content.rfind("]") + 1
        if json_start >= 0 and json_end > json_start:
            tracks_json = json.loads(content[json_start:json_end])
            print(
                f"  ✓ Найдено {len(tracks_json)} треков через AI ({result.get('model', model)}, {result.get('usage', {}).get('total_tokens', 0)} токенов)"
            )
            return [t for t in tracks_json if isinstance(t, dict) and str(t.get("title", "")).strip()]
    except (json.JSONDecodeError, ValueError):
        print("  ⚠ AI-ответ не распарсен как JSON")

    return []


def ai_enrich_artist(artist, releases, model="deepseek-v4.1-flash-1017-free"):
    """Добавляет треки из AI-поиска к существующим релизам."""
    all_titles = {norm(t["title"]) for r in releases for t in r["tracks"]}

    new_tracks = ai_find_missing_tracks(artist, model=model)
    if not new_tracks:
        print(f"  — Никаких новых треков от AI для {artist}")
        return releases

    added = 0
    for track in new_tracks:
        raw_title = str(track.get("title", "")).strip()
        title_norm = norm(raw_title)
        if not title_norm or title_norm in all_titles or len(title_norm) <= 2:
            continue
        track_artist = str(track.get("artist") or "").strip() or artist
        year = str(track.get("year") or "0000")[:4]
        release = dict(
            src="ai",
            kind={
                "альбом": "album",
                "сингл": "single",
                "фит": "feat",
                "дешевка": "single",
                "демка": "single",
                "слитый": "single",
                "другое": "single",
            }.get(str(track.get("type", "")).lower(), "single"),
            title=raw_title,
            artist=artist,
            date=f"{year}-01-01" if year.isdigit() else "",
            genre="",
            cover="",
            tracks=[
                dict(
                    n=1,
                    disc=1,
                    title=raw_title,
                    artist=track_artist,
                    dur=0,
                    url="",
                    seed=True,
                )
            ],
        )
        releases.append(release)
        all_titles.add(title_norm)
        added += 1

    print(f"  + Добавлено {added} новых AI-треков для {artist}")
    return releases


def _cache_path(query):
    slug = re.sub(r"[^a-z0-9]+", "_", norm(query)).strip("_") or "artist"
    return CACHE_DIR / f"{slug}.json"


def _load_discography_cache(query, use_mb=False, max_age=CACHE_TTL):
    p = _cache_path(query)
    if not p.is_file():
        return None
    try:
        if time.time() - p.stat().st_mtime > max_age:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if use_mb and not data.get("mb"):
            return None
        return data.get("artist"), data.get("releases")
    except (OSError, ValueError, KeyError):
        return None


def _save_discography_cache(query, artist, releases, use_mb=False):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        clean = [{k: v for k, v in r.items() if k != "cover_data"} for r in releases]
        payload = {"artist": artist, "mb": bool(use_mb), "releases": clean}
        _cache_path(query).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def musicbrainz_parse_recordings(artist, recordings):
    """Превращает список recording-ов MusicBrainz в фит-релизы для добора недостающих треков."""
    artist_norm = norm(artist)
    out = []
    seen = set()
    for rec in recordings:
        title = (rec.get("title") or "").strip()
        if not title:
            continue
        credits = rec.get("artist-credit") or []
        names_list = []
        for c in credits:
            if isinstance(c, dict) and c.get("name"):
                names_list.append(c["name"])
            elif isinstance(c, dict) and isinstance(c.get("artist"), dict) and c["artist"].get("name"):
                names_list.append(c["artist"]["name"])
        credit_str = ", ".join(names_list) or artist
        if not names_list:
            continue
        all_norms = {norm(x) for x in names_list}
        if not any(ratio(artist_norm, x) >= 0.87 for x in all_norms):
            continue
        key = (norm(title), round((rec.get("length") or 0) / 1000))
        if key in seen:
            continue
        seen.add(key)
        rels = rec.get("releases") or []
        first_rel = rels[0] if rels else {}
        rel_title = first_rel.get("title") or title
        rel_date = (first_rel.get("date") or rec.get("first-release-date") or "")[:10]
        is_feat = not (len(names_list) == 1 or ratio(artist_norm, norm(names_list[0])) >= 0.87)
        dur = (rec.get("length") or 0) / 1000
        out.append(
            dict(
                src="mb",
                kind="feat" if is_feat else "single",
                title=rel_title,
                artist=names_list[0] if is_feat else artist,
                date=rel_date,
                genre="",
                cover="",
                tracks=[
                    dict(
                        n=1,
                        disc=1,
                        title=title,
                        artist=credit_str,
                        dur=dur,
                        url=f"https://musicbrainz.org/recording/{rec['id']}" if rec.get("id") else "",
                    )
                ],
            )
        )
    return out


def musicbrainz_releases(artist):
    """Добирает фиты и пропущенные треки через MusicBrainz (без ИИ и без ключей)."""
    try:
        res = mb_api("artist", query=f'artist:"{artist}"', limit=5)
        artists = res.get("artists") or []
        exact = [a for a in artists if ratio(norm(a.get("name", "")), norm(artist)) >= 0.90]
        if not exact:
            return []
        mbid = exact[0]["id"]
        recordings = []
        for offset in (0, 100):
            page = mb_api("recording", artist=mbid, inc="artist-credits+releases", limit=100, offset=offset)
            items = page.get("recordings") or []
            recordings.extend(items)
            if len(items) < 100:
                break
        return musicbrainz_parse_recordings(artist, recordings)
    except (OSError, RuntimeError, urllib.error.HTTPError, ValueError) as e:
        print(f"  MusicBrainz пропущен для «{artist}»: {e}")
        return []


def discography(query, use_mb=False, refresh=False, on_progress=None):
    if not refresh:
        cached = _load_discography_cache(query, use_mb=use_mb)
        if cached:
            artist, releases = cached
            _log(f"  {artist}: дискография загружена из кэша ({sum(len(r['tracks']) for r in releases)} треков)", on_progress)
            return artist, releases
    artist, dz, it = find_artist(query)
    _log(f"  {artist}: собираю дискографию параллельно...", on_progress)
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=3 if use_mb else 2) as pool:
        f_dz = pool.submit(deezer_releases, artist, dz) if dz else None
        f_it = pool.submit(itunes_releases, artist, it[0]) if it else None
        f_mb = pool.submit(musicbrainz_releases, artist) if use_mb else None
        deezer = f_dz.result() if f_dz else []
        releases = f_it.result() if f_it else []
        mb = f_mb.result() if f_mb else []
    for extra in it[
        1:
    ]:  # второй профиль с тем же именем берём, только если его релизы подтверждает Deezer
        found = itunes_releases(artist, extra)
        if any(
            same_release(a, b)
            for a in found
            for b in deezer
            if "feat" not in (a["kind"], b["kind"])
        ):
            releases += found
    releases += deezer
    if mb:
        releases += mb
    merged = merge(releases)
    _save_discography_cache(query, artist, merged, use_mb=use_mb)
    _log(
        f"  {artist}: найдено {sum(len(r['tracks']) for r in merged)} треков за {time.monotonic() - t0:.1f} с",
        on_progress,
    )
    return artist, merged


# ---------- раскладка ----------


def safe(s):
    s = (
        s.replace(":", " -")
        .replace('"', "'")
        .replace("/", "-")
        .replace("\\", "-")
        .replace("|", "-")
    )
    s = re.sub(r"[<>?*\x00-\x1f]", "", s)
    return re.sub(r"\s+", " ", s).strip()[:120].rstrip(". ") or "_"


def target(artist, r, t):
    """Путь без расширения."""
    base, year = ROOT / safe(artist), r["date"][:4] or "0000"
    title = safe(t["title"])
    if r["kind"] == "loose":
        return base / "Без альбома" / title
    if r["kind"] == "feat":
        return base / "Фиты" / safe(f"{t['artist']} - {t['title']}")
    if r["kind"] == "single" and len(r["tracks"]) == 1:
        return base / "Синглы" / f"{year} - {title}"
    folder = f"{year} - {safe(r['title'])}" + (" (EP)" if r["kind"] == "ep" else "")
    multi = max(x["disc"] for x in r["tracks"]) > 1
    number = f"{t['disc']}-{t['n']:02}" if multi else f"{t['n']:02}"
    if not t["n"]:  # трек вне баз и без номера в тегах
        return base / "Альбомы" / folder / title
    return (
        base
        / ("Синглы" if r["kind"] == "single" else "Альбомы")
        / folder
        / f"{number} - {title}"
    )


def existing(path):
    return next(
        (p for e in AUDIO if (p := path.with_name(path.name + e)).exists()), None
    )


SITE = re.compile(
    r"[\[(]?\s*(?:https?://)?(?:www\.)?[\w-]+\.(?:com|net|org|ru|me|fm|info|cc|club|pro|online|su|ua|biz|top)\b/?\s*[\])]?",
    re.I,
)
NOBODY = re.compile(
    r"^(?:unknown.*|неизвест.*|various.*|разные.*|va|track\s*\d*|трек\s*\d*|без названия)$",
    re.I,
)
WAV_KEYS = dict(
    title="TIT2",
    artist="TPE1",
    albumartist="TPE2",
    album="TALB",
    date="TDRC",
    tracknumber="TRCK",
    discnumber="TPOS",
    genre="TCON",
)


def tidy(s):
    """Чинит теги: кодировка, адреса сайтов, заглушки вроде Unknown Artist."""
    if re.search("[À-ÿ]{3}", s):
        try:
            s = s.encode("latin-1").decode(
                "cp1251"
            )  # старые mp3 хранят кириллицу под видом latin-1
        except UnicodeError:
            pass
    s = re.sub(r"\s+", " ", SITE.sub(" ", s)).strip(" -–—_|")
    return "" if NOBODY.match(s) else s


def info(path):
    """Теги файла; чего нет, то пустая строка."""
    f = mutagen.File(path, easy=True)
    tags = f.tags if f.tags is not None else {}
    keys = WAV_KEYS if path.suffix.lower() == ".wav" else {k: k for k in WAV_KEYS}
    out = {}
    for name, key in keys.items():
        value = tags.get(key) or ""
        out[name] = tidy(", ".join(value) if isinstance(value, list) else str(value))
    return out


def picture(path):
    """Обложка, уже вшитая в файл."""
    f = mutagen.File(path)
    if isinstance(f, MP4):
        found = (f.tags or {}).get("covr")
        return bytes(found[0]) if found else None
    if isinstance(f, FLAC):
        return f.pictures[0].data if f.pictures else None
    if path.suffix.lower() in (".mp3", ".wav"):
        found = f.tags.getall("APIC") if f.tags else []
        return found[0].data if found else None
    found = (f.tags or {}).get("metadata_block_picture")
    return Picture(base64.b64decode(found[0])).data if found else None


def guesses(path, tags):
    """Варианты (исполнитель, название) из тегов и имени файла."""
    who = ", ".join(filter(None, (tags["artist"], tags["albumartist"])))
    out = [(who, tags["title"])] if tags["title"] else []
    stem = tidy(path.stem.replace("_", " "))
    stem = re.sub(
        r"\s*(?:\(\d\)|[\[(]?\d{3}\s?kbps[\])]?|(?<=\s)\d{5,})$", "", stem, flags=re.I
    )
    stem = re.sub(r"^\d{1,3}(?:\s*[.)]\s*|\s*-\s+|\s+(?=\D))", "", stem).strip(" -")
    a, dash, b = re.sub(r"\s[–—]\s", " - ", stem).partition(" - ")
    return out + ([(a, b), (b, a)] if dash else [(who, stem)])


def match(artist, tracks, guess, dur, tol=6):
    """Уверенно совпавший трек, либо None."""
    who, title = guess
    scored = []
    for t in tracks:
        if abs(t["dur"] - dur) > tol or (
            who and not share(names(who), performers(t) | {norm(artist)})
        ):
            continue
        score = alike(title, t["title"])
        # чужой транслит («gryaznyjj») похож слабее, поэтому требуем исполнителя и точную длительность
        if score >= 0.85 or (score >= 0.7 and who and abs(t["dur"] - dur) <= 2):
            scored.append((score, -abs(t["dur"] - dur), t))
    scored.sort(key=lambda s: s[:2], reverse=True)
    if not scored:
        return None
    rivals = [s for s in scored if not same(s[2], scored[0][2])]
    return None if rivals and scored[0][0] - rivals[0][0] < 0.05 else scored[0][2]


_heard, _art = {}, {}


def listen(path):
    """Узнать трек по звуку через Shazam."""
    if path not in _heard:
        from shazamio import Shazam

        async def ask():
            async with Shazam() as shazam:
                return await shazam.recognize(str(path))

        try:
            found = asyncio.run(ask()).get("track")
            _heard[path] = (found["subtitle"], found["title"]) if found else None
            _art[path] = found and found.get("images", {}).get("coverart")
        except (
            Exception
        ) as e:  # неофициальный сервис: любой его сбой не должен ронять раскладку
            print(f"  Shazam не ответил для {path.name}: {e}")
            _heard[path] = None
    return _heard[path]


def lyrics(t):
    """(обычный текст, текст с таймингом) из LRCLIB."""
    title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    first = re.split(r"\s*[,&]\s*", t["artist"])[0]
    for query in (
        dict(artist_name=first, track_name=title),
        dict(q=f"{first} {title}"),
    ):
        found = [
            x
            for x in api("https://lrclib.net/api/search", **query)
            if abs((x["duration"] or 0) - t["dur"]) <= 4
            and alike(x["trackName"].split(" - ")[-1], title) >= 0.85
            and names(x["artistName"]) & performers(t)
            and (x["plainLyrics"] or x["syncedLyrics"])
        ]
        if found:
            best = max(found, key=lambda x: bool(x["syncedLyrics"]))
            synced = best["syncedLyrics"] or ""
            return best["plainLyrics"] or re.sub(r"\[[\d:.]+\]\s?", "", synced), synced
    return "", ""


def hitmo_names(text):
    """Разбивает строку исполнителей с hitmo.net, где часто пишут 'A and B'."""
    parts = re.split(
        r"\s*(?:,|&|;|/|\bfeat\b\.?|\bft\b\.?|\band\b|\sx\s)\s*", text, flags=re.I
    )
    return {norm(p) for p in parts if p.strip()}


def _rsc_chunks(html):
    out = []
    for chunk in re.findall(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', html):
        try:
            out.append(json.loads('"' + chunk + '"'))
        except ValueError:
            continue
    return out


def hitmo_parse_search(html):
    """Извлекает список треков из HTML-ответа поиска music.hitmo.net."""
    tracks = []
    for s in _rsc_chunks(html):
        if '"download":"https://' in s and '"list":[' in s:
            idx = s.find('"list":[') + len('"list":')
            try:
                arr, _ = json.JSONDecoder().raw_decode(s, idx)
            except ValueError:
                continue
            for item in arr:
                if (
                    isinstance(item, dict)
                    and item.get("download")
                    and item.get("title")
                ):
                    tracks.append(item)
    return tracks


def hitmo_parse_lyrics(html, track_id):
    """Извлекает текст трека из RSC-чанка страницы music.hitmo.net/track/<id>."""
    chunks = _rsc_chunks(html)
    refs = []
    id_re = re.compile(rf'"id":{track_id}(?!\d)')
    for s in chunks:
        for m_id in id_re.finditer(s):
            snippet = s[m_id.start() : m_id.start() + 2000]
            m = re.search(r'"text":"((?:\\.|[^"\\])*)"', snippet)
            if not m:
                continue
            val = json.loads('"' + m.group(1) + '"')
            if val.startswith("$") and len(val) > 1:
                refs.append(val[1:])
            elif len(val) > 20:
                return val.strip()
    if not refs:
        for s in chunks:
            for m in re.finditer(r'"text":"\$([0-9a-f]+)"', s):
                refs.append(m.group(1))
    for ref in refs:
        pattern = re.compile(rf"(?:^|\n){re.escape(ref)}:T([0-9a-f]+),")
        for s in chunks:
            m = pattern.search(s)
            if m:
                raw = s[m.end() :].encode("utf-8")
                nbytes = int(m.group(1), 16)
                return raw[:nbytes].decode("utf-8", "replace").strip()
    return ""


_hitmo_cache = {}
_hitmo_cache_lock = threading.Lock()
_hitmo_rate_lock = threading.Lock()
_last_hitmo_call = 0.0


def _hitmo_pace(min_gap=0.18):
    global _last_hitmo_call
    with _hitmo_rate_lock:
        wait = min_gap - (time.monotonic() - _last_hitmo_call)
        if wait > 0:
            time.sleep(wait)
        _last_hitmo_call = time.monotonic()


def hitmo_search(query):
    key = norm(query)
    if not key:
        return []
    with _hitmo_cache_lock:
        if key in _hitmo_cache:
            return _hitmo_cache[key]
    _hitmo_pace(0.18)
    url = "https://music.hitmo.net/search/" + urllib.parse.quote(query.strip())
    html = fetch(url).decode("utf-8", "replace")
    parsed = hitmo_parse_search(html)
    with _hitmo_cache_lock:
        _hitmo_cache[key] = parsed
    return parsed


def hitmo_lyrics(track_id):
    if not track_id:
        return ""
    try:
        _hitmo_pace(0.18)
        html = fetch(f"https://music.hitmo.net/track/{track_id}").decode(
            "utf-8", "replace"
        )
        return hitmo_parse_lyrics(html, track_id)
    except (OSError, urllib.error.HTTPError, ValueError):
        return ""


ALT_VERSION = re.compile(
    r"remix|acoustic|live|instrumental|slow|sped|speed|cover|ремикс|акустик",
    re.I,
)


def hitmo_share(a, b):
    """Совпадение исполнителей с учётом слитного/раздельного написания (163ONMYNECK vs 163 ON MY NECK)."""
    for x in a:
        xc = x.replace(" ", "")
        for y in b:
            if ratio(x, y) >= 0.87 or (xc and ratio(xc, y.replace(" ", "")) >= 0.90):
                return True
    return False


def _hitmo_clean_title(title):
    s = re.sub(
        r"\s*[\[(]\s*(?:(?:single|album|ep)\s*\d{0,4}|(?:19|20)\d{2}|explicit|dirty|bonus(?:\s+track)?)\s*[\])]\s*$",
        "",
        title,
        flags=re.I,
    )
    s = re.sub(r"\s+(?:single|album|ep)\s+(?:19|20)\d{2}\s*$", "", s, flags=re.I)
    return s.strip()


def _hitmo_score(c, artist, t, tol=12):
    """Возвращает tuple-рейтинг совпадения или None, если кандидат не подходит."""
    dur = c.get("duration") or 0
    dur_diff = abs(dur - t["dur"]) if t["dur"] else 0
    if t["dur"] and dur_diff > tol:
        return None
    c_artist = c.get("artist") or ""
    c_title = _hitmo_clean_title(c.get("title") or "")
    c_ver = c.get("version") or ""
    c_who = hitmo_names(c_artist) | {
        n for m in FEAT_NAMES.findall(c_title + " " + c_ver) for n in hitmo_names(m)
    }
    want_who = performers(t) | {norm(artist)}
    if not hitmo_share(c_who, want_who):
        return None
    want_title = t["title"]
    want_alt = set(ALT_VERSION.findall(want_title))
    cand_alt = set(ALT_VERSION.findall(c_ver))
    if cand_alt - want_alt:
        return None
    exact_ver = set(VERSION.findall(c_ver)) <= set(VERSION.findall(want_title))
    candidates_titles = [c_title]
    if c_ver and c_title.lower().endswith(f"({c_ver.lower()})"):
        candidates_titles.append(c_title[: -(len(c_ver) + 2)].strip())
    base_c = re.split(r"(?<=\S)\s*[(\[]", c_title)[0].strip()
    if base_c and base_c != c_title:
        candidates_titles.append(base_c)
    score = max(_hitmo_alike(ct, want_title) for ct in candidates_titles if ct)
    min_score = 0.72 if (t["dur"] and dur_diff <= 3 and exact_ver) else 0.80
    if score < min_score:
        return None
    br = int(c.get("bitrate") or 0)
    size = int(c.get("size") or 0)
    return (
        exact_ver,
        dur_diff <= 6,
        score >= 0.90,
        br >= 256,
        -dur_diff,
        round(score, 2),
        br,
        size,
    )


def _hitmo_alike(a, b):
    """Вариант alike(), который не обнуляет совпадение из-за служебных слов вроде radio/clean/mix."""
    head = ratio(
        *(norm(re.split(r"(?<=\S)\s*[(\[]", FEAT.sub("", x))[0]) for x in (a, b))
    )
    a, b = norm(a), norm(b)
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return 0
    if set(ALT_VERSION.findall(a)) != set(ALT_VERSION.findall(b)):
        return 0
    return min(head, ratio(a, b))


def hitmo_pick(artist, t, candidates, tol=12):
    """Выбирает лучшее совпадение с music.hitmo.net: версия, длительность, название, битрейт."""
    scored = []
    for c in candidates:
        rank = _hitmo_score(c, artist, t, tol=tol)
        if rank is not None:
            scored.append((rank, c))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def hitmo_download(url, dst):
    """Скачивает MP3 с hitmo.net во временный путь с повторами."""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MusicSorter/1.0"})
            with (
                urllib.request.urlopen(req, timeout=60, context=TLS) as r,
                open(dst, "wb") as out,
            ):
                shutil.copyfileobj(r, out, length=65536)
            if dst.stat().st_size > 16384:
                return dst
            raise OSError("слишком маленький файл")
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or attempt == 3:
                raise
        except OSError:
            if attempt == 3:
                raise
        time.sleep(2 * 2**attempt)
    return None


def fetch_from_hitmo(artist, t, tmp_dir):
    """Ищет и скачивает трек с music.hitmo.net; возвращает (Path, hitmo_meta) или (None, None)."""
    clean_title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    base_title = re.split(r"(?<=\S)\s*[(\[]", clean_title)[0].strip()
    first = first_name(t["artist"])
    queries = []
    for q in (
        f"{first} {clean_title}",
        f"{artist} {clean_title}",
        f"{first} {base_title}" if base_title != clean_title else "",
        clean_title,
        base_title if base_title != clean_title else "",
    ):
        q = q.strip()
        if q and norm(q) not in {norm(x) for x in queries}:
            queries.append(q)
    best, best_rank = None, None
    for q in queries:
        found = hitmo_search(q)
        pick = hitmo_pick(artist, t, found)
        if not pick:
            continue
        rank = _hitmo_score(pick, artist, t)
        if best_rank is None or rank > best_rank:
            best, best_rank = pick, rank
        if best_rank and best_rank[0] and best_rank[1] and best_rank[2] and best_rank[3]:
            break
    if not best:
        return None, None
    out = Path(tmp_dir) / "dl.mp3"
    hitmo_download(best["download"], out)
    return out, {**best, "source": "hitmo"}


def fetch_from_cmd(cmd_template, artist, t, tmp_dir):
    """Скачивает трек внешней командой пользователя.

    Плейсхолдеры: {artist}, {title}, {duration}, {query}, {out}.
    """
    clean_title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    first = first_name(t["artist"])
    out_hint = str(Path(tmp_dir) / "track.mp3")
    cmd = cmd_template.format(
        artist=first,
        title=clean_title,
        duration=int(round(t["dur"] or 0)),
        query=f"{first} {clean_title}".strip(),
        out=out_hint,
    )
    res = subprocess.run(
        cmd, shell=True, cwd=tmp_dir, timeout=180, capture_output=True, text=True
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"команда завершилась с кодом {res.returncode}: {(res.stderr or res.stdout).strip()[:200]}"
        )
    files = sorted(
        (
            p
            for p in Path(tmp_dir).iterdir()
            if p.is_file() and p.suffix.lower() in AUDIO
        ),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not files:
        return None, None
    return files[0], None


def read_lyrics(path):
    """Читает уже вшитый обычный и синхронизированный текст из файла."""
    try:
        tags = mutagen.File(path).tags or {}
    except (AttributeError, mutagen.MutagenError):
        return "", ""
    plain = synced = ""
    for k, v in tags.items():
        kl = k.lower()
        if kl.startswith("uslt") and not plain:
            plain = getattr(v, "text", "") or ""
        elif kl.startswith("sylt") and not synced:
            items = getattr(v, "text", []) or []
            synced = "\n".join(
                f"[{ms // 60000:02}:{(ms % 60000) / 1000:05.2f}]{line}"
                for line, ms in items
            )
        elif kl == "\xa9lyr" and not plain:
            plain = str(v[0] if isinstance(v, list) else v)
        elif kl == "lyrics" and not plain:
            plain = str(v[0] if isinstance(v, list) else v)
        elif kl == "syncedlyrics" and not synced:
            synced = str(v[0] if isinstance(v, list) else v)
        elif kl == "----:com.apple.itunes:syncedlyrics" and v and not synced:
            synced = bytes(v[0]).decode("utf-8", "replace")
    return plain, synced


def write_tags(path, artist, r, t, cover, text, synced, *, preserve=False):
    f = mutagen.File(path)
    if not preserve:
        f.delete()
    elif f.tags and path.suffix.lower() in (".mp3", ".wav"):
        for key in ("TIT2", "TPE1", "TPE2", "TALB", "TDRC", "TRCK", "TPOS", "TCON"):
            f.tags.delall(key)
        if cover:
            f.tags.delall("APIC")
        if text:
            f.tags.delall("USLT")
        if synced:
            f.tags.delall("SYLT")
    total = t.get("total", max((x["n"] for x in r["tracks"] if x["disc"] == t["disc"]), default=t["n"]))
    num = str(t["n"]) + (f"/{total}" if total else "")
    png = bool(cover) and cover.startswith(b"\x89PNG")
    mime = "image/png" if png else "image/jpeg"
    album_artist = r["artist"] if preserve or r["kind"] == "feat" else artist
    lang = "rus" if re.search("[а-яё]", text + synced, re.I) else "eng"
    if isinstance(f, MP4):
        f["\xa9nam"], f["\xa9ART"], f["aART"], f["\xa9alb"] = (
            t["title"],
            t["artist"],
            album_artist,
            r["title"],
        )
        f["\xa9day"], f["\xa9gen"], f["\xa9lyr"] = r["date"], r["genre"], text
        f["trkn"], f["disk"] = [(t["n"], total)], [(t["disc"], 0)]
        if synced:
            f["----:com.apple.iTunes:SYNCEDLYRICS"] = [synced.encode("utf-8")]
        if cover:
            f["covr"] = [
                MP4Cover(cover, MP4Cover.FORMAT_PNG if png else MP4Cover.FORMAT_JPEG)
            ]
        f.save()
    elif path.suffix.lower() in (".mp3", ".wav"):
        if f.tags is None:
            f.add_tags()
        frames = [
            TIT2(3, t["title"]),
            TPE1(3, t["artist"]),
            TPE2(3, album_artist),
            TALB(3, r["title"]),
            TDRC(3, r["date"]),
            TRCK(3, num),
            TPOS(3, str(t["disc"])),
            TCON(3, r["genre"]),
        ]
        if cover:
            frames.append(APIC(3, mime, 3, "", cover))
        if text:
            frames.append(USLT(1, lang, "", text))
        lines = [
            (m[3], int(m[1]) * 60000 + round(float(m[2]) * 1000))
            for m in re.finditer(r"^\[(\d+):(\d{1,2}(?:\.\d+)?)\] ?(.*)$", synced, re.M)
        ]
        if lines:
            frames.append(SYLT(1, lang, 2, 1, "", lines))
        for frame in frames:
            f.tags.add(frame)
        f.save(v2_version=3)
    else:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, mime, cover or b""
        for key, value in dict(
            title=t["title"],
            artist=t["artist"],
            albumartist=album_artist,
            album=r["title"],
            date=r["date"],
            genre=r["genre"],
            tracknumber=str(t["n"]),
            tracktotal=str(total or ""),
            discnumber=str(t["disc"]),
            lyrics=text,
            syncedlyrics=synced,
        ).items():
            if value:
                f[key] = value
        if isinstance(f, FLAC):
            f.clear_pictures()
            if cover:
                f.add_picture(pic)
        elif cover:
            f["metadata_block_picture"] = base64.b64encode(pic.write()).decode()
        f.save()


def has_lyrics(path):
    tags = mutagen.File(path).tags or {}
    text = lambda v: str(v[0] if isinstance(v, list) else v)
    return any(
        k.lower().startswith(("uslt", "\xa9lyr", "lyrics")) and text(tags[k])
        for k in tags.keys()
    )


def place(src, artist, r, t, fallback_lyrics=""):
    """Копия готовится рядом под временным именем, чтобы обрыв не оставил битый файл в библиотеке."""
    dst = target(artist, r, t)
    dst = dst.with_name(dst.name + src.suffix.lower())
    dst.parent.mkdir(parents=True, exist_ok=True)
    if t.get("dz"):
        t["artist"] = ", ".join(
            c["name"]
            for c in api(f"https://api.deezer.com/track/{t.pop('dz')}")["contributors"]
        )
    cover = r.get("cover_data")
    if cover is None:
        url = r.get("cover")
        if url:
            with _cover_lock(url):
                cover = r.get("cover_data")
                if cover is None:
                    try:
                        cover = fetch(url)
                    except (OSError, urllib.error.HTTPError) as e:
                        print(f"  Обложка не скачалась для «{r['title']}»: {e}")
                        cover = b""
                    r["cover_data"] = cover
        else:
            cover = b""
            r["cover_data"] = cover
    try:
        text, synced = lyrics(t)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"  LRCLIB не ответил для «{t['title']}»: {e}")
        text = synced = ""
    if not text and fallback_lyrics:
        text = fallback_lyrics
    if not text:
        old_text, old_synced = read_lyrics(src)
        text, synced = old_text, old_synced or synced
    tmp = dst.with_name("~" + dst.name)
    try:
        shutil.copyfile(src, tmp)
        write_tags(tmp, artist, r, t, cover, text, synced)
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)
    if cover and dst.parent.name not in ("Синглы", "Фиты", "Без альбома"):
        (
            dst.parent / ("cover.png" if cover.startswith(b"\x89PNG") else "cover.jpg")
        ).write_bytes(cover)


def by_tags(src, artist, tags, guess, dur, releases):
    """Релиз из одного трека по собственным тегам файла: для того, чего нет в базах."""
    number = lambda k: int((re.match(r"\d+", tags[k]) or [0])[0])
    who, title = guess
    t = dict(
        n=number("tracknumber"),
        disc=number("discnumber") or 1,
        title=title,
        artist=tags["artist"] or who,
        dur=dur,
        url="",
    )
    if not share({norm(artist)}, names(FEAT.sub("", who))):
        return dict(
            kind="feat",
            title=tags["album"] or title,
            artist=who,
            date=tags["date"],
            genre=tags["genre"],
            cover=_art.get(src),
            cover_data=picture(src),
            tracks=[t],
        ), t
    known = next(
        (
            r
            for r in releases
            if r["kind"] in ("album", "ep")
            and tags["album"]
            and alike(r["title"], tags["album"]) >= 0.85
        ),
        None,
    )
    if known:
        return {**known, "tracks": [t]}, t
    year = (re.search(r"\d{4}", tags["date"]) or [""])[0]
    for folder in (ROOT / safe(artist) / "Альбомы").glob("* - *"):
        if tags["album"] and folder.name[7:].lower() == safe(tags["album"]).lower():
            year = folder.name[:4]
    return dict(
        kind="album" if tags["album"] else "loose",
        title=tags["album"],
        artist=artist,
        date=year,
        genre=tags["genre"],
        cover=_art.get(src),
        cover_data=picture(src),
        tracks=[t],
    ), t


def report(artist, releases, unknown, foreign):
    lines, have, total, silent = [], 0, 0, []
    for kind, head in (("album ep", "АЛЬБОМЫ"), ("single", "СИНГЛЫ"), ("feat", "ФИТЫ")):
        lines += ["", f"=== {head} ==="]
        for r in (r for r in releases if r["kind"] in kind):
            files = [existing(target(artist, r, t)) for t in r["tracks"]]
            have, total = have + sum(map(bool, files)), total + len(files)
            lines += [
                "",
                f"{r['date'][:4] or '????'}  {r['title']}  [{sum(map(bool, files))}/{len(files)}]",
            ]
            for t, f in zip(r["tracks"], files):
                lines.append(
                    f"  {'✓' if f else '—'} {t['n']:02} {t['artist']} - {t['title']}"
                    + ("" if f else f"   {t['url']}")
                )
                if f and not has_lyrics(f):
                    silent.append(f"  {t['artist']} - {t['title']}")
    base = ROOT / safe(artist)
    listed = {existing(target(artist, r, t)) for r in releases for t in r["tracks"]}
    extra = sorted(
        p for p in base.rglob("*") if p.suffix.lower() in AUDIO and p not in listed
    )
    if extra:
        lines += [
            "",
            "=== НЕТ В БАЗАХ ИЛИ ДРУГАЯ ВЕРСИЯ, РАЗЛОЖЕНЫ ПО СВОИМ ТЕГАМ ===",
            *(f"  {p.relative_to(base)}" for p in extra),
        ]
        silent += [f"  {p.stem}" for p in extra if not has_lyrics(p)]
        bare = [f"  {p.relative_to(base)}" for p in extra if not picture(p)]
        if bare:
            lines += ["", "=== БЕЗ ОБЛОЖКИ ===", *bare]
    if silent:
        lines += ["", "=== ТЕКСТ НЕ НАЙДЕН ===", *silent]
    if unknown:
        lines += [
            "",
            "=== НЕ ОПОЗНАНЫ, ОСТАЛИСЬ ТОЛЬКО ВО «ВХОДЯЩИХ» ===",
            *(f"  {p.relative_to(INBOX)}" for p in unknown),
        ]
    if foreign:
        lines += [
            "",
            "=== ПОХОЖЕ, ДРУГИЕ ИСПОЛНИТЕЛИ, ТОЖЕ ОСТАЛИСЬ ===",
            *(f"  {p.relative_to(INBOX)}" for p in foreign),
        ]
    folder = ROOT / safe(artist)
    folder.mkdir(exist_ok=True)
    head = [artist, f"Собрано {have} из {total} треков"]
    (folder / "Отчёт.txt").write_text("\n".join(head + lines), encoding="utf-8-sig")
    print(
        f"  {head[1]}, вне баз {len(extra)}, без текста {len(silent)}, не опознано {len(unknown)}, чужих {len(foreign)}"
    )
    print(f"  Подробности: {folder / 'Отчёт.txt'}")


def inbox():
    """Файлы от лучшего качества к худшему: из дублей в библиотеку попадёт первый."""
    good, bad = [], []
    for p in sorted(p for p in INBOX.rglob("*") if p.suffix.lower() in AUDIO):
        try:
            f = mutagen.File(p)
            good.append(
                (
                    p.suffix.lower() not in (".flac", ".wav"),
                    -getattr(f.info, "bitrate", 0),
                    p,
                    f.info.length,
                    info(p),
                )
            )
        except (AttributeError, mutagen.MutagenError):
            print(f"  файл не читается: {p.name}")
            bad.append(p)
    return [g[2:] for g in sorted(good, key=lambda g: g[:3])], bad


def store(src, artist, r, t, fallback_lyrics="", quiet=False):
    if existing(target(artist, r, t)):
        return False
    try:
        place(src, artist, r, t, fallback_lyrics=fallback_lyrics)
        if not quiet:
            with _print_lock:
                print(f"  + {target(artist, r, t).relative_to(ROOT)}", flush=True)
        return True
    except (OSError, RuntimeError, mutagen.MutagenError) as e:
        with _print_lock:
            print(f"  ! {src.name}: {e} (повторится при следующем запуске)", flush=True)
        return False


def download_missing(
    artist,
    releases,
    source="hitmo",
    cmd=None,
    multi_source=False,
    workers=4,
    on_progress=None,
    stop_event=None,
):
    """Параллельно скачивает недостающие треки и возвращает точный словарь статистики."""
    all_items = [(r, t) for r in releases for t in r["tracks"]]
    total_all = len(all_items)
    already = sum(1 for r, t in all_items if existing(target(artist, r, t)))
    stats = dict(
        total=total_all,
        already=already,
        downloaded=0,
        reused=0,
        not_found=0,
        failed=0,
        done=0,
        missing=0,
        have=already,
    )
    if source == "local" or not releases:
        return stats
    missing = [(r, t) for r, t in all_items if not existing(target(artist, r, t))]
    stats["missing"] = len(missing)
    if not missing:
        _log(f"  Все {total_all} треков уже на месте!", on_progress)
        return stats

    groups = collections.OrderedDict()
    for r, t in missing:
        sig = (norm(first_name(t["artist"])), norm(t["title"]), round(t["dur"]))
        groups.setdefault(sig, []).append((r, t))
    unique_jobs = list(groups.items())

    sources_label = "music.hitmo.net" if source == "hitmo" else "командой"
    if multi_source and source == "hitmo":
        sources_label = "music.hitmo.net + yt-dlp (запасной)"
    workers = max(1, min(int(workers or 1), 8))
    _log(
        f"  В библиотеке {already}/{total_all} | не хватает {len(missing)} "
        f"({len(unique_jobs)} уник.) — качаю с {sources_label} в {workers} поток(а)...",
        on_progress,
    )
    if on_progress:
        on_progress("stats", dict(stats), None)

    stats_lock = threading.Lock()
    retry_jobs = []
    t0 = time.monotonic()

    def _track_payload(status, r, t, src_label="—", path="", note=""):
        kind_map = {"album": "Альбом", "ep": "EP", "single": "Сингл", "feat": "Фит", "loose": "Без альбома"}
        year = (r.get("date") or "")[:4]
        rel = r.get("title") or kind_map.get(r.get("kind"), "")
        if r.get("kind") in ("album", "ep") and year:
            album_col = f"{year} · {rel}"
        elif r.get("kind") == "feat":
            album_col = f"Фит · {rel}" if rel else "Фит"
        elif r.get("kind") == "single":
            album_col = f"Сингл · {year}" if year else "Сингл"
        else:
            album_col = rel
        return {
            "status": status,
            "title": f"{t['artist']} — {t['title']}" if r.get("kind") == "feat" else t["title"],
            "artist": t["artist"],
            "release": album_col,
            "source": src_label,
            "path": str(path) if path else "",
            "note": note,
        }

    def _finish_group(status, group_items, msg, track_info=None):
        with stats_lock:
            stats["done"] += len(group_items)
            if status == "downloaded":
                stats["downloaded"] += 1
                stats["reused"] += max(0, len(group_items) - 1)
            elif status == "reused":
                stats["reused"] += len(group_items)
            elif status == "not_found":
                stats["not_found"] += len(group_items)
            elif status == "failed":
                stats["failed"] += len(group_items)
            stats["have"] = stats["already"] + stats["downloaded"] + stats["reused"]
            snap = dict(stats)
        if msg:
            _log(msg, None)
        if on_progress:
            if track_info is not None:
                on_progress("track", snap, track_info)
            else:
                on_progress("stats", snap, msg)

    def _run_job(idx, sig, group_items, is_retry=False):
        if stop_event and stop_event.is_set():
            return
        r0, t0_item = group_items[0]
        dst0 = target(artist, r0, t0_item)
        if existing(dst0):
            placed = existing(dst0)
            for r, t in group_items[1:]:
                store(placed, artist, r, t, quiet=True)
            _finish_group(
                "reused",
                group_items,
                None,
                _track_payload("reused", r0, t0_item, "дубль", placed, f"+{len(group_items) - 1}" if len(group_items) > 1 else ""),
            )
            return
        prefix = f"  [{idx}/{len(unique_jobs)}]" + (" (повтор)" if is_retry else "")
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                if source == "hitmo":
                    path, meta = fetch_from_hitmo(artist, t0_item, tmp_dir)
                    if not path and multi_source:
                        path, meta = fetch_from_ytdlp(artist, t0_item, tmp_dir)
                else:
                    path, meta = fetch_from_cmd(cmd, artist, t0_item, tmp_dir)
            except (
                OSError,
                RuntimeError,
                subprocess.TimeoutExpired,
                urllib.error.HTTPError,
                ValueError,
            ) as e:
                if not is_retry:
                    with stats_lock:
                        retry_jobs.append((idx, sig, group_items))
                    _log(f"{prefix} ! {t0_item['artist']} - {t0_item['title']}: {e} (в очередь повтора)", on_progress)
                    return
                _finish_group(
                    "failed",
                    group_items,
                    f"{prefix} ! {t0_item['artist']} - {t0_item['title']}: {e}",
                    _track_payload("failed", r0, t0_item, "—", "", str(e)[:80]),
                )
                return
            if not path:
                _finish_group(
                    "not_found",
                    group_items,
                    f"{prefix} — {t0_item['artist']} - {t0_item['title']} (не найден)",
                    _track_payload("not_found", r0, t0_item, "—", "", "не найден"),
                )
                return
            try:
                mf = mutagen.File(path)
                got_dur = mf.info.length
            except (AttributeError, mutagen.MutagenError):
                _finish_group(
                    "failed",
                    group_items,
                    f"{prefix} ! {t0_item['artist']} - {t0_item['title']}: битый аудиофайл",
                    _track_payload("failed", r0, t0_item, "—", "", "битый файл"),
                )
                return
            if t0_item["dur"] and abs(got_dur - t0_item["dur"]) > 15:
                _finish_group(
                    "not_found",
                    group_items,
                    f"{prefix} — {t0_item['artist']} - {t0_item['title']} (длина {got_dur:.0f}с вместо {t0_item['dur']:.0f}с)",
                    _track_payload("not_found", r0, t0_item, "—", "", f"длина {got_dur:.0f}с ≠ {t0_item['dur']:.0f}с"),
                )
                return
            fb_text = ""
            if meta and meta.get("source", "hitmo") == "hitmo" and meta.get("hasText"):
                fb_text = hitmo_lyrics(meta.get("id"))
            if store(path, artist, r0, t0_item, fallback_lyrics=fb_text, quiet=True):
                placed = existing(dst0)
                if placed:
                    for r, t in group_items[1:]:
                        if not existing(target(artist, r, t)):
                            store(placed, artist, r, t, fallback_lyrics=fb_text, quiet=True)
                with stats_lock:
                    cur_have = stats["already"] + stats["downloaded"] + stats["reused"] + len(group_items)
                extra_dup = f" (+{len(group_items) - 1} дубл.)" if len(group_items) > 1 else ""
                src_name = (meta or {}).get("source") or ("hitmo" if source == "hitmo" else "cmd")
                src_tag = f" [{src_name}]" if src_name not in (None, "hitmo") else ""
                _finish_group(
                    "downloaded",
                    group_items,
                    f"{prefix} + {dst0.relative_to(ROOT)}{extra_dup}{src_tag}  [{cur_have}/{total_all}]",
                    _track_payload("downloaded", r0, t0_item, src_name, placed, f"+{len(group_items) - 1} дубл." if len(group_items) > 1 else ""),
                )
            else:
                _finish_group(
                    "failed",
                    group_items,
                    f"{prefix} ! {t0_item['artist']} - {t0_item['title']}: не удалось сохранить",
                    _track_payload("failed", r0, t0_item, "—", "", "ошибка записи"),
                )

    if workers == 1:
        for idx, (sig, group_items) in enumerate(unique_jobs, 1):
            if stop_event and stop_event.is_set():
                break
            _run_job(idx, sig, group_items)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_run_job, idx, sig, group_items) for idx, (sig, group_items) in enumerate(unique_jobs, 1)]
            for f in as_completed(futs):
                if stop_event and stop_event.is_set():
                    pool.shutdown(wait=False, cancel_futures=True)
                    break
                f.result()

    if retry_jobs and not (stop_event and stop_event.is_set()):
        _log(f"  Повторная попытка для {len(retry_jobs)} треков после сетевых ошибок...", on_progress)
        time.sleep(2)
        for idx, sig, group_items in retry_jobs:
            if stop_event and stop_event.is_set():
                break
            _run_job(idx, sig, group_items, is_retry=True)

    elapsed = time.monotonic() - t0
    _log(
        f"  Итого за {elapsed:.1f} с: в библиотеке {stats['have']}/{stats['total']} "
        f"(скачано {stats['downloaded']}, дублей {stats['reused']}, уже было {stats['already']}, "
        f"не найдено {stats['not_found']}, ошибок {stats['failed']})",
        on_progress,
    )
    if on_progress:
        on_progress("stats", dict(stats), None)
    return stats


# ─── Запасной загрузчик (yt-dlp) ───────────────────────────────────────────

_YTDLP_WARNED = False


def fetch_from_ytdlp(artist, t, tmp_dir):
    """Запасной поиск и скачивание через yt-dlp (если установлен в системе)."""
    global _YTDLP_WARNED
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        if not _YTDLP_WARNED:
            print("  ! Для --multi-source установи yt-dlp: pip install yt-dlp")
            _YTDLP_WARNED = True
        return None, None
    clean_title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    first = first_name(t["artist"])
    query = f"ytsearch5:{first} {clean_title} audio"
    res = subprocess.run(
        [ytdlp, "--dump-json", "--no-playlist", "--skip-download", query],
        capture_output=True,
        text=True,
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0:
        return None, None
    want_alt = set(ALT_VERSION.findall(t["title"]))
    best = None
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        try:
            info = json.loads(line)
        except ValueError:
            continue
        title = info.get("title") or ""
        dur = info.get("duration") or 0
        if t["dur"] and abs(dur - t["dur"]) > 12:
            continue
        if set(ALT_VERSION.findall(title)) - want_alt:
            continue
        score = _hitmo_alike(title, t["title"])
        if norm(clean_title) in norm(title):
            score = max(score, 0.85)
        if score < 0.75:
            continue
        dur_diff = abs(dur - t["dur"]) if t["dur"] else 0
        rank = (-dur_diff, round(score, 2))
        if best is None or rank > best[0]:
            best = (rank, info)
    if not best:
        return None, None
    url = best[1].get("webpage_url") or best[1].get("url")
    if not url:
        return None, None
    out_tmpl = str(Path(tmp_dir) / "yt.%(ext)s")
    dl = subprocess.run(
        [ytdlp, "-f", "bestaudio[ext=m4a]/bestaudio", "--no-playlist", "-o", out_tmpl, url],
        capture_output=True,
        text=True,
        timeout=180,
        encoding="utf-8",
        errors="replace",
    )
    if dl.returncode != 0:
        raise RuntimeError(f"yt-dlp: {(dl.stderr or dl.stdout).strip()[:160]}")
    files = sorted(
        (p for p in Path(tmp_dir).iterdir() if p.is_file() and p.suffix.lower() in AUDIO),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not files:
        return None, None
    return files[0], {"source": "yt-dlp", "hasText": False}


def run(
    query,
    files,
    unknown=(),
    auto=False,
    source="local",
    cmd=None,
    ai_search=False,
    ai_model="deepseek-v4.1-flash-1017-free",
    multi_source=False,
    workers=4,
    use_mb=False,
    refresh=False,
    on_progress=None,
    stop_event=None,
):
    """Раскладывает файлы исполнителя и (при необходимости) докачивает недостающие."""
    _log(f"\n{query}", on_progress)
    try:
        try:
            artist, releases = discography(query, use_mb=use_mb, refresh=refresh, on_progress=on_progress)
        except TypeError:
            artist, releases = discography(query)
    except LookupError as e:
        if not auto:
            raise
        _log(f"  {e}, раскладываю по тегам", on_progress)
        artist, releases = query, []

    if ai_search:
        _log("  Ищу дополнительные треки через AI (WellFlow)...", on_progress)
        releases = ai_enrich_artist(artist, releases, model=ai_model)

    tracks = [t for r in releases for t in r["tracks"]]
    about = lambda who, title: share(
        {norm(artist), norm(query)}, performers(dict(artist=who, title=title))
    )
    done, unknown, foreign = set(), list(unknown), []
    for src, dur, tags in files:
        if stop_event and stop_event.is_set():
            break
        options = guesses(src, tags)
        album = [
            t
            for r in releases
            if tags["album"] and alike(r["title"], tags["album"]) >= 0.85
            for t in r["tracks"]
        ]
        find = lambda g: (
            match(artist, tracks, g, dur) or match(artist, album, g, dur, 15)
        )
        hit = next((m for g in options if (m := find(g))), None)
        if not hit and all(who and not about(who, title) for who, title in options):
            foreign.append(src)
            continue
        if not hit and (heard := listen(src)):
            hit = find(heard)
            options.insert(1 if tags["title"] else 0, heard)
            if not hit and not any(about(*g) for g in options):
                foreign.append(src)
                continue
        if hit:
            for r in releases:
                for t in r["tracks"]:
                    if same(t, hit):
                        store(src, artist, r, t)
        elif own := next((g for g in options if about(*g)), None):
            store(src, artist, *by_tags(src, artist, tags, own, dur, releases))
        else:
            unknown.append(src)
            continue
        done.add(src)
    if not auto and not (stop_event and stop_event.is_set()):
        download_missing(
            artist,
            releases,
            source=source,
            cmd=cmd,
            multi_source=multi_source,
            workers=workers,
            on_progress=on_progress,
            stop_event=stop_event,
        )
    report(artist, releases, *(([], []) if auto else (unknown, foreign)))
    return done


def first_name(who):
    return re.split(r"\s*(?:,|&|;|/|\bfeat\b\.?|\bft\b\.?)\s*", who, flags=re.I)[
        0
    ].strip()


def fans(name):
    found = (
        api("https://api.deezer.com/search/artist", q=name, limit=10)["data"]
        if name
        else []
    )
    return max((a["nb_fan"] for a in found if norm(a["name"]) == norm(name)), default=0)


def owner(src, tags):
    """Главный исполнитель файла: теги, затем звук, затем имя файла."""
    who = tags["albumartist"] or tags["artist"] or (listen(src) or [""])[0]
    if who:
        return first_name(who)
    return max((first_name(who) for who, _ in guesses(src, tags)), key=fans)


def sort_everything():
    files, lost = inbox()
    queue = files
    owners = {src: owner(src, tags) for src, _, tags in queue}
    lost += [src for src, _, _ in queue if not owners[src]]
    queue = [f for f in queue if owners[f[0]]]
    print(
        f"Файлов {len(queue)}, исполнителей {len({norm(owners[f[0]]) for f in queue})}, на каждого 1–3 минуты"
    )
    while queue:
        top = collections.Counter(norm(owners[f[0]]) for f in queue).most_common(1)[0][0]
        name = next(owners[f[0]] for f in queue if norm(owners[f[0]]) == top)
        done = run(name, files, auto=True)
        lost += [f[0] for f in queue if norm(owners[f[0]]) == top and f[0] not in done]
        queue = [f for f in queue if f[0] not in done and norm(owners[f[0]]) != top]
    if lost:
        print(
            "\nНе удалось разобрать, остались в исходной папке:",
            *(f"  {p.relative_to(INBOX)}" for p in lost),
            sep="\n",
        )


def parse_args(argv):
    parser = argparse.ArgumentParser(
        add_help=True, description="Сбор дискографии, скачивание и раскладка музыки."
    )
    parser.add_argument("queries", nargs="*", help="Имя исполнителя или путь к папке")
    parser.add_argument(
        "--source",
        choices=("hitmo", "local", "cmd"),
        default="hitmo",
        help="Откуда докачивать недостающие треки (по умолчанию: hitmo)",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Не скачивать, только разобрать папку «Входящие»",
    )
    parser.add_argument(
        "--cmd",
        default=None,
        help="Своя команда скачивания ({artist}, {title}, {duration}, {query}, {out})",
    )
    parser.add_argument(
        "--ai-search",
        action="store_true",
        help="AI-поиск всех треков (DeepSeek/GPT через WellFlow) + официальные платформы",
    )
    parser.add_argument(
        "--ai-model",
        default="deepseek-v4.1-flash-1017-free",
        choices=("deepseek-v4.1-flash-1017-free", "gpt-6.2-sol-free"),
        help="AI модель для поиска треков (по умолчанию: deepseek-v4.1-flash)",
    )
    parser.add_argument(
        "--multi-source",
        action="store_true",
        help="Запасной поиск через yt-dlp, если music.hitmo.net не нашёл трек",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Количество параллельных потоков скачивания (1–8, по умолчанию: 4)",
    )
    parser.add_argument(
        "--musicbrainz",
        action="store_true",
        help="Дополнительно искать фиты и треки через MusicBrainz (без ИИ)",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Игнорировать 24-часовой кэш дискографии и загрузить заново",
    )
    args = parser.parse_args(argv)
    if args.no_download:
        args.source = "local"
    elif args.cmd:
        args.source = "cmd"
    elif args.source == "cmd":
        parser.error("для --source cmd нужно указать шаблон команды через --cmd")
    return args


def main():
    global INBOX
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    INBOX.mkdir(exist_ok=True)
    args = parse_args(sys.argv[1:])
    queries = args.queries or [
        input("Исполнитель (или просто Enter, чтобы разобрать всю папку): ").strip()
    ]
    for query in queries:
        try:
            if Path(query).is_absolute() and Path(query).is_dir():
                INBOX = Path(query).resolve()
                if INBOX == ROOT or INBOX in ROOT.parents:
                    raise LookupError(
                        "выбери папку с исходными файлами, а не всю библиотеку"
                    )
                query = ""
            if query:
                run(
                    query,
                    *inbox(),
                    source=args.source,
                    cmd=args.cmd,
                    ai_search=getattr(args, "ai_search", False),
                    ai_model=getattr(args, "ai_model", "deepseek-v4.1-flash-1017-free"),
                    multi_source=getattr(args, "multi_source", False),
                    workers=getattr(args, "workers", 4),
                    use_mb=getattr(args, "musicbrainz", False),
                    refresh=getattr(args, "refresh", False),
                )
            else:
                sort_everything()
        except (LookupError, OSError, RuntimeError) as e:
            print(f"  Ошибка: {e}")


if __name__ == "__main__":
    main()
