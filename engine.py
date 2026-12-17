import os, re, threading, requests, json
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import job_agent as j
import sources as s
from job_agent import now, db, norm, plain, evaluate

env = os.getenv
SJ = "https://api.superjob.ru/2.0/"
names = {
    "hh": "hh.ru",
    "habr": "Хабр Карьера",
    "geek": "GeekJob",
    "yj": "Young&Junior",
    "gm": "getmatch",
    "sj": "SuperJob",
    "remotive": "Remotive",
    "mail": "Почтовые подписки",
}
wake = threading.Event()
stop = threading.Event()
defaults = dict(
    active=False,
    resume="",
    auto=False,
    limit=1,
    minutes=60,
    words=", ".join(j.QUERIES),
    exclude=env("EXCLUDE", ""),
    minimum=j.MIN_NET,
    skills=env("SKILLS", ""),
    letter=env("LETTER", ""),
    sources=["hh", "habr", "geek", "yj", "gm"],
)


def init():
    with closing(db()) as c:
        c.executescript("""CREATE TABLE IF NOT EXISTS seen(uid BLOB PRIMARY KEY); CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY,config TEXT);
  CREATE TABLE IF NOT EXISTS events(at TEXT,source TEXT,detail TEXT);
  CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY,at TEXT,message TEXT);""")
        c.execute("insert or ignore into settings values(1,?)", (json.dumps(defaults),))
        # Enable once on upgrade. A later user opt-out survives restarts.
        c.execute("create table if not exists migrations(name text primary key)")
        fresh = c.execute(
            "insert or ignore into migrations values('habr-044')"
        ).rowcount
        if fresh:
            cfg = config(c)
            if "habr" not in cfg["sources"]:
                cfg["sources"].append("habr")
                c.execute("update settings set config=? where id=1", (json.dumps(cfg),))
        if c.execute("insert or ignore into migrations values('it-045')").rowcount:
            cfg = config(c)
            cfg["sources"] = [k for k in cfg["sources"] if k in names]
            if "geek" not in cfg["sources"]:
                cfg["sources"].append("geek")
            c.execute("update settings set config=? where id=1", (json.dumps(cfg),))
        c.execute(
            "create table if not exists yj_attempts(origin text primary key, target text unique)"
        )
        if c.execute("insert or ignore into migrations values('yj-046')").rowcount:
            cfg = config(c)
            if "yj" not in cfg["sources"]:
                cfg["sources"].append("yj")
                c.execute("update settings set config=? where id=1", (json.dumps(cfg),))
        c.execute(
            "create table if not exists originals(origin text primary key, target text, link text, detail text, checked text)"
        )
        if c.execute("insert or ignore into migrations values('direct-047')").rowcount:
            cfg = config(c)
            if "gm" not in cfg["sources"]:
                cfg["sources"].append("gm")
                c.execute("update settings set config=? where id=1", (json.dumps(cfg),))
            c.execute(
                "update jobs set proof='' where id like 'yj:%' and status='review' and proof='Переход к оригиналу не распознан. Проверьте вручную' and id not in (select id from attempts)"
            )
        c.commit()
        return bool(fresh)


def config(c):
    return defaults | json.loads(c.execute("select config from settings").fetchone()[0])


def log(c, src, msg):
    c.execute("insert into events values(?,?,?)", (now(), src, msg))
    c.commit()


def parts(t):
    return [x.strip() for x in t.split(",") if x.strip()]


def eligible(v, co, cfg):
    result = evaluate(v)
    if (
        not result
        or not co
        or s.EXCLUDED.search(co)
        or any(norm(x) and norm(x) in norm(co) for x in parts(cfg["exclude"]))
    ):
        return None
    return result


def convert(x):
    return dict(
        name=x["profession"],
        area={"id": "1" if x["town"]["title"] == "Москва" else "0"},
        employer={"name": x.get("firm_name")},
        description=" ".join(
            str(x.get(k) or "")
            for k in [
                "candidat",
                "work",
                "requirement",
                "compensation",
                "vacancyRichText",
            ]
        ),
        salary={
            "currency": "RUR" if x.get("currency") == "rub" else "",
            "from": x.get("payment_from") or None,
            "to": x.get("payment_to") or None,
            "gross": None,
        },
        alternate_url=x.get("link"),
        archived=x.get("is_archive", False),
    )


