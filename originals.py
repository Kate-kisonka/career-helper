"""Look up a public listing on enabled boards. Never use an aggregator login."""

import re
from contextlib import closing
from urllib.parse import urlencode, urljoin, urlsplit

import engine as e
import hh_browser as h
import it_boards as it

TARGETS = {
    "hh": ("hh.ru", r"/vacancy/([0-9]+)"),
    "habr": ("career.habr.com", r"/vacancies/([0-9]+)"),
    "geek": ("geekjob.ru", r"/vacancy/([0-9a-f]{24})"),
}
AGGREGATORS = {"yj", "gm", "remotive"}


def destination(url):
    try:
        u = urlsplit(url)
    except ValueError:
        return
    if u.scheme != "https":
        return
    for site, (host, pattern) in TARGETS.items():
        if u.netloc != host and not (
            site == "hh" and re.fullmatch(r"[a-z0-9-]+\.hh\.ru", u.netloc)
        ):
            continue
        m = re.fullmatch(pattern, u.path.rstrip("/"))
        if m:
            return site + ":" + m[1], "https://" + host + m[0]


def same_description(a, b):
    # Compare ordered phrases, allowing formatting changes and short preambles.
    def phrases(text):
        words = re.findall(r"[а-яa-z0-9]+", e.plain(text).replace("ё", "е"))
        return set(zip(words, words[1:], words[2:], words[3:], words[4:]))

    x, y = phrases(a), phrases(b)
    return len(x & y) >= max(6, 0.65 * max(len(x), len(y)))


def equal(a, b):
    def tokens(v):
        return re.findall(r"[а-яёa-z0-9+#]+", v.casefold().replace("\u200b", ""))

    return bool(tokens(a)) and tokens(a) == tokens(b)


def matches(row, title, company, description):
    return (
        equal(title, row["title"])
        and equal(company, row["company"])
        and same_description(row["description"], description)
    )


def lookup(p, site, row):
    """Only accept links to the board being searched, never arbitrary URLs from a feed."""
    title = row["title"]
    if site == "hh":
        params = dict(
            text=title + " " + row["company"],
            search_field=["name", "company_name"],
            search_period=7,
            order_by="publication_time",
        )
        h.visit(p, h.BASE + "/search/vacancy?" + urlencode(params, doseq=True))
        h.region_guard(p)
        sel = 'a[data-qa="serp-item__title"],a[data-qa="vacancy-serp__vacancy-title"]'
    else:
        host = TARGETS[site][0]
        query = {"q" if site == "habr" else "qs": title}
        url = "https://" + host + "/vacancies?" + urlencode(query)
        r = p.goto(url, wait_until="domcontentloaded", timeout=30000)
        if not r or r.status >= 400 or not it.same(p.url, site):
            raise h.Halt("Поиск на площадке недоступен")
        if (
            h.WALL.search(p.locator("body").inner_text())
            or p.locator('iframe[src*="captcha"]:visible').count()
        ):
            raise h.AuthNeeded("Площадка запросила проверку")
        sel = (
            'a.vacancy-card__title-link[href*="/vacancies/"]'
            if site == "habr"
            else 'a.title[href*="/vacancy/"]'
        )
    cards = p.locator(sel)
    if not cards.count():
        try:
            cards.first.wait_for(state="attached", timeout=2200)
        except h.BrowserTimeout:
            return set()
    result = set()
    for link in cards.all():
        if equal(link.inner_text(), title):
            target = destination(urljoin(p.url, link.get_attribute("href") or ""))
            if target and target[0].startswith(site + ":"):
                result.add(target)
    return result


def inspect_card(p, site, target, row):
    if site == "hh":
        h.visit(p, target[1])
        h.region_guard(p)
        if destination(p.url) != target:
            return False
        v = h.vacancy(p)
        return not v["archived"] and matches(
            row, v["name"], v["employer"]["name"], v["description"]
        )
    r = p.goto(target[1], wait_until="domcontentloaded", timeout=25000)
    if not r or r.status >= 400 or destination(p.url) != target:
        raise h.Halt("Не удалось проверить оригинал")
    if h.WALL.search(p.locator("body").inner_text()):
        raise h.AuthNeeded("Площадка запросила проверку")
    title, company, desc, _ = it.details(p, site)
    return matches(row, title, company, desc)


def running(c, cfg):
    return h.current(c, cfg) and (not cfg["auto"] or e.count(c) < cfg["limit"])


def pending(c, key):
    return c.execute(
        "select * from jobs where id=? and status='review' and proof='' and not exists(select 1 from attempts where id=jobs.id)",
        (key,),
    ).fetchone()


def record(c, row, msg, target=None):
    native, url = target or ("", "")
    c.execute(
        "insert or replace into originals values(?,?,?,?,?)",
        (row["id"], native, url, msg, e.now()),
    )
    c.commit()


