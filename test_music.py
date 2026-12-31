"""Проверка без интернета: python test_music.py"""
import json, os, sys, tempfile
from pathlib import Path

import mutagen
import music as m

sys.stdout.reconfigure(encoding="utf-8")

m.__dict__.update(api=None, fetch=lambda *a, **k: b"\xff\xd8\xff\xd9",
                  lyrics=lambda t: ("строка", "[00:01.50]строка"), listen=lambda p: None)


def track(n, title, dur, artist="OG Buda"):
    return dict(n=n, disc=1, title=title, artist=artist, dur=dur, url="")


def release(kind, title, day, *tracks, src="it", artist="OG Buda"):
    return dict(src=src, kind=kind, title=title, artist=artist, date=day, genre="Хип-хоп", cover="x", tracks=list(tracks))


def silent_mp3(path, seconds):
    # пустой кадр MPEG1 Layer III, 32 кбит/с, 44,1 кГц: 104 байта, 26,12 мс
    path.write_bytes((b"\xff\xfb\x10\xc0" + bytes(100)) * int(seconds * 44100 / 1152))


# названия
assert m.alike("ЛЕГЕНДАРНАЯ ПЫЛЬ", "LEGENDARNAJa PYL'") >= 0.85
assert m.alike("Cкучаю, Но Работаю", "Скучаю но работаю") == 1  # латинская C
assert m.alike("Лариса (feat. lil Krystalll)", "Лариса") == 1
assert m.alike("FREERIO 2", "FREERIO 3") == 0
assert m.alike("Мне пох", "Мне пох (DJ Noiz Remix)") == 0
assert m.alike("ОПА (ROCK REMIX)", "PABLO (ROCK REMIX)") < 0.85
assert m.share({"heroinwater"}, {"heronwater"}) and not m.share({"morgenshtern"}, m.names("Felix Morgenshtern, anTIMorgenshtern"))
assert m.norm("Morgenshtern") not in m.names("Felix Morgenshtern & anTIMorgenshtern")
assert m.safe('Кто? <3 A/B: "x"...') == "Кто 3 A-B - 'x'"

# склейка источников
merged = m.merge([
    release("single", "Лариса", "2019-03-15", track(1, "Лариса", 150)),
    release("single", "Холод", "2019-05-10", track(1, "Холод", 140)),
    release("album", "ОПГ СИТИ", "2019-11-29", track(1, "Интро", 60), track(2, "Лариса", 151), track(3, "П***й", 99)),
    release("album", "OPG SITI", "2019-11-29", track(1, "Intro", 60), track(2, "Larisa", 151), track(3, "Покой", 99), src="dz"),
    release("album", "ВТОРОЙ", "2020-01-01", track(1, "Лариса", 150)),
    release("feat", "Чужой", "2020-02-01", track(5, "Джинсы (feat. OG Buda)", 170, "MAYOT"), artist="MAYOT"),
    release("feat", "Дубль", "2020-02-02", track(1, "Холод", 141)),
])
assert [r["title"] for r in merged] == ["Холод", "ОПГ СИТИ", "ВТОРОЙ", "Чужой"]
assert merged[1]["tracks"][2]["title"] == "Покой"

with tempfile.TemporaryDirectory() as d:
    m.ROOT, m.INBOX = Path(d), Path(d) / "Входящие"
    m.INBOX.mkdir()
    m.discography = lambda q: ("OG Buda", merged)
    silent_mp3(m.INBOX / "OG Buda - Лариса.mp3", 150)
    silent_mp3(m.INBOX / "03. Холод.mp3", 140)
    silent_mp3(m.INBOX / "mayot_-_джинсы.mp3", 170)
    silent_mp3(m.INBOX / "Другой - Интро.mp3", 60)        # чужой исполнитель
    silent_mp3(m.INBOX / "OG Buda - Покой.mp3", 200)      # не та длительность
    m.run("OG Buda", *m.inbox())
    got = sorted(p.relative_to(d).as_posix() for p in (Path(d) / "OG Buda").rglob("*.mp3"))
    assert got == ["OG Buda/Альбомы/2019 - ОПГ СИТИ/02 - Лариса.mp3", "OG Buda/Альбомы/2020 - ВТОРОЙ/01 - Лариса.mp3",
                   "OG Buda/Без альбома/Покой.mp3", "OG Buda/Синглы/2019 - Холод.mp3", "OG Buda/Фиты/MAYOT - Джинсы (feat. OG Buda).mp3"], got
    tags = mutagen.File(Path(d) / got[0]).tags
    assert str(tags["TALB"]) == "ОПГ СИТИ" and str(tags["TRCK"]) == "2/3" and tags.getall("APIC")
    assert tags.getall("USLT")[0].text == "строка" and tags.getall("SYLT")[0].text == [("строка", 1500)]
    text = (Path(d) / "OG Buda/Отчёт.txt").read_text(encoding="utf-8-sig")
    assert "Собрано 4 из 6" in text and "Другой - Интро.mp3" in text and "Без альбома" in text
    assert len(list(m.INBOX.iterdir())) == 5  # исходники на месте

