"""Собирает дискографию исполнителя, скачивает недостающие треки (по умолчанию с music.hitmo.net)
и раскладывает всё по альбомам с обложками и текстами.

    python music.py                       спросит имя; пустой ввод разберёт всю папку по тегам
    python music.py "OG Buda" heronwater  сразу несколько (сначала «Входящие», остальное докачает)
    python music.py "OG Buda" --no-download   только разложить файлы из «Входящие»
    python music.py "OG Buda" --cmd "my-dl {artist} - {title} -o {out}"
    python music.py "D:\\Загрузки"         разобрать другую папку (её можно перетащить на music.bat)

Исходники во «Входящих» не меняются и не удаляются: в папку исполнителя кладутся копии.
"""
import argparse, asyncio, base64, collections, difflib, json, os, re, shutil, ssl, subprocess, sys, tempfile, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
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


# ---------- сеть ----------

# в хранилище Windows нет корневого сертификата CDN, где лежат обложки Deezer
TLS = ssl.create_default_context(cafile=certifi.where())

def fetch(url, **params):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MusicSorter/1.0"})
            with urllib.request.urlopen(req, timeout=40, context=TLS) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (403, 429, 500, 502, 503, 504) or attempt == 5:
                raise
        except OSError:
            if attempt == 5:
                raise
        time.sleep(3 * 2 ** attempt)


def api(url, **params):
    for _ in range(6):
        data = json.loads(fetch(url, **params))
        # Deezer сообщает о превышении лимита в теле ответа с кодом 200
        if not (isinstance(data, dict) and data.get("error")):
            return data
        time.sleep(5)
    raise RuntimeError(f"{url}: {data['error']}")


def itunes(path, **params):
    time.sleep(3)  # лимит Apple: около 20 запросов в минуту
    return api(f"https://itunes.apple.com/{path}", **params)["results"]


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
TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "ju", "я": "ja"})
FEAT = re.compile(r"[(\[]\s*(?:feat|ft|prod|при уч)\b[^)\]]*[)\]]|\s(?:feat|ft)\.?\s.*$", re.I)
FEAT_NAMES = re.compile(r"\b(?:feat|ft)\b\.?\s*([^)\]]+)", re.I)
VERSION = re.compile(r"remix|acoustic|live|instrumental|slow|sped|speed|clean|radio|mix|demo|cover|ремикс|акустик", re.I)
HITS = re.compile(r"\bhits\b|best of|лучшее|антология", re.I)


def norm(s):
    s = FEAT.sub("", s).lower()
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    # «Cкучаю» с латинской C: внутри русского слова латинские двойники считаем кириллицей
    words = [w.translate(LOOKALIKE) if re.search("[а-я]", w) else w for w in re.findall(r"\w+", s)]
    return " ".join(words).translate(TRANSLIT) or s.strip()


def ratio(a, b):
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def alike(a, b):
    # длинный общий хвост «(ROCK REMIX)» не должен делать похожими разные песни
    head = ratio(*(norm(re.split(r"(?<=\S)\s*[(\[]", FEAT.sub("", x))[0]) for x in (a, b)))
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
    return names(track["artist"]) | {n for m in FEAT_NAMES.findall(track["title"]) for n in names(m)}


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
    best = max(exact or [a for a in dz if ratio(norm(query), norm(a["name"])) >= 0.8], key=lambda a: a["nb_fan"], default=None)
    name = best["name"] if best else query
    if best and not exact:
        print(f"  «{query}» нет, похоже, это {name}")
    it = [a for a in itunes("search", term=name, entity="musicArtist", limit=10, country="RU")
          if norm(a["artistName"]) == norm(name)]
    if not best and not it:
        near = ", ".join(a["name"] for a in dz[:5])
        raise LookupError(f"исполнитель «{query}» не найден" + (f"; может быть: {near}" if near else ""))
    return (it[0]["artistName"] if it else name), best and best["id"], [a["artistId"] for a in it]


def it_track(t):
    return dict(n=t.get("trackNumber", 1), disc=t.get("discNumber", 1), title=t["trackName"], artist=t["artistName"],
                dur=t.get("trackTimeMillis", 0) / 1000, url=re.sub(r"/album/[^/]+/(\d+\?i=\d+).*", r"/album/\1", t.get("trackViewUrl", "")))


