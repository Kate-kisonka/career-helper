"""IT boards. Only submit a recognised on-site form in the user's own profile."""

import re, requests
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urljoin
from contextlib import closing
from playwright.sync_api import TimeoutError as BrowserTimeout
import engine as e
import hh_browser as h
from sources import clean, store

HOST = {"habr": "career.habr.com", "geek": "geekjob.ru"}
START = {
    "habr": "https://career.habr.com/vacancies",
    "geek": "https://geekjob.ru/vacancies",
}
PATH = {"habr": r"/vacancies/[0-9]+", "geek": r"/vacancy/[a-f0-9]{24}"}
FORM = {
    "habr": "article.vacancy-show form, #response, #vacancy-response, .vacancy-response, .vacancy-response-form, .response-form, [role=dialog]",
    "geek": "#respond, [role=dialog]",
}
DONE = re.compile(
    r"^(?:вы (?:уже )?отклика?лись|вы (?:уже )?откликнулись|(?:ваш )?отклик (?:успешно )?отправлен|вы отправили отклик|отклик доставлен)(?:[.! ]|$)",
    re.I,
)
SEND = re.compile(r"^(?:Отправить (?:отклик|резюме)|Откликнуться|Отправить)$", re.I)


def linked(src):
    return not h.blocked(src) and (e.j.ROOT / (src + "-session")).is_file()


def same(url, src):
    return urlsplit(url).scheme == "https" and urlsplit(url).netloc == HOST[src]


def login(src):
    outcome = "error"
    result = "Вход не завершён"
    try:
        with h.browser(src) as p:
            p.bring_to_front()
            if not (src == "habr" and urlsplit(p.url).hostname == "account.habr.com"):
                p.goto(START[src], wait_until="domcontentloaded", timeout=30000)
            prompt = (
                "Войди в "
                + e.names[src]
                + ", вернись на сайт с вакансиями и нажми «Я вошла»."
            )
            h._state("waiting", prompt)
            while not h.cancel_requested.is_set():
                tabs = [t for t in p.context.pages if not t.is_closed()]
                if not tabs:
                    outcome, result = "closed", "Окно закрыто до подтверждения входа"
                    break
                if h.finish_requested.is_set():
                    h.finish_requested.clear()
                    tab = next((t for t in reversed(tabs) if same(t.url, src)), None)
                    if any(
                        urlsplit(t.url).hostname == "account.habr.com" for t in tabs
                    ) and (
                        not tab
                        or tab.get_by_text("Войти", exact=True).first.is_visible()
                    ):
                        h._state(
                            "waiting",
                            "Хабр просит завершить вход. После проверки вернись на Хабр Карьеру.",
                        )
                        continue
                    if (
                        not tab
                        or tab.get_by_text(
                            re.compile(r"^(Войти|Вход|Войти / Регистрация)$")
                        ).first.is_visible()
                        or urlsplit(tab.url).path.startswith("/signin")
                    ):
                        h._state("waiting", prompt)
                        continue
                    (e.j.ROOT / (src + "-session")).write_text("confirmed")
                    h.require_login(src, "")
                    outcome, result = (
                        "ok",
                        "Профиль сохранён. Доступ проверяется при открытии вакансии.",
                    )
                    break
                tabs[-1].wait_for_timeout(300)
            else:
                outcome, result = "cancelled", "Вход отменён"
                h.close_session()
    except Exception as exc:
        result = h.error_hint(exc)
    finally:
        h._state(outcome, result, False)
        with closing(e.db()) as c:
            e.log(c, src, result)


def start_login(src):
    with h.control:
        if src not in HOST or h.status()["busy"] or h.locks[src].locked():
            return False
        h.login_state["site"] = src
        h.finish_requested.clear()
        h.cancel_requested.clear()
        h._state("starting", "Открываю " + e.names[src] + "…")
        h.submit(src, login, src)
        return True


