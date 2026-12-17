"""Young&Junior discovery and handoff to the original job board."""

import json
import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser

import requests

import job_agent as jobs
import sources

BASE = "https://youngjunior.ru"
FEEDS = (
    "/devops/jobs",
    "/devops/internships",
    "/skills/linux",
    "/skills/sql",
    "/location/moscow",
    "/location/remote",
)
CARD = re.compile(r"/[a-z0-9-]+/jobs/([0-9]{1,14})")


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


def candidate(d, path, cfg, *, getmatch_id=None):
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
        "id": "gm:" + getmatch_id if getmatch_id else "yj:" + CARD.fullmatch(path)[1],
        "url": "https://getmatch.ru" + path if getmatch_id else BASE + path,
        "title": title,
        "company": company,
        "description": desc,
        "date": d["datePosted"],
        "area": "Удалённо" if remote else "Москва",
        "salary": pay,
    }


def publisher(doc):
    # Only the visible attribution, never a gated outbound link.
    visible = re.sub(
        r"<(script|style)\b.*?</\1>", " ", doc, flags=re.IGNORECASE | re.DOTALL
    )
    m = re.search(
        r"эту вакансию мы нашли в\s+(hh\.ru|habr career|хабр карьера|career\.habr\.com|geekjob(?:\.ru)?)\b",
        " ".join(sources.clean(visible).lower().split()),
        re.IGNORECASE,
    )
    if m:
        name = m[1].lower()
        return (
            "hh" if name == "hh.ru" else "geek" if name.startswith("geek") else "habr"
        )
    return ""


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
            doc = page(path)
            d = posting(doc, num)
            job = candidate(d, path, cfg)
            if job:
                added += sources.store(c, job, 7)
                ids[job["id"]] = publisher(doc)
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