def it_release(c, tracks, artist):
    title = c["collectionName"]
    kind = "single" if title.endswith(" - Single") else "ep" if title.endswith(" - EP") else "album"
    credit = c.get("collectionArtistName") or c["artistName"]
    if norm(artist) not in names(credit):
        kind = "feat"
    return dict(src="it", kind=kind, title=re.sub(r" - (Single|EP)$", "", title), artist=credit,
                date=c.get("releaseDate", "")[:10], genre=c.get("primaryGenreName", ""),
                cover=c["artworkUrl100"].replace("100x100bb", "1200x1200bb"), tracks=tracks)


def itunes_releases(artist, aid):
    out, seen = [], set()
    for country in ("RU", "US"):  # в US бывает то, что снято с российской витрины
        albums = [c for c in itunes("lookup", id=aid, entity="album", limit=200, country=country)
                  if c["wrapperType"] == "collection" and c["collectionId"] not in seen]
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
            for t in itunes("lookup", id=",".join(str(c["collectionId"]) for c in b), entity="song",
                            limit=200, country=country):
                if t["wrapperType"] == "track" and t.get("kind") == "song":
                    tracks.setdefault(t["collectionId"], []).append(it_track(t))
        out += [it_release(c, tracks[c["collectionId"]], artist) for c in albums if c["collectionId"] in tracks]
        # фиты, спрятанные внутри чужих альбомов
        songs = itunes("lookup", id=aid, entity="song", limit=200, country=country)
        songs += itunes("lookup", id=aid, entity="song", limit=200, country=country, sort="recent")
        songs += itunes("search", term=artist, entity="song", limit=200, country=country)
        for t in songs:
            if t["wrapperType"] == "track" and t.get("kind") == "song" and t.get("collectionId") not in seen \
                    and norm(artist) in performers(it_track(t)):
                r = it_release(t, [it_track(t)], artist)
                r["kind"] = "feat"
                out.append(r)
    return out


def deezer_releases(artist, aid):
    out, own = [], set()
    track = lambda t: dict(n=t.get("track_position", 1), disc=t.get("disk_number", 1), title=t["title"],
                           artist=", ".join(c["name"] for c in t.get("contributors", [])) or t["artist"]["name"],
                           dur=t["duration"], url=t["link"], dz=None if t.get("contributors") else t["id"])
    albums = deezer_all(f"artist/{aid}/albums")
    with ThreadPoolExecutor(6) as pool:
        listings = list(pool.map(lambda a: deezer_all(f"album/{a['id']}/tracks"), albums))
    for a, listing in zip(albums, listings):
        own.add(a["id"])
        if tracks := [track(t) for t in listing]:
            kind = {"single": "single", "ep": "ep"}.get(a["record_type"], "album")
            out.append(dict(src="dz", kind=kind, title=a["title"], artist=artist, date=a["release_date"], genre="",
                            cover=a["cover_xl"], tracks=tracks))
    for t in deezer_all(f"artist/{aid}/top"):
        if t["album"]["id"] not in own and norm(artist) in performers(track(t)):
            out.append(dict(src="dz", kind="feat", title=t["album"]["title"], artist=t["artist"]["name"], date="",
                            genre="", cover=t["album"]["cover_xl"], tracks=[track(t)]))
    return out


def same_release(a, b):
    days = abs((date.fromisoformat(a["date"]) - date.fromisoformat(b["date"])).days) if a["date"] and b["date"] else 999
    if alike(a["title"], b["title"]) >= 0.9 and (days <= 60 or len(a["tracks"]) == len(b["tracks"])):
        return any(same(x, y, 6) for x in a["tracks"] for y in b["tracks"])
    # «2DNL» и «2 DAYS NO LEAN»: названия разные, но дата и длительности всех треков совпали;
    # внутри одного источника верим этому только на альбомах, у синглов возможна случайность
    return ((a["src"] != b["src"] or len(a["tracks"]) > 3) and days <= 3 and len(a["tracks"]) == len(b["tracks"])
            and all(abs(x["dur"] - y["dur"]) <= 3 for x, y in zip(a["tracks"], b["tracks"])))


def uncensor(old, new):
    """Apple прячет мат звёздочками; берём название из Deezer."""
    if "**" in old["title"] and "**" not in new["title"]:
        old["title"] = new["title"]