def geek_jobs(doc):
    for block in re.findall(
        r"<li\b[^>]*\bcollection-item\b[^>]*>(.*?)</li>", doc, re.S | re.I
    ):
        a = re.search(
            r'<a\b(?=[^>]*class="title")[^>]*href="/vacancy/([0-9a-f]{24})"[^>]*>(.*?)</a>',
            block,
            re.S,
        )
        b = re.search(r"<p[^>]*company-name[^>]*>(.*?)</p>", block, re.S)
        t = re.search(r"<time\b[^>]*>.*?(\d{1,2})\s+([а-я]+)", block, re.S)
        if not (a and b and t):
            continue
        months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
        today = datetime.fromisoformat(e.now())
        try:
            stamp = today.replace(month=months.index(t[2]) + 1, day=int(t[1]))
            if stamp > today:
                stamp = stamp.replace(year=stamp.year - 1)
        except ValueError:
            continue
        if today - stamp > timedelta(days=7):
            continue
        title = clean(a[2])
        company = re.sub(r"^[aа]гентство\s+", "", clean(b[1]), flags=re.I)
        location = (
            clean(block.split("</a>")[0])
            + " "
            + ("remote" if "remote-label" in block else "")
        )
        if not re.search(r"\bмосква\b|\bremote\b", location, re.I):
            continue
        if re.search(r"\b(?:middle|manager|старший|1[сc]|менеджер)\b", title, re.I):
            continue
        yield dict(
            id="geek:" + a[1],
            title=title,
            company=company,
            description=clean(block),
            date=stamp.isoformat(),
            area=location,
            salary={},
            url="https://geekjob.ru/vacancy/" + a[1],
        )


def geek_search(c, s, cfg, ids):
    seen = set()
    added = 0
    issue = ""
    for page in range(1, 6):
        url = "https://geekjob.ru/vacancies" + ("/" + str(page) if page > 1 else "")
        if e.stop.is_set():
            break
        try:
            res = s.get(url, timeout=(8, 28))
            res.raise_for_status()
        except requests.RequestException as exc:
            issue = (
                " Сбой загрузки страницы "
                + str(page)
                + " • "
                + (
                    "HTTP " + str(exc.response.status_code)
                    if exc.response is not None
                    else type(exc).__name__
                )
            )
            if not seen or (
                exc.response is not None and exc.response.status_code in (401, 403, 429)
            ):
                raise RuntimeError("HTTP • GeekJob." + issue) from exc
            break
        if not same(res.url, "geek"):
            raise RuntimeError("HTTP • переход за пределы GeekJob")
        doc = res.content.decode("utf-8")
        if "vacancy-name" not in doc:
            if page == 1:
                raise RuntimeError("HTTP • GeekJob не вернул список вакансий")
            break
        for job in geek_jobs(doc):
            if job["id"] in seen:
                continue
            seen.add(job["id"])
            if any(
                e.norm(co) and e.norm(co) in e.norm(job["company"])
                for co in e.parts(cfg["exclude"])
            ):
                continue
            added += store(c, job, 7)
            ids.append(job["id"])
        if e.stop.wait(0.7) or f'/vacancies/{page + 1}"' not in doc:
            break
    return f"После проверки даты и региона — {len(seen)}. Новых после фильтров — {added}.{issue}"


def open_card(p, src, url):
    if (
        not same(url, src)
        or not re.fullmatch(PATH[src], urlsplit(url).path)
        or urlsplit(url).query
    ):
        raise h.Halt("Адрес вакансии не совпадает с площадкой")
    r = p.goto(url, wait_until="domcontentloaded", timeout=25000)
    if not r or r.status >= 400:
        raise h.Halt(
            "Не удалось открыть вакансию • HTTP " + str(r.status if r else "—")
        )
    if urlsplit(p.url).hostname == "account.habr.com" or (
        same(p.url, src) and urlsplit(p.url).path.startswith("/signin")
    ):
        raise h.AuthNeeded("Площадка запросила повторный вход")
    if p.url.rstrip("/") != url.rstrip("/"):
        raise h.Halt("Переадресация. Проверь вход на площадку")
    p.locator("h1").first.wait_for(timeout=7000)
    gate(p, src)