def deliver(c, p, row, target, cfg):
    native, url = target
    src = native.split(":")[0]
    key = row["id"]
    origin = key.split(":")[0]
    if (
        origin not in AGGREGATORS
        or origin not in cfg["sources"]
        or src not in cfg["sources"]
        or destination(url) != target
        or not running(c, cfg)
        or not cfg["auto"]
        or not e.ready(src)
        or not pending(c, key)
    ):
        return
    if c.execute(
        "select 1 from jobs where status='uncertain' and (id like ? or id like ?)",
        (src + ":%", origin + ":%"),
    ).fetchone():
        raise h.Halt("Проверьте попытку без подтверждения")
    if (
        c.execute(
            "select 1 from jobs where id=? and not (status='queued' or (status='review' and proof=''))",
            (native,),
        ).fetchone()
        or c.execute("select 1 from yj_attempts where target=?", (native,)).fetchone()
    ):
        return h.update(c, key, "review", "Уже обработано на исходной площадке")
    if src != "hh":
        return it.application(c, p, row, cfg, original=target)
    h.visit(p, url)
    if destination(p.url) != target:
        return h.update(c, key, "review", "Изменился адрес вакансии")
    v = h.vacancy(p)
    if not matches(row, v["name"], v["employer"]["name"], v["description"]):
        return h.update(c, key, "review", "Данные оригинала изменились")
    why = e.reason(v, cfg)
    if why:
        return h.update(c, key, "review", why)
    h.respond(c, p, key, v, cfg, original=native)


def route(c, p, site, row, cfg):
    key = row["id"]
    origin = key.split(":")[0]
    label = e.names[site]
    e.log(c, origin, "Ищу оригинал • " + label + " • " + row["company"])
    targets = lookup(p, site, row)
    if len(targets) > 5:
        record(c, row, "Слишком много совпадений • " + label)
        return "ambiguous"
    matches_found = []
    for target in sorted(targets):
        if not running(c, cfg) or e.stop.wait(0.65):
            return "stop"
        if inspect_card(p, site, target, row):
            matches_found.append(target)
    if len(matches_found) > 1:
        record(c, row, "Несколько совпадений • " + label)
        return "ambiguous"
    if not matches_found:
        return "miss"
    target = matches_found[0]
    record(c, row, "Оригинал проверен • " + label, target)
    e.log(c, origin, "Оригинал найден • " + target[1])
    if cfg["auto"]:
        deliver(c, p, row, target, cfg)
    return "matched"


def on_board(site, keys, cfg):
    """Run in the thread that owns the persisted browser. Never share DB connections."""
    results = {}
    with closing(e.db()) as c:
        try:
            with h.browser(site) as p:
                for key in keys:
                    if not running(c, cfg):
                        break
                    row = pending(c, key)
                    if not row:
                        continue
                    results[key] = route(c, p, site, row, cfg)
                    if e.stop.wait(1):
                        break
        except Exception as exc:
            c.rollback()
            if isinstance(exc, h.AuthNeeded):
                h.require_login(site, str(exc))
            msg = str(exc) if isinstance(exc, h.Halt) else h.error_hint(exc)
            for origin in {k.split(":")[0] for k in keys}:
                e.log(c, origin, e.names[site] + " • " + msg)
    return results


def process(c, cfg, ids):
    if not running(c, cfg):
        return
    sites = [
        site
        for site in TARGETS
        if site in cfg["sources"]
        and not h.blocked(site)
        and (not cfg["auto"] or e.ready(site))
    ]
    todo = {}
    for key, hint in ids.items():
        origin = key.split(":")[0]
        if origin not in cfg["sources"] or origin not in AGGREGATORS:
            continue
        row = pending(c, key)
        if not row:
            continue
        if not sites:
            record(c, row, "Подключите HH, Хабр Карьеру или GeekJob")
            continue
        if not same_description(row["description"], row["description"]):
            record(c, row, "Мало текста для проверки оригинала")
            continue
        todo[key] = sorted(sites, key=lambda s: s != hint)
    misses = {key: [] for key in todo}
    failed = set()
    for index in range(len(sites)):
        for site in sites:
            if not running(c, cfg):
                return
            keys = [k for k, order in todo.items() if order[index] == site]
            if not keys or site in failed:
                continue
            results = h.submit(site, on_board, site, keys, cfg).result()
            if set(keys) - results.keys():
                failed.add(site)
            for key, result in results.items():
                if result == "miss":
                    misses[key].append(e.names[site])
                else:
                    todo.pop(key, None)
    if not running(c, cfg):
        return
    for key in todo:
        row = pending(c, key)
        if row:
            checked = misses[key]
            record(
                c,
                row,
                (
                    "Совпадение не найдено • "
                    if len(checked) == len(sites)
                    else "Проверка неполная • "
                )
                + (", ".join(checked) or "повтор в следующем цикле"),
            )
    for origin in {k.split(":")[0] for k in todo}:
        e.log(
            c,
            origin,
            "Без подтверждённого оригинала — "
            + str(sum(k.startswith(origin + ":") for k in todo)),
        )