def merge(releases):
    releases = [r for r in releases if "DJ Mix" not in r["title"]]
    # Deezer записывает чужие синглы и на гостя; если Apple считает трек фитом, верим Apple
    guest = [t for r in releases if r["kind"] == "feat" and r["src"] == "it" for t in r["tracks"]]
    home = [t for r in releases if r["kind"] != "feat" and r["src"] == "it" for t in r["tracks"]]
    guest = [t for t in guest if not any(same(t, h) for h in home)]
    own = []
    for r in (r for r in releases if r["kind"] != "feat"):
        if r["src"] == "dz" and r["kind"] == "single" and all(any(same(t, g) for g in guest) for t in r["tracks"]):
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
    main = [t for r in own if r["kind"] != "single" and not HITS.search(r["title"]) for t in r["tracks"]]
    for r in own:
        if r["kind"] == "single":
            r["tracks"] = [t for t in r["tracks"] if not any(same(t, m, 6) for m in main)]
    own = [r for r in own if r["tracks"]]
    known = [t for r in own for t in r["tracks"]] + main
    for r in (r for r in releases if r["kind"] == "feat"):
        new = [t for t in r["tracks"] if not any(same(t, k, 6) for k in known)]
        if new:
            own.append({**r, "tracks": new})
            known += new
    return sorted(own, key=lambda r: r["date"])


def discography(query):
    artist, dz, it = find_artist(query)
    print(f"  {artist}: собираю дискографию, это 1–3 минуты")
    deezer = deezer_releases(artist, dz) if dz else []
    releases = itunes_releases(artist, it[0]) if it else []
    for extra in it[1:]:  # второй профиль с тем же именем берём, только если его релизы подтверждает Deezer
        found = itunes_releases(artist, extra)
        if any(same_release(a, b) for a in found for b in deezer if "feat" not in (a["kind"], b["kind"])):
            releases += found
    releases += deezer
    return artist, merge(releases)


# ---------- раскладка ----------

def safe(s):
    s = s.replace(":", " -").replace('"', "'").replace("/", "-").replace("\\", "-").replace("|", "-")
    s = re.sub(r'[<>?*\x00-\x1f]', "", s)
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
    return base / ("Синглы" if r["kind"] == "single" else "Альбомы") / folder / f"{number} - {title}"


def existing(path):
    return next((p for e in AUDIO if (p := path.with_name(path.name + e)).exists()), None)


SITE = re.compile(r"[\[(]?\s*(?:https?://)?(?:www\.)?[\w-]+\.(?:com|net|org|ru|me|fm|info|cc|club|pro|online|su|ua|biz|top)\b/?\s*[\])]?", re.I)
NOBODY = re.compile(r"^(?:unknown.*|неизвест.*|various.*|разные.*|va|track\s*\d*|трек\s*\d*|без названия)$", re.I)
WAV_KEYS = dict(title="TIT2", artist="TPE1", albumartist="TPE2", album="TALB", date="TDRC", tracknumber="TRCK",
                discnumber="TPOS", genre="TCON")


def tidy(s):
    """Чинит теги: кодировка, адреса сайтов, заглушки вроде Unknown Artist."""
    if re.search("[À-ÿ]{3}", s):
        try:
            s = s.encode("latin-1").decode("cp1251")  # старые mp3 хранят кириллицу под видом latin-1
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
    stem = re.sub(r"\s*(?:\(\d\)|[\[(]?\d{3}\s?kbps[\])]?|(?<=\s)\d{5,})$", "", stem, flags=re.I)
    stem = re.sub(r"^\d{1,3}(?:\s*[.)]\s*|\s*-\s+|\s+(?=\D))", "", stem).strip(" -")
    a, dash, b = re.sub(r"\s[–—]\s", " - ", stem).partition(" - ")
    return out + ([(a, b), (b, a)] if dash else [(who, stem)])


def match(artist, tracks, guess, dur, tol=6):
    """Уверенно совпавший трек, либо None."""
    who, title = guess
    scored = []
    for t in tracks:
        if abs(t["dur"] - dur) > tol or (who and not share(names(who), performers(t) | {norm(artist)})):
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
        except Exception as e:  # неофициальный сервис: любой его сбой не должен ронять раскладку
            print(f"  Shazam не ответил для {path.name}: {e}")
            _heard[path] = None
    return _heard[path]


