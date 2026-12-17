"""Read-only adapters; a source failure never cancels another source."""

import re, html, sys, time, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urljoin
import requests
from job_agent import MIN_NET, evaluate, now, norm

EXCLUDED = re.compile(r"(?i)\b(?:метрополитен|гбу|фгбу|мку|гку|фку|мбу)\b")


def clean(value):
    return html.unescape(re.sub(r"<[^>]*>", " ", str(value or ""))).strip()


def field(node, name):
    for child in node:
        if child.tag.rsplit("}", 1)[-1] == name:
            return "".join(child.itertext()).strip() or child.get("href", "")
    return ""


def rss_jobs(xml, base):
    root = ET.fromstring(xml)
    if root.tag.rsplit("}", 1)[-1] not in ("rss", "feed", "RDF"):
        raise ValueError("Ответ не RSS/Atom")
    for n in root.iter():
        if n.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        title = clean(field(n, "title"))
        url = urljoin(base, field(n, "link"))
        if (
            not title
            or not field(n, "link")
            or urlsplit(url).scheme != "https"
            or urlsplit(url).hostname != "career.habr.com"
            or not re.search(r"/vacancies/\d+", url)
        ):
            continue
        desc = clean(
            field(n, "description") or field(n, "summary") or field(n, "content")
        )
        company = clean(
            field(n, "company")
            or field(n, "employer")
            or field(n, "creator")
            or field(n, "author")
        )
        if not company:
            # Some feeds expose the employer as a labelled field in the description.
            m = re.search(r"(?:Компания|Работодатель)\s*:\s*([^\n;|]+)", desc, re.I)
            company = m.group(1).strip() if m else ""
        m = re.search(r"/vacancies/(\d+)", url)
        vid = m.group(1)
        yield {
            "id": "habr:" + vid,
            "title": title,
            "company": company,
            "url": "https://career.habr.com/vacancies/" + vid,
            "description": desc,
            "date": field(n, "pubDate") or field(n, "published") or field(n, "updated"),
            "area": "",
            "salary": {},
        }


def trud_jobs(data):
    if str(data.get("status", "200")) != "200" or "results" not in data:
        raise ValueError("API вернул ошибку или неизвестную схему")
    for wrapper in data["results"].get("vacancies", []):
        v = wrapper.get("vacancy", {})
        co = v.get("company") or {}
        url = v.get("vac_url") or ""
        vid = v.get("id")
        if (
            not vid
            or urlsplit(url).scheme not in ("https", "http")
            or urlsplit(url).hostname not in ("trudvsem.ru", "www.trudvsem.ru")
        ):
            continue
        try:
            hi = int(v.get("salary_max") or 0) or None
            lo = int(v.get("salary_min") or 0) or None
        except (ValueError, TypeError):
            hi = lo = None
        req = v.get("requirement") or {}
        desc = " ".join(
            clean(x)
            for x in (
                v.get("duty"),
                req.get("qualification") if isinstance(req, dict) else req,
                v.get("schedule"),
                v.get("employment"),
                v.get("salary"),
                v.get("job-name"),
            )
        )
        yield {
            "id": "trudvsem:" + str(vid),
            "title": v.get("job-name", ""),
            "company": co.get("name", ""),
            "url": url,
            "description": desc,
            "date": v.get("creation-date", ""),
            "area": (v.get("region") or {}).get("name", ""),
            "salary": {"currency": "RUR", "from": lo, "to": hi, "gross": None},
        }


def store(c, j, days):
    title = j["title"]
    co = j["company"]
    desc = j["description"]
    area = j["area"]
    salary = j["salary"]
    date = j["date"]
    if EXCLUDED.search(co):
        return 0
    if date:
        try:
            try:
                d = datetime.fromisoformat(date.replace("Z", "+00:00"))
            except ValueError:
                d = parsedate_to_datetime(date)
            if not d.tzinfo:
                d = d.replace(tzinfo=timezone.utc)
            if d < datetime.now(timezone.utc) - timedelta(days=days):
                return 0
        except (ValueError, TypeError, OverflowError):
            pass
    text = (title + " " + desc + " " + area).lower()
    remote = bool(re.search(r"удал[её]н|\bremote\b|дистанцион", text))
    moscow = bool(re.search(r"москв|москве|москва|\bmoscow\b", text))
    if area and not moscow and not remote:
        return 0
    if salary.get("to") is not None and salary["to"] < MIN_NET:
        return 0
    # Missing location, salary and employer must remain manual-review items.
    v = {"name": title, "description": desc, "area": {"id": "1"}, "salary": salary}
    result = evaluate(v)
    if not result:
        return 0
    cat, score, notes = result
    notes = "; ".join(
        [
            notes,
            "Источник: предварительная карточка; проверить полное описание и актуальность",
        ]
        + ([] if moscow or remote else ["Локация неизвестна"])
        + ([] if co else ["Работодатель неизвестен"])
        + ([] if date else ["Дата неизвестна"])
    )
    if j["id"].startswith(("yj:", "gm:", "remotive:")):
        notes += "\n" + date[:10] + " · " + area + "\n" + desc[:700]
    key = norm(co) + "|" + norm(title) if co else j["id"]
    if j["id"].startswith(("habr:", "geek:", "yj:", "gm:", "remotive:")):
        # A read-only listing must not consume the HH application slot.
        if c.execute("select 1 from jobs where dedup=?", (key,)).fetchone():
            return 0
        key = j["id"].split(":")[0] + "|" + key
    row = c.execute(
        "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            j["id"],
            co or "Не указан",
            title,
            j["url"],
            cat,
            score,
            notes,
            "review",
            now(),
            now(),
            "",
            desc,
            key,
        ),
    )
    c.commit()
    return row.rowcount