def session(src):
    a = requests.Session()
    if src == "sj":
        a.headers["X-Api-App-Id"] = env("SJ_KEY", "")
        if env("SJ_TOKEN"):
            a.headers["Authorization"] = "Bearer " + env("SJ_TOKEN")
    return a


def read(a, path, **params):
    r = a.get(path, params=params, timeout=(6, 18), allow_redirects=False)
    if r.status_code != 200:
        raise RuntimeError("HTTP " + str(r.status_code))
    return r.json()


def board(c, src, cfg, a):
    if src == "sj" and not env("SJ_KEY"):
        return "Нужен SJ_KEY"
    n = 0
    for word in parts(cfg["words"]):
        for scope in [{"town": 4}]:
            if stop.is_set():
                return "Остановлено"
            items = read(
                a, SJ + "vacancies/", keyword=word, count=100, period=7, **scope
            )["objects"]
            for x in items:
                key = src + ":" + str(int(x["id"]))
                if c.execute("select 1 from jobs where id=?", (key,)).fetchone():
                    continue
                v = convert(x)
                co = (v.get("employer") or {}).get("name")
                score = eligible(v, co, cfg)
                if not score:
                    continue
                title = v["name"]
                n += c.execute(
                    "insert or ignore into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        co,
                        title,
                        v.get("alternate_url") or "",
                        *score,
                        "queued",
                        now(),
                        now(),
                        "",
                        plain(v["description"]),
                        norm(co) + "|" + norm(title),
                    ),
                ).rowcount
            c.commit()
            if stop.wait(0.6):
                return "Остановлено"
    return f"Новых в очереди: {n}"


def scan(src, cfg, batches=None):
    if src == "hh":
        import hh_browser

        return hh_browser.cycle(cfg)
    with closing(db()) as c, session(src) as a:
        try:
            args = SimpleNamespace(
                days=7, pages=1, rss_url="https://career.habr.com/vacancies/rss"
            )
            ids = {} if src in ("yj", "gm", "remotive") else []
            if src == "gm":
                import getmatch

                msg = getmatch.discover(c, a, cfg, stop, ids)
            elif src == "yj":
                import youngjunior

                log(c, src, "Проверяю вакансии и стажировки…")
                msg = youngjunior.discover(c, a, cfg, stop, ids)
            elif src == "geek":
                import it_boards

                msg = it_boards.geek_search(c, a, cfg, ids)
            elif src == "sj":
                msg = board(c, src, cfg, a)
            elif src == "habr":
                log(c, src, "Читаю ленты вакансий…")
                msg = s.habr_search(
                    c,
                    a,
                    args,
                    parts(cfg["words"]),
                    parts(cfg["exclude"]),
                    cfg["minimum"],
                    ids,
                )
            elif src == "mail":
                from inbox import collect

                msg = collect(c)
            elif src == "remotive":
                items = read(a, "https://remotive.com/api/remote-jobs")["jobs"]
                n = 0
                for x in items:
                    if x["candidate_required_location"].lower() not in (
                        "worldwide",
                        "anywhere",
                        "russia",
                    ):
                        continue
                    if not x.get("publication_date") or not x.get("company_name"):
                        continue
                    key = "remotive:" + str(x["id"])
                    ids[key] = ""
                    n += s.store(
                        c,
                        dict(
                            id=key,
                            title=x["title"],
                            company=x["company_name"],
                            url=x["url"],
                            description=plain(x["description"]),
                            area="remote",
                            date=x["publication_date"],
                            salary={},
                        ),
                        7,
                    )
                msg = f"Добавлено: {n}"
            else:
                msg = "Получено карточек: " + str(getattr(s, src)(c, args, a))
        except Exception as e:
            c.rollback()
            msg = "Ошибка: " + (
                str(e)
                if isinstance(e, RuntimeError) and str(e).startswith("HTTP ")
                else type(e).__name__
            )
        log(c, src, msg)
        if src in ("yj", "gm", "remotive") and not msg.startswith("Ошибка"):
            if batches is not None:
                batches[src] = ids
            else:
                import originals

                originals.process(c, cfg, ids)
        if src in ("habr", "geek") and not msg.startswith("Ошибка"):
            import it_boards, hh_browser

            try:
                it_boards.process(c, src, ids, cfg)
            except Exception as ex:
                c.rollback()
                if isinstance(ex, hh_browser.AuthNeeded):
                    hh_browser.require_login(src, str(ex))
                log(
                    c,
                    src,
                    str(ex)
                    if isinstance(ex, hh_browser.Halt)
                    else hh_browser.error_hint(ex),
                )
        return msg