def lyrics(t):
    """(обычный текст, текст с таймингом) из LRCLIB."""
    title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    first = re.split(r"\s*[,&]\s*", t["artist"])[0]
    for query in (dict(artist_name=first, track_name=title), dict(q=f"{first} {title}")):
        found = [x for x in api("https://lrclib.net/api/search", **query)
                 if abs((x["duration"] or 0) - t["dur"]) <= 4 and alike(x["trackName"].split(" - ")[-1], title) >= 0.85
                 and names(x["artistName"]) & performers(t) and (x["plainLyrics"] or x["syncedLyrics"])]
        if found:
            best = max(found, key=lambda x: bool(x["syncedLyrics"]))
            synced = best["syncedLyrics"] or ""
            return best["plainLyrics"] or re.sub(r"\[[\d:.]+\]\s?", "", synced), synced
    return "", ""


def hitmo_names(text):
    """Разбивает строку исполнителей с hitmo.net, где часто пишут 'A and B'."""
    parts = re.split(r"\s*(?:,|&|;|/|\bfeat\b\.?|\bft\b\.?|\band\b|\sx\s)\s*", text, flags=re.I)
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
                if isinstance(item, dict) and item.get("download") and item.get("title"):
                    tracks.append(item)
    return tracks


def hitmo_parse_lyrics(html, track_id):
    """Извлекает текст трека из RSC-чанка страницы music.hitmo.net/track/<id>."""
    chunks = _rsc_chunks(html)
    refs = []
    id_re = re.compile(rf'"id":{track_id}(?!\d)')
    for s in chunks:
        for m_id in id_re.finditer(s):
            snippet = s[m_id.start():m_id.start() + 2000]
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
                raw = s[m.end():].encode("utf-8")
                nbytes = int(m.group(1), 16)
                return raw[:nbytes].decode("utf-8", "replace").strip()
    return ""


_hitmo_cache = {}


def hitmo_search(query):
    key = norm(query)
    if not key:
        return []
    if key not in _hitmo_cache:
        time.sleep(0.35)
        url = "https://music.hitmo.net/search/" + urllib.parse.quote(query.strip())
        html = fetch(url).decode("utf-8", "replace")
        _hitmo_cache[key] = hitmo_parse_search(html)
    return _hitmo_cache[key]


def hitmo_lyrics(track_id):
    if not track_id:
        return ""
    try:
        time.sleep(0.25)
        html = fetch(f"https://music.hitmo.net/track/{track_id}").decode("utf-8", "replace")
        return hitmo_parse_lyrics(html, track_id)
    except (OSError, urllib.error.HTTPError, ValueError):
        return ""


def _hitmo_clean_title(title):
    s = re.sub(r"\s*\((?:single|album|ep)\s*\d{0,4}\)\s*$", "", title, flags=re.I)
    return s.strip()


def hitmo_pick(artist, t, candidates, tol=6):
    """Выбирает лучшее совпадение с music.hitmo.net: длительность, исполнитель, название, битрейт."""
    want_who = performers(t) | {norm(artist)}
    want_title = t["title"]
    scored = []
    for c in candidates:
        dur = c.get("duration") or 0
        if t["dur"] and abs(dur - t["dur"]) > tol:
            continue
        c_artist = c.get("artist") or ""
        c_title = _hitmo_clean_title(c.get("title") or "")
        c_ver = c.get("version") or ""
        c_who = hitmo_names(c_artist) | {n for m in FEAT_NAMES.findall(c_title + " " + c_ver) for n in hitmo_names(m)}
        if not share(c_who, want_who):
            continue
        if set(VERSION.findall(c_ver)) - set(VERSION.findall(want_title)):
            continue
        # сравним полное название и без хвоста version
        score = alike(c_title, want_title)
        if c_ver and c_title.lower().endswith(f"({c_ver.lower()})"):
            score = max(score, alike(c_title[:-(len(c_ver) + 2)].strip(), want_title))
        if score < 0.82:
            continue
        br = int(c.get("bitrate") or 0)
        size = int(c.get("size") or 0)
        dur_diff = abs(dur - t["dur"]) if t["dur"] else 0
        scored.append((score >= 0.92, br >= 256, -dur_diff, round(score, 2), br, size, c))
    if not scored:
        return None
    scored.sort(key=lambda x: x[:-1], reverse=True)
    return scored[0][-1]


def hitmo_download(url, dst):
    """Скачивает MP3 с hitmo.net во временный путь с повторами."""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MusicSorter/1.0"})
            with urllib.request.urlopen(req, timeout=60, context=TLS) as r, open(dst, "wb") as out:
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
        time.sleep(2 * 2 ** attempt)
    return None