def gate(p, src):
    if (
        not same(p.url, src)
        or p.locator('#guest-response:visible, iframe[src*="captcha"]:visible').count()
        or h.WALL.search(p.locator("body").inner_text())
    ):
        raise h.AuthNeeded("Нужен вход или проверка сайта. Открой вход из настроек")
    if p.get_by_text(re.compile("^(Войти|Войти / Регистрация)$")).first.is_visible():
        raise h.AuthNeeded("Сессия недоступна. Повтори вход в настройках")


def confirmed(p, src):
    scope = (
        "article.vacancy-show, #response, #vacancy-response"
        if src == "habr"
        else "#respond, article.vacancy"
    )
    return any(node.is_visible() for node in p.locator(scope).get_by_text(DONE).all())


def details(p, src):
    if src == "habr":
        company = h.text(p, 'article.vacancy-show a.link-comp[href^="/companies/"]')
        desc = h.text(p, ".basic-section--appearance-vacancy-description .style-ugc")
        head = h.text(p, ".vacancy-header")
    else:
        company = h.text(p, 'article.vacancy .company-name a[href^="/company/"]')
        desc = h.text(p, ".vacancy-content .description")
        head = h.text(p, "article.vacancy header")
    return h.text(p, "h1"), company, desc, head


def application(c, p, row, cfg, original=None):
    key, url = row["id"], row["url"]
    if original:
        url = original[1]
    src = (original[0] if original else key).split(":")[0]

    def review(msg):
        h.update(c, key, "review", msg)

    open_card(p, src, url)
    title = h.text(p, "h1")
    if not title or e.norm(title) != e.norm(row["title"]):
        return review("Название не совпадает")
    if confirmed(p, src):
        return h.update(c, key, "existing", "Площадка показывает прежний отклик")
    _, company, desc, head = details(p, src)
    if original:
        from originals import matches

        if not matches(row, title, company, desc):
            return review("Текст вакансии изменился")
    if not company or e.norm(company) != e.norm(row["company"]):
        return review("Проверь работодателя")
    if re.search(
        r"в архиве|вакансия закрыта|вакансия снята|неактуальна",
        p.locator("body").inner_text(),
        re.I,
    ):
        return review("Вакансия закрыта")
    if re.search(
        r"\b(?:senior|middle|lead|миддл|сеньор|лид|старший|1[сc]|дежурств\w*|круглосуточн\w*|сменн\w*)\b|(?:от|минимум)\s*[2-9]\s*(?:лет|год)|законченное высшее|при[её]м звонков|телефонн\w+ поддержк|офис.*разъезд",
        head + " " + desc,
        re.I,
    ):
        return review("Проверь условия и требования")
    remote = bool(re.search(r"удал[её]н|remote", head, re.I))
    geo = "1" if re.search(r"\bмосква\b", head, re.I) else "0"
    if geo == "0" and not remote:
        return review("Не подтверждён регион")
    v = dict(
        name=title,
        description=desc,
        employer=dict(name=company),
        area=dict(id=geo),
        work_format=[dict(id="REMOTE")] if remote else [],
    )
    pay = re.search(
        r"до\s+([\d \u00a0\u202f]+)\s*₽", head.split("Похожие специалисты")[0]
    )
    if pay and int("".join(pay[1].split()) or 0) < cfg["minimum"]:
        return review("Указанный максимум ниже порога")
    why = e.reason(v, cfg)
    if why:
        return review(why)
    if src == "geek" and p.get_by_text(re.compile("Загрузка формы отклика")).count():
        p.get_by_text(re.compile("Загрузка формы отклика")).first.wait_for(
            state="hidden", timeout=7000
        )
    box = p.locator(FORM[src]).locator(
        "textarea:visible, [contenteditable=true]:visible"
    )
    if not box.count():
        # Only a same-document anchor can be opened before reserving an attempt.
        link = p.get_by_role("link", name="Откликнуться", exact=True).and_(
            p.locator('a[href^="#"]')
        )
        if link.count() == 1 and link.get_attribute("href") in (
            "#response",
            "#vacancy-response",
            "#scroll2respondbox",
        ):
            link.click()
        try:
            box.first.wait_for(timeout=2500)
        except BrowserTimeout:
            pass
    gate(p, src)
    if confirmed(p, src):
        return h.update(c, key, "existing", "Уже есть отклик")
    if box.count() != 1:
        return review("Нет простой формы с письмом. Открой вакансию вручную")
    form = box.locator(
        'xpath=ancestor::*[self::form or @id="respond" or @id="response" or @id="vacancy-response" or @role="dialog" or contains(concat(" ",normalize-space(@class)," ")," response-form ") or contains(concat(" ",normalize-space(@class)," ")," vacancy-response-form ")][1]'
    )
    if form.count() != 1:
        return review("Не удалось сверить форму")
    if not same(urljoin(p.url, form.get_attribute("action") or ""), src):
        return review("Внешняя форма")
    if form.locator(
        'input:visible:not([type="submit"]):not([type="button"]),select:visible,[role=combobox]:visible,[data-question],[required]:not(textarea),input[type=file][required]'
    ).count():
        return review("Есть дополнительные поля или вопросы")
    send = form.get_by_role("button", name=SEND)
    if (
        send.count() != 1
        or send.get_attribute("formaction")
        or send.get_attribute("form")
    ):
        return review("Не удалось сверить кнопку отправки")
    skills = ", ".join(
        k for k in e.parts(cfg["skills"]) if k.lower() in (title + " " + desc).lower()
    )
    letter = cfg["letter"].replace("{title}", title).replace("{skills}", skills)
    if not skills or not letter.strip():
        return review("Проверь письмо и навыки")
    box.fill(letter)
    if not send.is_enabled():
        return review("Кнопка отправки недоступна")
    gate(p, src)
    if p.url.split("#")[0].rstrip("/") != url.rstrip("/"):
        return review("Изменился адрес формы")
    if not e.reserve(c, key, cfg, letter, "review", original[0] if original else None):
        return
    send.click()
    try:
        p.get_by_text(DONE).first.wait_for(timeout=6500)
    except BrowserTimeout:
        pass
    open_card(p, src, url)
    try:
        p.locator(
            "article.vacancy-show, #response, #vacancy-response"
            if src == "habr"
            else "#respond, article.vacancy"
        ).get_by_text(DONE).first.wait_for(timeout=4500)
    except BrowserTimeout:
        pass
    if not confirmed(p, src):
        raise h.Halt(
            "Нет подтверждения после повторного открытия. Сверь историю, повтор отключён"
        )
    h.update(c, key, "sent", "Подтверждение на странице вакансии • " + url)
    e.log(
        c,
        key.split(":")[0],
        "Подтверждён отклик • " + e.names[src] + " • " + company + " • " + title,
    )


def process(c, src, ids, cfg):
    if not cfg["active"] or not cfg["auto"]:
        return
    if not linked(src):
        return e.log(c, src, "Только поиск. Войди через «Настройки»")
    if c.execute(
        "select 1 from jobs where status='uncertain' and id like ?", (src + ":%",)
    ).fetchone():
        return e.log(c, src, "Проверь неподтверждённую попытку в истории")
    rows = [
        r
        for key in dict.fromkeys(ids)
        if (
            r := c.execute(
                "select * from jobs where id=? and status='review' and proof='' and not exists(select 1 from attempts where id=jobs.id)",
                (key,),
            ).fetchone()
        )
    ]
    if not rows:
        return e.log(c, src, "Нет новых карточек для отправки")
    if e.count(c) >= cfg["limit"] or not h.current(c, cfg):
        return
    with h.browser(src) as p:
        for i, row in enumerate(rows, 1):
            if not h.current(c, cfg) or e.count(c) >= cfg["limit"]:
                break
            e.log(c, src, f"Проверяю форму {i} из {len(rows)} • " + row["company"])
            application(c, p, row, cfg)
            if e.stop.wait(2):
                break
    e.log(c, src, "Проверка форм завершена")