# разбор всей папки без имени исполнителя
assert m.tidy("Ãðÿçíûé [music-site.ru]") == "Грязный" and m.tidy("Unknown Artist") == "" and m.tidy("VACÍO") == "VACÍO"
with tempfile.TemporaryDirectory() as d:
    m.ROOT, m.INBOX = Path(d), Path(d) / "Входящие"
    m.INBOX.mkdir()

    def catalog(name):
        if m.norm(name) != "og buda":
            raise LookupError("нет такого")
        return "OG Buda", merged

    m.discography = catalog
    m.fans = lambda name: m.norm(name) == "og buda"

    def tagged(name, seconds, **tags):
        silent_mp3(m.INBOX / name, seconds)
        f = mutagen.File(m.INBOX / name, easy=True)
        f.add_tags()
        for k, v in tags.items():
            f[k] = v
        f.save()

    tagged("a1.mp3", 151, title="Ëàðèñà", artist="OG Buda [site.net]")                    # сломанная кодировка
    tagged("Holod_-_OG_Buda_73829105.mp3", 140, title="Track 1", artist="Unknown Artist")  # только имя файла
    tagged("b1.mp3", 111, title="Первый", artist="Местный", album="Гараж", date="2011", tracknumber="1/2")
    tagged("b2.mp3", 112, title="Второй", artist="Местный feat. OG Buda", album="Гараж", date="2012", tracknumber="2/2")
    tagged("c.mp3", 50, title="Лариса (slowed)", artist="OG Buda")
    silent_mp3(m.INBOX / "zzz.mp3", 33)
    m.sort_everything()
    got = sorted(p.relative_to(d).as_posix() for p in Path(d).rglob("*.mp3") if m.INBOX not in p.parents)
    assert got == ["OG Buda/Альбомы/2019 - ОПГ СИТИ/02 - Лариса.mp3", "OG Buda/Альбомы/2020 - ВТОРОЙ/01 - Лариса.mp3",
                   "OG Buda/Без альбома/Лариса (slowed).mp3", "OG Buda/Синглы/2019 - Холод.mp3",
                   "OG Buda/Фиты/Местный feat. OG Buda - Второй.mp3",
                   "Местный/Альбомы/2011 - Гараж/01 - Первый.mp3", "Местный/Альбомы/2011 - Гараж/02 - Второй.mp3"], got

# парсинг и выбор трека с music.hitmo.net (без сети)
fake_list = [
    {"id": 1, "artist": "OG Buda", "title": "Вода", "version": "", "duration": 177, "bitrate": 192, "size": 4000000, "download": "https://d1.hitmo.net/low.mp3", "hasText": False},
    {"id": 2, "artist": "OG Buda", "title": "Вода", "version": "", "duration": 177, "bitrate": 320, "size": 7075004, "download": "https://d1.hitmo.net/hi.mp3", "hasText": True},
    {"id": 3, "artist": "OG Buda", "title": "Вода", "version": "Remix", "duration": 177, "bitrate": 320, "size": 7100000, "download": "https://d1.hitmo.net/rem.mp3", "hasText": False},
    {"id": 4, "artist": "Jabo and Og Buda", "title": "Вписка (Single 2021)", "version": "", "duration": 168, "bitrate": 320, "size": 6700000, "download": "https://d1.hitmo.net/vp.mp3", "hasText": False},
]
payload = json.dumps({"pagination": {"page": 1}, "list": fake_list}, ensure_ascii=False, separators=(",", ":"))
fake_html = f'<script>self.__next_f.push([1,{json.dumps(payload, ensure_ascii=False)}])</script>'
parsed = m.hitmo_parse_search(fake_html)
assert len(parsed) == 4
pick = m.hitmo_pick("OG Buda", track(1, "Вода", 177), parsed)
assert pick["id"] == 2  # предпочитает 320 кбит/с и отсеивает версию Remix
pick_feat = m.hitmo_pick("OG Buda", track(1, "Вписка", 168, "Jabo"), parsed)
assert pick_feat["id"] == 4  # понимает 'A and B' и хвост '(Single 2021)'