def fetch_from_hitmo(artist, t, tmp_dir):
    """Ищет и скачивает трек с music.hitmo.net; возвращает (Path, hitmo_meta) или (None, None)."""
    clean_title = re.sub(r"\s+", " ", FEAT.sub("", t["title"])).strip()
    first = first_name(t["artist"])
    queries = []
    for q in (f"{first} {clean_title}", f"{artist} {clean_title}", clean_title):
        if q.strip() and norm(q) not in {norm(x) for x in queries}:
            queries.append(q.strip())
    best = None
    for q in queries:
        found = hitmo_search(q)
        pick = hitmo_pick(artist, t, found)
        if pick:
            best = pick
            break
    if not best:
        return None, None
    out = Path(tmp_dir) / "dl.mp3"
    hitmo_download(best["download"], out)
    return out, best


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
    res = subprocess.run(cmd, shell=True, cwd=tmp_dir, timeout=180, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"команда завершилась с кодом {res.returncode}: {(res.stderr or res.stdout).strip()[:200]}")
    files = sorted((p for p in Path(tmp_dir).iterdir() if p.is_file() and p.suffix.lower() in AUDIO),
                   key=lambda p: p.stat().st_size, reverse=True)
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
            synced = "\n".join(f"[{ms // 60000:02}:{(ms % 60000) / 1000:05.2f}]{line}" for line, ms in items)
        elif kl == "\xa9lyr" and not plain:
            plain = str(v[0] if isinstance(v, list) else v)
        elif kl == "lyrics" and not plain:
            plain = str(v[0] if isinstance(v, list) else v)
        elif kl == "syncedlyrics" and not synced:
            synced = str(v[0] if isinstance(v, list) else v)
    return plain, synced


def write_tags(path, artist, r, t, cover, text, synced):
    f = mutagen.File(path)
    f.delete()
    total = max([x["n"] for x in r["tracks"] if x["disc"] == t["disc"]])
    png = bool(cover) and cover.startswith(b"\x89PNG")
    mime = "image/png" if png else "image/jpeg"
    album_artist = r["artist"] if r["kind"] == "feat" else artist
    lang = "rus" if re.search("[а-яё]", text + synced, re.I) else "eng"
    if isinstance(f, MP4):
        f["\xa9nam"], f["\xa9ART"], f["aART"], f["\xa9alb"] = t["title"], t["artist"], album_artist, r["title"]
        f["\xa9day"], f["\xa9gen"], f["\xa9lyr"] = r["date"], r["genre"], text
        f["trkn"], f["disk"] = [(t["n"], total)], [(t["disc"], 0)]
        if cover:
            f["covr"] = [MP4Cover(cover, MP4Cover.FORMAT_PNG if png else MP4Cover.FORMAT_JPEG)]
        f.save()
    elif path.suffix.lower() in (".mp3", ".wav"):
        if f.tags is None:
            f.add_tags()
        frames = [TIT2(3, t["title"]), TPE1(3, t["artist"]), TPE2(3, album_artist), TALB(3, r["title"]),
                  TDRC(3, r["date"]), TRCK(3, f"{t['n']}/{total}"), TPOS(3, str(t["disc"])), TCON(3, r["genre"])]
        if cover:
            frames.append(APIC(3, mime, 3, "", cover))
        if text:
            frames.append(USLT(1, lang, "", text))
        lines = [(m[3], int(m[1]) * 60000 + round(float(m[2]) * 1000))
                 for m in re.finditer(r"^\[(\d+):([\d.]+)\] ?(.*)$", synced, re.M)]
        if lines:
            frames.append(SYLT(1, lang, 2, 1, "", lines))
        for frame in frames:
            f.tags.add(frame)
        f.save(v2_version=3)  # 2.3 понимает и Проводник Windows, и старые плееры
    else:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, mime, cover or b""
        for key, value in dict(title=t["title"], artist=t["artist"], albumartist=album_artist, album=r["title"],
                               date=r["date"], genre=r["genre"], tracknumber=str(t["n"]), tracktotal=str(total),
                               discnumber=str(t["disc"]), lyrics=text, syncedlyrics=synced).items():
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
    return any(k.lower().startswith(("uslt", "\xa9lyr", "lyrics")) and text(tags[k]) for k in tags.keys())