def reason(v, cfg):
    text = v["name"].lower() + " " + plain(v.get("description"))
    if not eligible(v, (v.get("employer") or {}).get("name"), cfg):
        return "Фильтры или архив"
    if (
        v.get("has_test")
        or v.get("response_url")
        or re.search(
            r"в отклике|в сопроводительном|начните|кодовое слово|укажите|заполните|вахт|дежурств|ночн|выезд|телефонн\w* продаж|обзвон|1[сc]\s*[:\-]?\s*программист",
            text,
        )
    ):
        return "Особые условия или анкета"
    if len(plain(v.get("description")).strip()) < 50:
        return "Неполное описание"
    sal = v.get("salary_range") or v.get("salary") or {}
    if (
        cfg["minimum"]
        and sal.get("currency") == "RUR"
        and sal.get("to")
        and sal["to"] * (1 if sal.get("gross") is False else 0.87) < cfg["minimum"]
    ):
        return "Низкая верхняя граница"
    if str(v["area"]["id"]) != "1" and not re.search("росси|рф|москв", text):
        return "Проверить регион"
    if not any(k.lower() in text for k in parts(cfg["skills"])):
        return "Нет совпадений навыков"
    return ""


def count(c):
    return c.execute(
        "select count(*) from attempts where substr(at,1,10)=?", (now()[:10],)
    ).fetchone()[0]


def deliver(c, a, row, cfg):
    key = row["id"]
    src, num = key.split(":")

    def mark(st, msg):
        c.execute(
            "update jobs set status=?,updated=?,proof=? where id=?",
            (st, now(), msg, key),
        )
        c.commit()

    if src != "sj":
        raise ValueError("Предусмотрен только SuperJob")
    x = read(a, SJ + "vacancies/" + num + "/")
    if str(x.get("id")) != num:
        raise ValueError
    v = convert(x)
    why = reason(v, cfg)
    if (
        why
        or norm(v["name"]) != norm(row["title"])
        or norm(v["employer"]["name"]) != norm(row["company"])
    ):
        mark("review", why or "Описание изменилось")
        return
    if x.get("already_sent_on_vacancy") is None:
        mark("review", "Нет истории")
        return
    existing = x["already_sent_on_vacancy"]
    if existing:
        mark("existing", "Есть в истории площадки")
        return
    skills = ", ".join(
        k
        for k in parts(cfg["skills"])
        if k.lower() in (v["name"] + " " + plain(v.get("description"))).lower()
    )
    letter = cfg["letter"].replace("{title}", row["title"]).replace("{skills}", skills)
    if not reserve(c, key, cfg, letter, "queued"):
        return
    r = a.post(
        SJ + "send_cv_on_vacancy/",
        data=dict(id_cv=env("SJ_RESUME_ID"), id_vacancy=num, comment=letter),
        timeout=25,
        allow_redirects=False,
    )
    code = r.status_code
    if code == 200 and r.json().get("result") is True:
        mark("sent", f"API • HTTP {code}")
    elif code == 403 and "already_applied" in r.text:
        mark("existing", "Уже отправлено")
    elif code in (400, 404, 422):
        mark("review", f"HTTP {code}")
    else:
        if code in (401, 403, 429):
            mark("blocked", f"HTTP {code}")
        raise RuntimeError(f"HTTP {code}")


def ready(src):
    if src == "hh":
        import hh_browser

        return hh_browser.linked() and not hh_browser.blocked("hh")
    if src in ("habr", "geek"):
        import it_boards

        return it_boards.linked(src)
    return src == "sj" and all(env("SJ_" + k) for k in ("TOKEN", "RESUME_ID", "KEY"))