# извлечение текста с кириллицей по UTF-8 byte length из RSC-чанка
lyric_text = "Первая строка текста\nВторая строка текста"
lyric_hex = format(len(lyric_text.encode("utf-8")), "x")
lyric_chunk = f'{{"id":2,"text":"$2f"}}\n2f:T{lyric_hex},{lyric_text}EXTRA_TAIL'
lyric_html = f'<script>self.__next_f.push([1,{json.dumps(lyric_chunk, ensure_ascii=False)}])</script>'
assert m.hitmo_parse_lyrics(lyric_html, 2) == lyric_text

# автодокачка недостающих треков + fallback текста с hitmo + защита от сбоя обложки
with tempfile.TemporaryDirectory() as d:
    m.ROOT, m.INBOX = Path(d), Path(d) / "Входящие"
    m.INBOX.mkdir()
    single_rel = [release("album", "ТЕСТ", "2024-01-01", track(1, "Вода", 177), track(2, "Пропавший", 180))]
    m.discography = lambda q: ("OG Buda", single_rel)
    m.lyrics = lambda t: ("", "")
    m.hitmo_search = lambda q: fake_list if "вода" in q.lower() else []
    m.hitmo_lyrics = lambda tid: "Текст с hitmo" if tid == 2 else ""

    def fake_dl(url, dst):
        silent_mp3(dst, 177)
        return dst

    m.hitmo_download = fake_dl
    m.run("OG Buda", *m.inbox(), source="hitmo")
    got = sorted(p.relative_to(d).as_posix() for p in (Path(d) / "OG Buda").rglob("*.mp3"))
    assert got == ["OG Buda/Альбомы/2024 - ТЕСТ/01 - Вода.mp3"], got
    tags = mutagen.File(Path(d) / got[0]).tags
    assert tags.getall("USLT")[0].text == "Текст с hitmo"
    assert tags.getall("USLT")[0].lang == "rus"
    assert tags.getall("APIC")
    rep = (Path(d) / "OG Buda/Отчёт.txt").read_text(encoding="utf-8-sig")
    assert "Собрано 1 из 2" in rep

# расширенные проверки hitmo_pick: годы в названии, пробелы в имени артиста, допуск длительности, отсев remix/slowed
extra_candidates = [
    {"id": 10, "artist": "163 ON MY NECK", "title": "Жмурки (2023)", "version": "", "duration": 140, "bitrate": 320, "size": 5000000, "download": "https://d1.hitmo.net/10.mp3"},
    {"id": 11, "artist": "OG Buda", "title": "Сонный [2022]", "version": "", "duration": 130, "bitrate": 256, "size": 4000000, "download": "https://d1.hitmo.net/11.mp3"},
    {"id": 12, "artist": "OG Buda", "title": "Сонный", "version": "Slowed", "duration": 120, "bitrate": 320, "size": 4100000, "download": "https://d1.hitmo.net/12.mp3"},
    {"id": 13, "artist": "OG Buda", "title": "Радиотрек", "version": "Radio Edit", "duration": 150, "bitrate": 320, "size": 4500000, "download": "https://d1.hitmo.net/13.mp3"},
    {"id": 14, "artist": "OG Buda", "title": "Радиотрек", "version": "", "duration": 150, "bitrate": 192, "size": 3000000, "download": "https://d1.hitmo.net/14.mp3"},
]
assert m.hitmo_pick("163ONMYNECK", track(1, "Жмурки", 140, "163ONMYNECK"), extra_candidates)["id"] == 10
assert m.hitmo_pick("OG Buda", track(1, "Сонный", 120), extra_candidates)["id"] == 11  # ±10с ок, Slowed отсеян
assert m.hitmo_pick("OG Buda", track(1, "Радиотрек", 150), extra_candidates)["id"] == 14  # оригинал выше Radio Edit