def place(src, artist, r, t, fallback_lyrics=""):
    """Копия готовится рядом под временным именем, чтобы обрыв не оставил битый файл в библиотеке."""
    dst = target(artist, r, t)
    dst = dst.with_name(dst.name + src.suffix.lower())
    dst.parent.mkdir(parents=True, exist_ok=True)
    if t.get("dz"):  # в списке треков альбома Deezer не называет гостей, они есть только в карточке трека
        t["artist"] = ", ".join(c["name"] for c in api(f"https://api.deezer.com/track/{t.pop('dz')}")["contributors"])
    cover = r.get("cover_data")
    if cover is None:
        if r.get("cover"):
            try:
                cover = fetch(r["cover"])
            except (OSError, urllib.error.HTTPError) as e:
                print(f"  Обложка не скачалась для «{r['title']}»: {e}")
                cover = b""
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
        (dst.parent / ("cover.png" if cover.startswith(b"\x89PNG") else "cover.jpg")).write_bytes(cover)


def by_tags(src, artist, tags, guess, dur, releases):
    """Релиз из одного трека по собственным тегам файла: для того, чего нет в базах."""
    number = lambda k: int((re.match(r"\d+", tags[k]) or [0])[0])
    who, title = guess
    t = dict(n=number("tracknumber"), disc=number("discnumber") or 1, title=title, artist=tags["artist"] or who, dur=dur, url="")
    if not share({norm(artist)}, names(FEAT.sub("", who))):
        return dict(kind="feat", title=tags["album"] or title, artist=who, date=tags["date"], genre=tags["genre"],
                    cover=_art.get(src), cover_data=picture(src), tracks=[t]), t
    known = next((r for r in releases if r["kind"] in ("album", "ep") and tags["album"]
                  and alike(r["title"], tags["album"]) >= 0.85), None)
    if known:
        return {**known, "tracks": [t]}, t
    year = (re.search(r"\d{4}", tags["date"]) or [""])[0]
    # у треков одного альбома год в тегах бывает разный, а папка должна быть одна
    for folder in (ROOT / safe(artist) / "Альбомы").glob("* - *"):
        if tags["album"] and folder.name[7:].lower() == safe(tags["album"]).lower():
            year = folder.name[:4]
    return dict(kind="album" if tags["album"] else "loose", title=tags["album"], artist=artist, date=year,
                genre=tags["genre"], cover=_art.get(src), cover_data=picture(src), tracks=[t]), t


def report(artist, releases, unknown, foreign):
    lines, have, total, silent = [], 0, 0, []
    for kind, head in (("album ep", "АЛЬБОМЫ"), ("single", "СИНГЛЫ"), ("feat", "ФИТЫ")):
        lines += ["", f"=== {head} ==="]
        for r in (r for r in releases if r["kind"] in kind):
            files = [existing(target(artist, r, t)) for t in r["tracks"]]
            have, total = have + sum(map(bool, files)), total + len(files)
            lines += ["", f"{r['date'][:4] or '????'}  {r['title']}  [{sum(map(bool, files))}/{len(files)}]"]
            for t, f in zip(r["tracks"], files):
                lines.append(f"  {'✓' if f else '—'} {t['n']:02} {t['artist']} - {t['title']}" + ("" if f else f"   {t['url']}"))
                if f and not has_lyrics(f):
                    silent.append(f"  {t['artist']} - {t['title']}")
    base = ROOT / safe(artist)
    listed = {existing(target(artist, r, t)) for r in releases for t in r["tracks"]}
    extra = sorted(p for p in base.rglob("*") if p.suffix.lower() in AUDIO and p not in listed)
    if extra:
        lines += ["", "=== НЕТ В БАЗАХ ИЛИ ДРУГАЯ ВЕРСИЯ, РАЗЛОЖЕНЫ ПО СВОИМ ТЕГАМ ===", *(f"  {p.relative_to(base)}" for p in extra)]
        silent += [f"  {p.stem}" for p in extra if not has_lyrics(p)]
        bare = [f"  {p.relative_to(base)}" for p in extra if not picture(p)]
        if bare:
            lines += ["", "=== БЕЗ ОБЛОЖКИ ===", *bare]
    if silent:
        lines += ["", "=== ТЕКСТ НЕ НАЙДЕН ===", *silent]
    if unknown:
        lines += ["", "=== НЕ ОПОЗНАНЫ, ОСТАЛИСЬ ТОЛЬКО ВО «ВХОДЯЩИХ» ===", *(f"  {p.relative_to(INBOX)}" for p in unknown)]
    if foreign:
        lines += ["", "=== ПОХОЖЕ, ДРУГИЕ ИСПОЛНИТЕЛИ, ТОЖЕ ОСТАЛИСЬ ===", *(f"  {p.relative_to(INBOX)}" for p in foreign)]
    folder = ROOT / safe(artist)
    folder.mkdir(exist_ok=True)
    head = [artist, f"Собрано {have} из {total} треков"]
    (folder / "Отчёт.txt").write_text("\n".join(head + lines), encoding="utf-8-sig")
    print(f"  {head[1]}, вне баз {len(extra)}, без текста {len(silent)}, не опознано {len(unknown)}, чужих {len(foreign)}")
    print(f"  Подробности: {folder / 'Отчёт.txt'}")


