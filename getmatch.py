"""Read published getmatch job pages without creating a user account."""

import json
import re

import requests

import sources
import youngjunior as y

BASE = "https://getmatch.ru"
POST = re.compile(r"<loc>https://getmatch\.ru(/vacancies/(\d+)-[a-z0-9-]+)</loc>")
ROLES = re.compile(
    r"devops|podderzhk|support|administrator|infrastrukt|soprovozhden|help-desk|service-desk|linux"
)
SKIP = re.compile(r"senior|middle|starshii|vedushchii|rukovoditel|lead|menedzher")


def listing(doc, path, num, cfg):
    section = re.search(
        r'<section class="b-vacancy-description[^"]*">(.*?)</section>', doc, re.DOTALL
    )
    if not section:
        return
    head = " ".join(sources.clean(doc[doc.find("<h1") : section.start()]).split())
    if re.search(
        r"Уровень\s+(?:Senior|Middle|Lead|C-level)|Требуемый опыт\s+[2-9]",
        head,
        re.IGNORECASE,
    ):
        return
    for raw in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', doc, re.DOTALL
    ):
        d = json.loads(raw)
        if not isinstance(d, dict) or d.get("@type") != "JobPosting":
            continue
        if d.get("jobLocationType") != "TELECOMMUTE" and re.search(
            r"полная удал[её]нка", d.get("description", ""), re.IGNORECASE
        ):
            d["jobLocationType"] = "TELECOMMUTE"
        if not d.get("jobLocation") and "Москва" in head:
            d["jobLocation"] = [{"address": {"addressLocality": "Москва"}}]
        d["description"] = section[1]
        job = y.candidate(d, path, cfg, getmatch_id=num)
        if (
            job
            and job["salary"].get("to")
            and "до налогов" in head
            and job["salary"]["to"] * 0.87 < cfg["minimum"]
        ):
            return
        return job


def discover(c, session, cfg, stop, ids):
    def page(path):
        res = session.get(BASE + path, timeout=(6, 24), allow_redirects=False)
        res.raise_for_status()
        if res.status_code != 200:
            raise ValueError("Переадресация")
        return res.content.decode("utf8")

    urls = sorted(
        POST.findall(page("/sitemap.xml")), key=lambda z: int(z[1]), reverse=True
    )
    if not urls:
        return "Ошибка • getmatch не вернул список вакансий"
    # Limit requests to recent relevant entries.
    candidates = [
        (path, n)
        for path, n in urls[:700]
        if ROLES.search(path) and not SKIP.search(path)
    ][:15]
    added = errors = 0
    for path, n in candidates:
        if stop.wait(0.7):
            return "Поиск остановлен"
        try:
            job = listing(page(path), path, n, cfg)
            if job:
                added += sources.store(c, job, 7)
                ids[job["id"]] = ""
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            requests.RequestException,
        ) as exc:
            errors += 1
            if (
                getattr(getattr(exc, "response", None), "status_code", 0)
                in (401, 403, 429)
                or errors >= 3
            ):
                break
    return f"Отобрано ссылок — {len(candidates)}. Новых после фильтров — {added}. Ошибок загрузки — {errors}."
