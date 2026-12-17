"""Young&Junior discovery and handoff to the original job board."""

import json
import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urlsplit

import requests

import job_agent as jobs
import sources

BASE = "https://youngjunior.ru"
FEEDS = (
    "/devops/jobs",
    "/devops/internships",
    "/skills/linux",
    "/location/moscow",
    "/location/remote",
)
CARD = re.compile(r"/[a-z0-9-]+/jobs/([0-9]{1,14})")
TARGETS = {
    "hh": ("hh.ru", r"/vacancy/([0-9]+)"),
    "habr": ("career.habr.com", r"/vacancies/([0-9]+)"),
    "geek": ("geekjob.ru", r"/vacancy/([0-9a-f]{24})"),
}


class Listings(HTMLParser):
    """Use only links from the public listing, never adverts or scripts."""

    def __init__(self):
        super().__init__()
        self.items = {}
        self.path = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.path = dict(attrs).get("href") or ""
            self.parts = []

    def handle_data(self, data):
        if self.path and data.strip():
            self.parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "a" and self.path:
            match = CARD.fullmatch(self.path)
            if match and self.parts:
                self.items[match[1]] = (self.path, self.parts[0])
            self.path = None


def posting(doc, number):
    for raw in re.findall(
        r"""<script\b[^>]*type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
        doc,
        re.IGNORECASE | re.DOTALL,
    ):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and data.get("@type") == "JobPosting"
            and str((data.get("identifier") or {}).get("value")) == number
        ):
            return data
    raise ValueError("Не распознана вакансия")


def timestamp(value):
    date = datetime.fromisoformat(value)
    return date if date.tzinfo else date.replace(tzinfo=UTC)


def candidate(d, path, cfg):
    now = datetime.now(UTC)
    if not now - timedelta(days=7) <= timestamp(d["datePosted"]) <= now:
        return
    if d.get("validThrough") and timestamp(d["validThrough"]) < now:
        return
    title = d["title"].strip()
    company = d["hiringOrganization"]["name"].strip()
    desc = " ".join(sources.clean(d["description"]).split())
    if (
        not company
        or not desc
        or any(
            jobs.norm(co) and jobs.norm(co) in jobs.norm(company)
            for co in cfg["exclude"].split(",")
        )
    ):
        return
    if re.search(
        r"\b(?:1[сc]|преподаватель|менеджер|дежурный|старший|редактор|middle|миддл)\b",
        title,
        re.IGNORECASE,
    ):
        return
    if not re.search(
        r"devops|поддерж|support|администрат|сопровожд|инфраструктур|service desk|help ?desk|автоматизац.*(?:разработ|linux|инфраструктур|сервер)",
        title,
        re.IGNORECASE,
    ):
        return
    places = d.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    cities = [
        p["address"].get("addressLocality", "") for p in places if p.get("address")
    ]
    remote = d.get("jobLocationType") == "TELECOMMUTE"
    if remote:
        regions = d.get("applicantLocationRequirements") or []
        if isinstance(regions, dict):
            regions = [regions]
        if regions and not any(
            str(r.get("name", "")).lower()
            in {"ru", "russia", "россия", "рф", "russian federation"}
            for r in regions
        ):
            return
    elif not any(c.lower() in ("москва", "moscow") for c in cities):
        return
    salary = d.get("baseSalary") or {}
    pay = {}
    if salary.get("currency") in ("RUB", "RUR"):
        amount = salary.get("value") or {}
        if amount.get("unitText") == "MONTH":
            hi = amount.get("maxValue", amount.get("value"))
            if hi is not None and float(hi) < cfg["minimum"]:
                return
            pay = {
                "currency": "RUR",
                "to": float(hi) if hi is not None else None,
                "gross": None,
            }
    return {
        "id": "yj:" + CARD.fullmatch(path)[1],
        "url": BASE + path,
        "title": title,
        "company": company,
        "description": desc,
        "date": d["datePosted"],
        "area": "Удалённо" if remote else "Москва",
        "salary": pay,
    }


def discover(c, session, cfg, stop, ids):
    links = {}
    failures = 0
    added = 0

    def page(path):
        res = session.get(BASE + path, timeout=(6, 20), allow_redirects=False)
        if res.status_code in (502, 503, 504) and not stop.wait(1):
            res = session.get(BASE + path, timeout=(6, 20), allow_redirects=False)
        res.raise_for_status()
        if res.status_code != 200:
            raise ValueError("Переадресация")
        return res.content.decode("utf-8")

    def blocked(exc):
        return getattr(getattr(exc, "response", None), "status_code", 0) in (
            401,
            403,
            429,
        )

    for path in FEEDS:
        if stop.is_set():
            return "Поиск остановлен"
        try:
            parser = Listings()
            parser.feed(page(path))
            if not parser.items:
                raise ValueError("Список не распознан")
            links.update(parser.items)
        except (requests.RequestException, ValueError) as exc:
            if blocked(exc):
                return f"Ошибка доступа • HTTP {exc.response.status_code}"
            failures += 1
        if stop.wait(0.4):
            return "Поиск остановлен"
    for num, (path, title) in links.items():
        if stop.is_set():
            return "Поиск остановлен"
        if not re.search(jobs.ROLE, title, re.IGNORECASE) or re.search(
            jobs.SENIOR, title, re.IGNORECASE
        ):
            continue
        try:
            d = posting(page(path), num)
            job = candidate(d, path, cfg)
            if job:
                added += sources.store(c, job, 7)
                if d.get("directApply") is False:
                    ids.append(job["id"])
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
        ) as exc:
            failures += 1
            if blocked(exc):
                return f"Ошибка доступа • HTTP {exc.response.status_code}"
        if stop.wait(0.5):
            return "Поиск остановлен"
    return f"Уникальных ссылок — {len(links)}. Новых после фильтров — {added}. Ошибок загрузки — {failures}."


def destination(url):
    """Reconstruct a canonical vacancy URL, dropping all tracking data."""
    u = urlsplit(url)
    if u.scheme != "https":
        return
    for src, (host, pattern) in TARGETS.items():
        if u.netloc != host and not (
            src == "hh" and re.fullmatch(r"[a-z0-9-]+\.hh\.ru", u.netloc)
        ):
            continue
        match = re.fullmatch(pattern, u.path.rstrip("/"))
        if match:
            return src + ":" + match[1], "https://" + host + match[0]


def needs_login(p):
    return (
        p.get_by_role(
            "button", name=re.compile(r"^(?:menu\s+)?Войти$", re.IGNORECASE)
        ).first.is_visible()
        or p.locator("#sofi-login-title:visible").count() > 0
    )


def resolve(p, row):
    """Follow only a non-direct posting's regular Apply button, never an ad."""
    import hh_browser as h

    path = urlsplit(row["url"]).path
    if row["url"] != BASE + path or not CARD.fullmatch(path):
        return
    r = p.goto(row["url"], wait_until="domcontentloaded", timeout=25000)
    if not r or r.status != 200 or p.url != row["url"]:
        return
    data = posting(p.content(), row["id"].split(":")[1])
    if (
        data.get("directApply") is not False
        or jobs.norm(data["title"]) != jobs.norm(row["title"])
        or jobs.norm(data["hiringOrganization"]["name"]) != jobs.norm(row["company"])
    ):
        return
    # A restored session may replace the server-rendered sign-in button.
    if needs_login(p):
        p.wait_for_timeout(1500)
    if needs_login(p) or h.WALL.search(p.locator("body").inner_text()):
        raise h.Halt("Повторите вход в Young&Junior")
    button = p.locator("main button:visible").filter(
        has_text=re.compile(r"^\s*Откликнуться\s*$")
    )
    if button.count() != 1:
        return
    old = list(p.context.pages)
    button.click()
    try:
        for _ in range(24):
            for tab in p.context.pages:
                if tab == p or tab not in old:
                    result = destination(tab.url)
                    if result:
                        return result
            if p.is_closed():
                return
            if p.url.startswith(BASE + "/"):
                if needs_login(p):
                    raise h.Halt("Повторите вход в Young&Junior")
                for link in p.locator('[role="dialog"] a[href]:visible').all():
                    result = destination(link.get_attribute("href") or "")
                    if result:
                        return result
            p.wait_for_timeout(250)
    finally:
        for tab in p.context.pages:
            if tab not in old:
                tab.close()


def deliver(c, p, row, target, cfg):
    import engine as e
    import hh_browser as h
    import it_boards

    native, url = target
    src = native.split(":")[0]
    key = row["id"]
    if (
        not h.current(c, cfg)
        or not cfg["auto"]
        or src not in cfg["sources"]
        or "yj" not in cfg["sources"]
        or not e.ready(src)
        or destination(url) != target
    ):
        return
    if c.execute(
        "select 1 from jobs where status='uncertain' and (id like ? or id like 'yj:%')",
        (src + ":%",),
    ).fetchone():
        raise h.Halt("Проверьте попытку без подтверждения")
    if c.execute(
        "select 1 from jobs where id=? and status not in ('queued','review')", (native,)
    ).fetchone():
        return h.update(c, key, "review", "Уже обработано на исходной площадке")
    if src != "hh":
        return it_boards.application(c, p, row, cfg, original=target)
    h.visit(p, url)
    if destination(p.url) != target:
        return h.update(c, key, "review", "Изменился адрес вакансии")
    v = h.vacancy(p)
    if e.norm(v["name"]) != e.norm(row["title"]) or e.norm(
        v["employer"]["name"]
    ) != e.norm(row["company"]):
        return h.update(
            c, key, "review", "Должность или работодатель не совпадают с HH"
        )
    why = e.reason(v, cfg)
    if why:
        return h.update(c, key, "review", why)
    h.respond(c, p, key, v, cfg, original=native)


def process(c, cfg, ids):
    import engine as e
    import hh_browser as h

    if not cfg["active"] or not cfg["auto"] or not e.ready("yj"):
        return
    enabled = {s for s in TARGETS if s in cfg["sources"] and e.ready(s)}
    if not enabled:
        return e.log(c, "yj", "Подключите и выберите исходную площадку")

    def running():
        return h.current(c, cfg) and e.count(c) < cfg["limit"]

    def pending(key):
        return c.execute(
            "select * from jobs where id=? and status='review' and proof='' and not exists(select 1 from attempts where id=jobs.id)",
            (key,),
        ).fetchone()

    if c.execute(
        "select 1 from jobs where id like 'yj:%' and status='uncertain'"
    ).fetchone():
        return e.log(c, "yj", "Сверьте прошлую попытку с историей исходной площадки")
    if not running() or not any(pending(k) for k in ids):
        return
    groups = {}
    with h.browser("yj") as p:
        for key in ids:
            if not running():
                return
            row = pending(key)
            if not row:
                continue
            target = resolve(p, row)
            if not target:
                h.update(
                    c,
                    key,
                    "review",
                    "Переход к оригиналу не распознан. Проверьте вручную",
                )
                continue
            site = target[0].split(":")[0]
            if site in enabled:
                groups.setdefault(site, []).append((key, target))
            else:
                e.log(c, "yj", "Нужен вход и выбор площадки • " + e.names[site])
            if e.stop.wait(1):
                return
    for src, items in groups.items():
        if not running():
            return
        with h.browser(src) as p:
            for key, target in items:
                if not running():
                    return
                row = pending(key)
                if row:
                    e.log(
                        c,
                        "yj",
                        "Проверяю оригинал • " + e.names[src] + " • " + row["company"],
                    )
                    deliver(c, p, row, target, cfg)
                    if e.stop.wait(2):
                        return