def inbox():
    """Файлы от лучшего качества к худшему: из дублей в библиотеку попадёт первый."""
    # shortcut: уже разложенный трек лучшим файлом не заменяется; удали его из библиотеки и запусти снова
    good, bad = [], []
    for p in sorted(p for p in INBOX.rglob("*") if p.suffix.lower() in AUDIO):
        try:
            f = mutagen.File(p)
            good.append((p.suffix.lower() not in (".flac", ".wav"), -getattr(f.info, "bitrate", 0), p, f.info.length, info(p)))
        except (AttributeError, mutagen.MutagenError):
            print(f"  файл не читается: {p.name}")
            bad.append(p)
    return [g[2:] for g in sorted(good, key=lambda g: g[:3])], bad


def store(src, artist, r, t, fallback_lyrics=""):
    if existing(target(artist, r, t)):
        return False
    try:
        place(src, artist, r, t, fallback_lyrics=fallback_lyrics)
        print(f"  + {target(artist, r, t).relative_to(ROOT)}")
        return True
    except (OSError, RuntimeError, mutagen.MutagenError) as e:
        print(f"  ! {src.name}: {e} (повторится при следующем запуске)")
        return False


def download_missing(artist, releases, source="hitmo", cmd=None):
    """Скачивает недостающие треки дискографии из выбранного источника (hitmo или cmd)."""
    if source == "local" or not releases:
        return
    missing = [(r, t) for r in releases for t in r["tracks"] if not existing(target(artist, r, t))]
    if not missing:
        return
    label = "music.hitmo.net" if source == "hitmo" else "пользовательской команды"
    print(f"  Недостаёт {len(missing)} треков — качаю с {label}...")
    downloaded = {}  # (norm_title, rounded_dur) -> Path в уже разложенной библиотеке
    found_count = 0
    for idx, (r, t) in enumerate(missing, 1):
        dst_base = target(artist, r, t)
        if existing(dst_base):
            continue
        sig = (norm(t["title"]), round(t["dur"]))
        if sig in downloaded and downloaded[sig].exists():
            if store(downloaded[sig], artist, r, t):
                found_count += 1
            continue
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                if source == "hitmo":
                    path, meta = fetch_from_hitmo(artist, t, tmp_dir)
                else:
                    path, meta = fetch_from_cmd(cmd, artist, t, tmp_dir)
            except (OSError, RuntimeError, subprocess.TimeoutExpired, urllib.error.HTTPError, ValueError) as e:
                print(f"  [{idx}/{len(missing)}] ! {t['artist']} - {t['title']}: {e}")
                continue
            if not path:
                print(f"  [{idx}/{len(missing)}] — {t['artist']} - {t['title']} (не найден)")
                continue
            try:
                mf = mutagen.File(path)
                got_dur = mf.info.length
            except (AttributeError, mutagen.MutagenError):
                print(f"  [{idx}/{len(missing)}] ! {t['artist']} - {t['title']}: битый аудиофайл")
                continue
            if t["dur"] and abs(got_dur - t["dur"]) > 8:
                print(f"  [{idx}/{len(missing)}] — {t['artist']} - {t['title']} (не совпала длительность: {got_dur:.0f}с вместо {t['dur']:.0f}с)")
                continue
            fb_text = ""
            if meta and meta.get("hasText"):
                fb_text = hitmo_lyrics(meta.get("id"))
            if store(path, artist, r, t, fallback_lyrics=fb_text):
                found_count += 1
                placed = existing(dst_base)
                if placed:
                    downloaded[sig] = placed
    print(f"  Докачано {found_count} из {len(missing)}")