def fetch(s, url, **params):
    r = s.get(url, params=params, timeout=(5, 12))
    r.raise_for_status()
    return r


def habr(c, a, s):
    r = fetch(s, a.rss_url)
    jobs = list(rss_jobs(r.content, a.rss_url))
    added = sum(store(c, j, a.days) for j in jobs)
    print(f"[habr] карточек {len(jobs)}, новых в очереди {added}")
    return len(jobs)


def trudvsem(c, a, s):
    seen = set()
    added = 0
    for q in [
        "системный администратор",
        "техническая поддержка",
        "сопровождение приложений",
        "DevOps",
        "инженер инфраструктуры",
    ]:
        for page in range(a.pages):
            r = fetch(
                s,
                "https://opendata.trudvsem.ru/api/v1/vacancies/region/7700000000000",
                text=q,
                limit=50,
                offset=page,
                modifiedFrom=(
                    datetime.now(timezone.utc) - timedelta(days=a.days)
                ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            jobs = list(trud_jobs(r.json()))
            for j in jobs:
                if j["id"] not in seen:
                    seen.add(j["id"])
                    added += store(c, j, a.days)
            if len(jobs) < 50:
                break
            time.sleep(0.5)
        time.sleep(0.5)
    print(f"[trudvsem] карточек {len(seen)}, новых в очереди {added}")
    return len(seen)


def run_sources(c, a, hh):
    names = list(dict.fromkeys(x.strip() for x in a.sources.split(",") if x.strip()))
    if not names or any(n not in ("habr", "trudvsem", "hh") for n in names):
        raise ValueError("Источники: habr,trudvsem,hh")
    if a.pages < 1 or a.days < 1:
        raise ValueError("pages и days должны быть положительными")
    ok = 0
    with requests.Session() as s:
        s.headers["User-Agent"] = "PersonalJobQueue/0.2 (RSS and open data reader)"
        for name in names:
            print(f"[{name}] начинаю поиск", flush=True)
            try:
                if name == "hh":
                    hh(c, a)
                elif name == "habr":
                    habr(c, a, s)
                else:
                    trudvsem(c, a, s)
                ok += 1
            except (
                requests.RequestException,
                RuntimeError,
                ValueError,
                ET.ParseError,
                KeyError,
                TypeError,
                AttributeError,
            ) as e:
                print(
                    f"[{name}] недоступен: {e}. Перехожу дальше.",
                    file=sys.stderr,
                    flush=True,
                )
    print(f"Источники без ошибок: {ok}/{len(names)}. Отправлено: 0. ")
    return ok > 0


def habr_search(c, session, args, words, exclude, minimum, candidates=None):
    terms = list(
        dict.fromkeys(
            [
                "",
                "технической поддержки",
                "системный администратор",
                "сопровождения",
                "DevOps",
            ]
            + words
        )
    )
    seen = set()
    added = failed = 0
    for term in terms:
        if candidates is not None:
            from engine import stop

            if stop.is_set():
                break
        try:
            r = fetch(session, args.rss_url, **({"q": term} if term else {}))
            jobs = list(rss_jobs(r.content, args.rss_url))
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            failed += 1
            if (
                getattr(getattr(exc, "response", None), "status_code", 0)
                in (401, 403, 429)
                or failed >= 3
            ):
                break
            continue
        for job in jobs:
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            if any(norm(x) and norm(x) in norm(job["company"]) for x in exclude):
                continue
            match = re.match(r"Требуется «(.+)»(?:\s*\((.*)\))?$", job["title"])
            meta = ""
            if match:
                job["title"] = match[1].strip()
                meta = match[2] or ""
            if re.search(
                r"\b(?:старший|пентестер|редактор|круглосуточн\w*|дежурн\w*|1[сc]|менеджер|администратор проектов)\b",
                job["title"],
                re.I,
            ):
                continue
            text = meta + " " + job["description"]
            if (
                re.search(r"devops", job["title"], re.I)
                and re.search(r"\bmiddle\b", text, re.I)
                and not re.search(r"\bjunior\b", text, re.I)
            ):
                continue
            if not re.search(
                r"\bМосква\b|можно удал[её]нно|удал[её]нная работа|\bremote\b",
                text,
                re.I,
            ):
                continue
            if re.search(
                r"#(?:senior|lead)\b|\b(?:senior|lead|руководитель|выездной)\b",
                job["title"] + " " + job["description"],
                re.I,
            ):
                continue
            pay = re.search(
                r"до\s+([0-9 ]+)\s*₽",
                text.replace(chr(160), " ").replace(chr(8239), " "),
                re.I,
            )
            if pay and int(pay[1].replace(" ", "") or 0) < minimum:
                continue
            job["area"] = meta
            added += store(c, job, args.days)
            if candidates is not None:
                candidates.append(job["id"])
        time.sleep(0.5)
    return f"Уникальных карточек — {len(seen)}. Новых после фильтров — {added}. Ошибок загрузки — {failed}."