def send(c, cfg, src):
    if not ready(src):
        log(c, src, "Отправка недоступна, нужны ключи и ID резюме")
        return
    with session(src) as a:
        try:
            for row in c.execute(
                "select * from jobs where status='queued' and id like ? order by score desc, discovered desc",
                (src + ":%",),
            ).fetchall():
                if stop.is_set() or count(c) >= cfg["limit"] or config(c) != cfg:
                    break
                deliver(c, a, row, cfg)
                if stop.wait(2):
                    break
        except Exception as e:
            c.rollback()
            log(
                c,
                src,
                "Отправка остановлена • "
                + (str(e) if isinstance(e, RuntimeError) else type(e).__name__),
            )


def worker():
    while True:
        wake.clear()
        stop.clear()
        with closing(db()) as c:
            cfg = config(c)
            if cfg["active"]:
                try:
                    j.MIN_NET = cfg["minimum"]
                    log(c, "agent", "Поиск начат")
                    batches = {}
                    with ThreadPoolExecutor(6) as pool:
                        import hh_browser

                        futures = {
                            k: (
                                hh_browser.submit(k, scan, k, cfg, batches)
                                if k in hh_browser.locks
                                else pool.submit(scan, k, cfg, batches)
                            )
                            for k in cfg["sources"]
                        }
                        for src in ("sj",):
                            if (
                                cfg["auto"]
                                and src in futures
                                and not stop.is_set()
                                and not futures[src].result().startswith("Ошибка")
                            ):
                                send(c, cfg, src)
                    for k, future in futures.items():
                        if future.exception():
                            log(c, k, "Ошибка • " + type(future.exception()).__name__)
                    if batches and not stop.is_set():
                        import originals

                        originals.process(
                            c,
                            cfg,
                            {
                                k: v
                                for src in cfg["sources"]
                                for k, v in batches.get(src, {}).items()
                            },
                        )
                    log(c, "agent", "Цикл завершён")
                except Exception as e:
                    log(c, "agent", type(e).__name__)
        wake.wait(cfg["minutes"] * 60)


def reserve(c, key, cfg, letter, expected, original=None):
    """The daily cap and duplicate check apply across all workers."""
    c.execute("begin immediate")
    row = c.execute(
        "select * from jobs where id=? and status=?", (key, expected)
    ).fetchone()
    if (
        not row
        or stop.is_set()
        or config(c) != cfg
        or not cfg["auto"]
        or not cfg["active"]
        or count(c) >= cfg["limit"]
        or not letter.strip()
    ):
        c.rollback()
        return False
    if c.execute(
        "select 1 from jobs j join yj_attempts a on a.origin=j.id where j.status='uncertain' and a.target like ?",
        ((original or key).split(":")[0] + ":%",),
    ).fetchone():
        c.rollback()
        return False
    if c.execute(
        "select 1 from jobs where status='uncertain' and id like ?",
        ((original or key).split(":")[0] + ":%",),
    ).fetchone():
        c.rollback()
        return False
    if c.execute("select 1 from attempts where id=?", (key,)).fetchone():
        c.rollback()
        return False
    if c.execute(
        "select 1 from yj_attempts where target=?", (original or key,)
    ).fetchone() or (
        original
        and (
            c.execute("select 1 from attempts where id=?", (original,)).fetchone()
            or c.execute(
                "select 1 from jobs where id=? and (status!='queued' and not (status='review' and proof=''))",
                (original,),
            ).fetchone()
        )
    ):
        c.rollback()
        return False
    pair = norm(row["company"]) + "|" + norm(row["title"])
    if any(
        norm(other["company"]) + "|" + norm(other["title"]) == pair
        for other in c.execute(
            "select company,title from jobs where id!=? and (status in ('sent','existing','uncertain','skipped') or id in (select id from attempts))",
            (key,),
        )
    ):
        c.execute(
            "update jobs set status='review',proof='Возможный повтор на другой площадке', updated=? where id=?",
            (now(), key),
        )
        c.commit()
        return False
    if original:
        c.execute("insert into yj_attempts values(?,?)", (key, original))
    c.execute("insert into attempts values(?,?,?)", (key, now(), letter))
    c.execute(
        "update jobs set status='uncertain',proof='Попытка зарегистрирована. До подтверждения повтор отключён',updated=? where id=?",
        (now(), key),
    )
    c.commit()
    return True