def run(query, files, unknown=(), auto=False, source="local", cmd=None):
    """Раскладывает файлы исполнителя и (при необходимости) докачивает недостающие."""
    print(f"\n{query}")
    try:
        artist, releases = discography(query)
    except LookupError as e:
        if not auto:
            raise
        print(f"  {e}, раскладываю по тегам")
        artist, releases = query, []
    tracks = [t for r in releases for t in r["tracks"]]
    about = lambda who, title: share({norm(artist), norm(query)}, performers(dict(artist=who, title=title)))
    done, unknown, foreign = set(), list(unknown), []
    for src, dur, tags in files:
        options = guesses(src, tags)
        # совпал и альбом, значит, расхождение длительности простительно
        album = [t for r in releases if tags["album"] and alike(r["title"], tags["album"]) >= 0.85 for t in r["tracks"]]
        find = lambda g: match(artist, tracks, g, dur) or match(artist, album, g, dur, 15)
        hit = next((m for g in options if (m := find(g))), None)
        if not hit and all(who and not about(who, title) for who, title in options):
            foreign.append(src)  # подписан другим исполнителем, дождётся запуска для него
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
    if not auto:
        download_missing(artist, releases, source=source, cmd=cmd)
    report(artist, releases, *(([], []) if auto else (unknown, foreign)))
    return done


def first_name(who):
    return re.split(r"\s*(?:,|&|;|/|\bfeat\b\.?|\bft\b\.?)\s*", who, flags=re.I)[0].strip()


def fans(name):
    found = api("https://api.deezer.com/search/artist", q=name, limit=10)["data"] if name else []
    return max((a["nb_fan"] for a in found if norm(a["name"]) == norm(name)), default=0)


def owner(src, tags):
    """Главный исполнитель файла: теги, затем звук, затем имя файла."""
    who = tags["albumartist"] or tags["artist"] or (listen(src) or [""])[0]
    if who:
        return first_name(who)
    # в имени файла бывает и «Артист - Трек», и «Трек - Артист»: берём ту часть, что известна как артист
    return max((first_name(who) for who, _ in guesses(src, tags)), key=fans)


def sort_everything():
    files, lost = inbox()
    queue = files
    owners = {src: owner(src, tags) for src, _, tags in queue}
    lost += [src for src, _, _ in queue if not owners[src]]
    queue = [f for f in queue if owners[f[0]]]
    print(f"Файлов {len(queue)}, исполнителей {len({norm(owners[f[0]]) for f in queue})}, на каждого 1–3 минуты")
    while queue:
        # сначала самые частые: их прогон заодно разбирает фиты
        top = collections.Counter(norm(owners[f[0]]) for f in queue).most_common(1)[0][0]
        name = next(owners[f[0]] for f in queue if norm(owners[f[0]]) == top)
        done = run(name, files, auto=True)  # все файлы: фит нужен и автору, и гостю
        lost += [f[0] for f in queue if norm(owners[f[0]]) == top and f[0] not in done]
        queue = [f for f in queue if f[0] not in done and norm(owners[f[0]]) != top]
    if lost:
        print("\nНе удалось разобрать, остались в исходной папке:", *(f"  {p.relative_to(INBOX)}" for p in lost), sep="\n")


def parse_args(argv):
    parser = argparse.ArgumentParser(add_help=True, description="Сбор дискографии, скачивание и раскладка музыки.")
    parser.add_argument("queries", nargs="*", help="Имя исполнителя или путь к папке")
    parser.add_argument("--source", choices=("hitmo", "local", "cmd"), default="hitmo",
                        help="Откуда докачивать недостающие треки (по умолчанию: hitmo)")
    parser.add_argument("--no-download", action="store_true", help="Не скачивать, только разобрать папку «Входящие»")
    parser.add_argument("--cmd", default=None, help="Своя команда скачивания ({artist}, {title}, {duration}, {query}, {out})")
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
    queries = args.queries or [input("Исполнитель (или просто Enter, чтобы разобрать всю папку): ").strip()]
    for query in queries:
        try:
            if Path(query).is_absolute() and Path(query).is_dir():
                INBOX = Path(query).resolve()
                if INBOX == ROOT or INBOX in ROOT.parents:
                    raise LookupError("выбери папку с исходными файлами, а не всю библиотеку")
                query = ""
            if query:
                run(query, *inbox(), source=args.source, cmd=args.cmd)
            else:
                sort_everything()
        except (LookupError, OSError, RuntimeError) as e:
            print(f"  Ошибка: {e}")


if __name__ == "__main__":
    main()