# load_env не перезаписывает уже установленные переменные
with tempfile.TemporaryDirectory() as d:
    env_file = Path(d) / ".env"
    env_file.write_text('# коммент\nTEST_TG_A="from_file"\nTEST_TG_B=file_val\n', encoding="utf-8")
    os.environ["TEST_TG_B"] = "existing"
    os.environ.pop("TEST_TG_A", None)
    m.load_env(env_file)
    assert os.environ["TEST_TG_A"] == "from_file" and os.environ["TEST_TG_B"] == "existing"
    os.environ.pop("TEST_TG_A", None)
    os.environ.pop("TEST_TG_B", None)

# ai_enrich_artist подставляет настоящего артиста, а не название трека, и считает только добавленные
m.ai_find_missing_tracks = lambda artist, model="": [
    {"title": "Вода", "type": "сингл", "year": 2023},      # дубль
    {"title": "Редкий трек", "type": "демка", "year": 2022},  # без поля artist
]
enriched = m.ai_enrich_artist("OG Buda", [release("single", "Вода", "2023-01-01", track(1, "Вода", 150))])
assert len(enriched) == 2 and enriched[1]["tracks"][0]["artist"] == "OG Buda"

# MusicBrainz парсинг фитов (без сети)
mb_recs = [
    {
        "id": "rec-1",
        "title": "Гостевой куплет",
        "length": 160000,
        "first-release-date": "2022-05-01",
        "artist-credit": [{"name": "MAYOT"}, {"name": "OG Buda"}],
        "releases": [{"title": "Чужой альбом", "date": "2022-05-01"}],
    },
    {
        "id": "rec-2",
        "title": "Чужой трек",
        "length": 140000,
        "artist-credit": [{"name": "Совсем Другой"}],
        "releases": [],
    },
]
mb_parsed = m.musicbrainz_parse_recordings("OG Buda", mb_recs)
assert len(mb_parsed) == 1 and mb_parsed[0]["kind"] == "feat" and mb_parsed[0]["tracks"][0]["title"] == "Гостевой куплет"

# кэш дискографии и точная статистика с параллельной загрузкой и дублями
with tempfile.TemporaryDirectory() as d:
    m.ROOT, m.INBOX, m.CACHE_DIR = Path(d), Path(d) / "Входящие", Path(d) / ".cache"
    m.INBOX.mkdir()
    dup_releases = [
        release("album", "АЛЬБОМ 1", "2023-01-01", track(1, "Вода", 177), track(2, "Пропавший", 180)),
        release("album", "АЛЬБОМ 2", "2024-01-01", track(1, "Вода", 177)),  # дубль трека "Вода"
    ]
    m._save_discography_cache("OG Buda", "OG Buda", dup_releases, use_mb=False)
    loaded_artist, loaded_rels = m._load_discography_cache("OG Buda", use_mb=False)
    assert loaded_artist == "OG Buda" and len(loaded_rels) == 2
    assert m._load_discography_cache("OG Buda", use_mb=True) is None  # без mb не отдаётся когда запрошен mb

    events = []
    m.hitmo_search = lambda q: fake_list if "вода" in q.lower() else []
    m.hitmo_lyrics = lambda tid: "Текст" if tid == 2 else ""
    m.lyrics = lambda t: ("", "")
    st = m.download_missing(
        "OG Buda",
        dup_releases,
        source="hitmo",
        workers=2,
        on_progress=lambda ev, stats, msg: events.append((ev, stats)),
    )
    assert st["total"] == 3 and st["downloaded"] == 1 and st["reused"] == 1 and st["not_found"] == 1 and st["have"] == 2, st
    assert any(ev == "track" for ev, _ in events)

print("Всё в порядке")
