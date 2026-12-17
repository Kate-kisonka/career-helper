"""Local, visible Chromium. Never exports the browser profile."""

import os, re, threading, shutil
from urllib.parse import urlencode, urlsplit, urljoin, parse_qs
from contextlib import contextmanager, closing, suppress
from concurrent.futures import ThreadPoolExecutor
from playwright.sync_api import (
    sync_playwright,
    TimeoutError as BrowserTimeout,
)
import engine as e

lock = threading.Lock()
locks = {
    "hh": lock,
    "habr": threading.Lock(),
    "geek": threading.Lock(),
}
BASE = "https://hh.ru"
APPLIED = re.compile(
    r"^(Вы откликнулись|Вы уже откликались|Отклик отправлен|Вы уже откликнулись|Вы откликались|Вы отправили отклик)(?:[.! ]|$)",
    re.I,
)
WALL = re.compile(
    r"VPN мешает работе сайта|введите код с картинки|подтвердите, что вы|доступ ограничен|слишком много запросов|проверка безопасности|достигнут лимит",
    re.I,
)


def profile():
    return e.j.ROOT / "hh-profile"


def linked():
    return (e.j.ROOT / "hh-session").is_file() or (e.j.ROOT / "hh-connected").is_file()


@contextmanager
def browser(site="hh"):
    with locks[site]:
        if getattr(_local, "site", None) != site:
            raise RuntimeError("Окно вызвано вне потока площадки")
        ctx = getattr(_local, "ctx", None)
        if ctx is not None:
            try:
                page = _local.page
                if page.is_closed():
                    page = ctx.pages[-1]
                page.wait_for_timeout(1)
            except Exception:
                close_session()
            else:
                _local.page = page
                yield page
                return
        pw = sync_playwright().start()
        _local.driver = pw
        try:
            ctx = launch(pw, site)
            _local.ctx = ctx
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(6000)
            _local.page = page
        except Exception:
            close_session()
            raise
        yield page


def launch(pw, site):
    path = (
        os.getenv("CHROME_BIN")
        or shutil.which("google-chrome-stable")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    ctx = pw.chromium.launch_persistent_context(
        str((profile() if site == "hh" else e.j.ROOT / (site + "-profile")).resolve()),
        executable_path=path,
        headless=False,
        chromium_sandbox=True,
        locale="ru-RU",
        accept_downloads=False,
    )
    return ctx


# Playwright objects never cross thread boundaries. Retain session-only cookies
# in Chromium itself, without reading, exporting or logging them.
_pools = {site: ThreadPoolExecutor(1, thread_name_prefix=site) for site in locks}
_local = threading.local()
_attention = {}


def submit(site, fn, *args):
    def task():
        _local.site = site
        return fn(*args)

    return _pools[site].submit(task)


def close_session():
    for key, method in (("ctx", "close"), ("driver", "stop")):
        obj = getattr(_local, key, None)
        if obj is not None:
            with suppress(Exception):
                getattr(obj, method)()
            setattr(_local, key, None)
    _local.page = None


def shutdown():
    cancel_requested.set()
    e.stop.set()
    for site in locks:
        submit(site, close_session)
    for pool in _pools.values():
        pool.shutdown(wait=True)


def blocked(site):
    with control:
        return _attention.get(site, "")


def require_login(site, msg):
    with control:
        if msg:
            _attention[site] = msg
        else:
            _attention.pop(site, None)


class Halt(Exception):
    pass


class AuthNeeded(Halt):
    pass


def check(p):
    u = urlsplit(p.url)
    if u.scheme != "https" or not (
        u.hostname == "hh.ru" or (u.hostname or "").endswith(".hh.ru")
    ):
        raise Halt("Переход за пределы HH. Проверьте страницу")
    if (
        WALL.search(p.locator("body").inner_text())
        or p.locator('iframe[src*="captcha"]:visible').count()
    ):
        raise AuthNeeded(
            "HH запросил проверку или ограничил доступ. Откройте вход заново"
        )
    if (
        "/login" in u.path
        or p.locator('[data-qa="login-input-username"]:visible').count()
    ):
        raise AuthNeeded("Нужен вход в HH")


def visit(p, url):
    r = p.goto(url, wait_until="domcontentloaded", timeout=35000)
    if not r or r.status >= 400:
        raise Halt("HH не открыл страницу • " + str(r.status if r else "нет ответа"))
    check(p)


REGION_BUTTON = 'button[data-qa="geoSwitcher-button"]:visible,button[aria-label^="Выбор региона"]:visible'


def hh_url(url):
    u = urlsplit(url)
    return u.scheme == "https" and (
        u.hostname == "hh.ru" or (u.hostname or "").endswith(".hh.ru")
    )


def region(p):
    if not hh_url(p.url):
        return ""
    button = p.locator(REGION_BUTTON).first
    if not button.count():
        return ""
    label = button.get_attribute("aria-label") or ""
    name = label.split(",", 1)[1] if "," in label else button.inner_text()
    return " ".join(name.split())[:60]


def moscow(p):
    """Use the public city chooser. Never change residence on a resume."""
    if not hh_url(p.url):
        return False
    try:
        button = p.locator(REGION_BUTTON).first
        city = region(p)
        if not city or city.casefold() == "москва":
            return city == "Москва"
        if p.locator(
            'input[autocomplete="one-time-code"]:visible, input[type="password"]:focus'
        ).count():
            return False
        prompt = p.get_by_role("button", name="Нет, другой", exact=True)
        if (
            prompt.count() == 1
            and prompt.is_visible()
            and p.get_by_text(re.compile(r"Ваш\s+регион\s*[—-]")).first.is_visible()
        ):
            prompt.click(timeout=1700)
        elif button.get_attribute("aria-expanded") != "true":
            button.click(timeout=1700)
        option = p.locator('[data-qa="geo-switcher-name"]:visible').filter(
            has_text=re.compile(r"^\s*Москва\s*$")
        )
        option.first.wait_for(timeout=3000)
        if option.count() != 1:
            return False
        option.first.click(timeout=2000)
        p.locator(
            'button[aria-label^="Выбор региона"][aria-label$="Москва"]:visible, button[data-qa="geoSwitcher-button"]:visible'
        ).filter(has_text=re.compile("^\\s*Москва\\s*$")).first.wait_for(timeout=3500)
        return region(p) == "Москва"
    except Exception:
        return False


def wrong_city(p):
    if not hh_url(p.url):
        return False
    city = region(p)
    return bool(city and city.casefold() != "москва") or (
        not city and urlsplit(p.url).hostname in ("khabarovsk.hh.ru", "habarovsk.hh.ru")
    )


def region_guard(p):
    if wrong_city(p):
        raise Halt(
            "В шапке HH другой город. Откройте вход и выберите Москву через «Выбор региона». Город проживания менять не нужно."
        )


# The HTTP threads exchange signals only. All Playwright calls stay on the
# single thread that owns this persistent browser context.
control = threading.RLock()
login_state = dict(site="hh", busy=False, phase="idle", message="")
finish_requested = threading.Event()
cancel_requested = threading.Event()
LOGIN_URL = BASE + "/account/login"


def status():
    with control:
        return dict(login_state)


def _state(phase, message, busy=True):
    with control:
        login_state.update(phase=phase, message=message, busy=busy)


def start_login():
    with control:
        if login_state["busy"] or lock.locked():
            return False
        login_state["site"] = "hh"
        finish_requested.clear()
        cancel_requested.clear()
        _state("starting", "Открываю отдельное окно HH…")
        submit("hh", login)
        return True


def signal_login(action):
    with control:
        if not login_state["busy"]:
            return False
        if action == "cancel":
            cancel_requested.set()
        elif action == "finish" and login_state["phase"] not in (
            "starting",
            "checking",
        ):
            finish_requested.set()
        else:
            return False
        return True


def error_hint(exc):
    # Browser exceptions may contain account URLs, local paths and command
    # lines. Expose only mapped categories or a Chromium network error code.
    msg = str(exc).lower()
    if (
        "processsingleton" in msg
        or "singletonlock" in msg
        or "profile appears to be in use" in msg
    ):
        return "Профиль HH занят. Закройте другое окно этого профиля и повторите вход."
    if any(
        x in msg
        for x in (
            "missing x server",
            "cannot open display",
            "failed to connect to wayland",
            "no display",
            "failed to initialize ozone",
            "could not connect to display",
        )
    ):
        return "Служба не видит рабочий стол Fedora. Запустите обновление из терминала графической сессии."
    if (
        "no usable sandbox" in msg
        or "namespace sandbox" in msg
        or "sandbox_linux" in msg
    ):
        return "Сбой защитной изоляции Chromium. Проверьте штатную установку браузера."
    if (
        "executable doesn't exist" in msg
        or "executable doesn't" in msg
        or "executable not found" in msg
    ):
        return "Не найден Chromium. Установите браузер из каталога проекта командой .venv/bin/python -m playwright install chromium."
    if "permission denied" in msg:
        return (
            "Нет доступа к профилю или браузеру. Проверьте права пользователя службы."
        )
    if "no space left" in msg:
        return "Не хватает места на диске для профиля HH."
    net = re.search(r"net::(err_[a-z0-9_]+)", msg)
    if net:
        return (
            "Ошибка сети "
            + net[1].upper()
            + ". Проверьте подключение и обновите страницу HH."
        )
    if isinstance(exc, BrowserTimeout):
        return "HH долго загружается. Дождитесь загрузки или обновите страницу."
    if "targetclosed" in type(exc).__name__.lower() or "has been closed" in msg:
        return "Окно Chromium закрылось или процесс завершился."
    return "Ошибка Chromium (" + type(exc).__name__ + ")."


def interact(p):
    ctx = p.context
    _state("starting", "Открываю HH. Проверяю регион поиска…")
    try:
        p.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=12000)
        if wrong_city(p) and not p.locator("input:focus").count():
            moscow(p)
        if wrong_city(p):
            _state(
                "waiting",
                "HH показывает другой город. Нажмите город в шапке сайта и выберите Москву. Затем войдите.",
            )
        else:
            _state(
                "waiting",
                "Войдите в HH, оставьте окно открытым и нажмите «Я вошла» в панели.",
            )
    except Exception as exc:
        _state(
            "waiting",
            error_hint(exc) + " Окно оставлено для входа. Можно открыть hh.ru вручную.",
        )
    while not cancel_requested.is_set():
        tabs = [t for t in ctx.pages if not t.is_closed()]
        if not tabs:
            return (
                "closed",
                "Все вкладки закрыты до подтверждения входа. Откройте вход заново.",
            )
        if finish_requested.is_set():
            finish_requested.clear()
            _state("checking", "Сохраняю профиль браузера…")
            # Confirmation belongs to the user. Never fetch the resume list.
            # Authentication is enforced by HH when a response form opens.
            try:
                if not any(hh_url(t.url) for t in tabs):
                    _state(
                        "waiting", "Вернитесь на hh.ru после входа и нажмите «Я вошла»."
                    )
                    continue
                if cancel_requested.is_set():
                    break
                (e.j.ROOT / "hh-session").write_text("confirmed", encoding="utf-8")
                return "ok", "Профиль браузера сохранён. Проверка резюме отключена."
            except OSError as exc:
                _state("waiting", error_hint(exc))
        try:
            tabs[-1].wait_for_timeout(300)
        except Exception:
            if not ctx.pages:
                return "closed", "Окно HH закрылось до подтверждения входа."
            if tabs[-1].is_closed():
                continue
            raise
    return "cancelled", "Вход отменён. Сохранённый профиль не удалён."


def login():
    phase = "error"
    result = "Не удалось начать вход."
    try:
        with browser() as p:
            if blocked("hh") and hh_url(p.url):
                p.bring_to_front()
            phase, result = interact(p)
            if phase == "ok":
                require_login("hh", "")
            elif phase == "cancelled":
                close_session()
    except Exception as exc:
        if phase != "ok":
            result = "Вход не завершён. " + error_hint(exc)
    finally:
        _state(phase, result, False)
        with closing(e.db()) as c:
            e.log(c, "hh", result)


def text(p, selector):
    loc = p.locator(selector).first
    return loc.inner_text().strip() if loc.count() else ""


def salary(raw):
    raw = re.sub(r"[\s\xa0\u202f]", "", raw.lower())
    if not re.search("₽|руб", raw):
        return {}
    nums = [int(n) for n in re.findall(r"\d{4,8}", raw)]
    if not nums:
        return {}
    hi = nums[-1] if len(nums) > 1 or "от" not in raw else None
    return {
        "currency": "RUR",
        "to": hi,
        "gross": False if "наруки" in raw else True if "довычета" in raw else None,
    }


def vacancy(p):
    title = text(p, '[data-qa="vacancy-title"],h1')
    co = text(
        p,
        '[data-qa="vacancy-company-name"],[data-qa="bloko-header-2"] a[href*="/employer/"],a[data-qa="vacancy-company-name"]',
    )
    desc = text(p, '[data-qa="vacancy-description"]')
    top = p.locator("body").inner_text().split("Похожие вакансии")[0]
    archived = "Вакансия в архиве" in top
    top = top.partition(title)[2][:1900] if title else ""
    top = top.partition(desc[:45])[0] if desc else top
    place = text(
        p,
        '[data-qa="vacancy-view-raw-address"],[data-qa="vacancy-view-location"],[data-qa="vacancy-view-location-address"]',
    )
    remote = bool(
        re.search("формат работы.{0,25}удал[её]н|можно удал[её]н", top, re.I | re.S)
    )
    return dict(
        name=title,
        employer={"name": co},
        description=desc,
        archived=archived,
        area={
            "id": "1"
            if re.search(
                r"^(?:г\.?\s*)?Москва(?:$|[, ·\n])", (place or top).strip(), re.M | re.I
            )
            else "0"
        },
        work_format=[{"id": "REMOTE"}] if remote else [],
        salary=salary(
            text(
                p,
                '[data-qa="vacancy-salary"],[data-qa="vacancy-salary-compensation-type-net"],[data-qa="vacancy-salary-compensation-type-gross"]',
            )
        ),
        experience={
            "id": "between3And6"
            if re.search("опыт работы.{0,20}(?:3[ –—-]+6|более 6)", top, re.I | re.S)
            else ""
        },
    )


def update(c, key, status, proof):
    c.execute(
        "update jobs set status=?,proof=?,updated=? where id=?",
        (status, proof, e.now(), key),
    )
    c.commit()


def current(c, cfg):
    return cfg["active"] and e.config(c) == cfg and not e.stop.is_set()


def applied(p):
    return p.get_by_text(APPLIED).first.is_visible()


def respond(c, p, key, v, cfg, original=None):
    region_guard(p)
    num = (original or key).split(":")[1]
    url = BASE + "/vacancy/" + num
    if applied(p):
        update(c, key, "existing", "HH показывает прежний отклик")
        return
    anchor = p.locator('a[data-qa="vacancy-response-link-top"][href]').first
    if not anchor.count():
        return update(c, key, "review", "Ссылка отклика недоступна")
    dest = urljoin(p.url, anchor.get_attribute("href"))
    u = urlsplit(dest)
    if (
        u.scheme != "https"
        or u.hostname not in ("hh.ru", urlsplit(p.url).hostname)
        or u.path != "/applicant/vacancy_response"
        or parse_qs(u.query).get("vacancyId") != [num]
    ):
        return update(c, key, "review", "Внешняя или неизвестная форма")
    visit(p, dest)
    if p.get_by_role("button", name=re.compile(r"^Войти\s+с\s+паролем$", re.I)).count():
        raise AuthNeeded("Войдите в HH через настройки агента")
    region_guard(p)
    if applied(p):
        update(c, key, "existing", "Отклик уже был")
        return

    def review(msg):
        update(c, key, "review", msg)

    if (
        parse_qs(urlsplit(p.url).query).get("vacancyId") != [num]
        or not p.get_by_text(v["name"], exact=True).first.is_visible()
    ):
        return review("Не удалось сверить заголовок формы")
    # Leave HH's selection untouched. Never choose the first radio by position.
    choices = p.locator('input[type="radio"]:not(:disabled)')
    if (
        choices.count()
        and p.locator('input[type="radio"]:not(:disabled):checked').count() != 1
    ):
        return review("Форма требует ручного выбора")
    if p.locator(
        'input[required]:not([type=radio]):visible, [data-qa*="question"]:visible, [data-qa*="test-task"]:visible'
    ).count():
        return review("Анкета работодателя")
    skills = ", ".join(
        k
        for k in e.parts(cfg["skills"])
        if k.lower() in (v["name"] + " " + v["description"]).lower()
    )
    letter = cfg["letter"].replace("{title}", v["name"]).replace("{skills}", skills)
    box = p.locator(
        'textarea[data-qa*="letter"]:visible,textarea[name="letter"]:visible'
    )
    if not box.count():
        toggle = p.get_by_text(re.compile("^Добавить сопроводительное письмо$", re.I))
        if toggle.count() == 1:
            toggle.click()
    if box.count() != 1:
        return review("Не найдено поле письма")
    box.fill(letter)
    button = p.get_by_role(
        "button", name=re.compile("^(Откликнуться|Отправить отклик)$")
    )
    if button.count() != 1 or not button.is_enabled():
        return review("Форма требует проверки")
    check(p)
    if not e.reserve(c, key, cfg, letter, "review" if original else "queued", original):
        return
    button.click()
    try:
        p.get_by_text(APPLIED).first.wait_for(timeout=9000)
    except BrowserTimeout:
        pass
    check(p)
    visit(p, url)
    if urlsplit(p.url).path.rstrip("/") != "/vacancy/" + num or not applied(p):
        raise Halt("Отклик не подтверждён на странице вакансии. Отправка остановлена")
    update(c, key, "sent", "HH • подтверждено при повторном открытии " + url)
    e.log(c, key.split(":")[0], "Подтверждён отклик HH " + num)


def run(c, cfg, p):
    ids = {}
    if cfg["auto"] and e.count(c) >= cfg["limit"]:
        return e.log(c, "hh", "Дневной лимит исчерпан")
    for word in e.parts(cfg["words"]):
        for scope in ({"area": 1}, {"work_format": "REMOTE"}):
            if not current(c, cfg):
                return
            visit(
                p,
                BASE
                + "/search/vacancy?"
                + urlencode(
                    dict(
                        text=word,
                        search_field="name",
                        order_by="publication_time",
                        search_period=7,
                        **scope,
                    )
                ),
            )
            if wrong_city(p):
                original = BASE + "/search/vacancy?" + urlsplit(p.url).query
                if moscow(p):
                    visit(p, original)
                region_guard(p)
            cards = p.locator(
                'a[data-qa="serp-item__title"],a[data-qa="vacancy-serp__vacancy-title"]'
            )
            if not cards.count():
                if re.search(
                    r"не найден|ничего не наш|нет подходящих|нет вакансий|ничего не удалось|не нашли|0 вакансий",
                    p.locator("body").inner_text(),
                    re.I,
                ):
                    continue
                e.log(c, "hh", "Не распознана выдача по запросу " + word)
                continue
            for card in cards.all():
                m = re.search(r"/vacancy/(\d+)", card.get_attribute("href") or "")
                if m:
                    ids[m[1]] = None
            if e.stop.wait(1):
                return
    e.log(c, "hh", f"Найдено ссылок: {len(ids)}")
    for ordinal, num in enumerate(ids, 1):
        if ordinal == 1 or ordinal % 5 == 0:
            e.log(c, "hh", f"Проверяю вакансию {ordinal} из {len(ids)}")
        if not current(c, cfg) or (cfg["auto"] and e.count(c) >= cfg["limit"]):
            return
        key = "hh:" + num
        row = c.execute("select status from jobs where id=?", (key,)).fetchone()
        if row and (row[0] != "queued" or not cfg["auto"]):
            continue
        url = BASE + "/vacancy/" + num
        visit(p, url)
        if urlsplit(p.url).path.rstrip("/") != "/vacancy/" + num:
            continue
        v = vacancy(p)
        co = v["employer"]["name"]
        title = v["name"]
        score = e.eligible(v, co, cfg)
        if not score:
            continue
        if row and c.execute("select dedup from jobs where id=?", (key,)).fetchone()[
            0
        ] != e.norm(co) + "|" + e.norm(title):
            update(c, key, "review", "Карточка изменилась")
            continue
        why = e.reason(v, cfg)
        if not row:
            saved = c.execute(
                "insert or ignore into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    co,
                    title,
                    url,
                    *score,
                    "review" if why else "queued",
                    e.now(),
                    e.now(),
                    why,
                    v["description"],
                    e.norm(co) + "|" + e.norm(title),
                ),
            ).rowcount
            c.commit()
            if not saved:
                continue
        if applied(p):
            update(c, key, "existing", "Есть в HH")
        elif why:
            update(c, key, "review", why)
        elif cfg["auto"]:
            respond(c, p, key, v, cfg)
        if e.stop.wait(2):
            return


def cycle(cfg):
    with closing(e.db()) as c:
        try:
            if blocked("hh"):
                raise Halt(blocked("hh"))
            if cfg["auto"] and not linked():
                raise Halt("Откройте вход в HH из настроек")
            if c.execute(
                "select 1 from jobs where status='uncertain' and id like 'hh:%'"
            ).fetchone():
                raise Halt("Есть неподтверждённая попытка. Проверьте историю HH")
            with browser() as p:
                run(c, cfg, p)
            e.log(
                c,
                "hh",
                "Достигнут общий лимит попыток"
                if cfg["auto"] and e.count(c) >= cfg["limit"]
                else "Обход завершён",
            )
        except Exception as exc:
            c.rollback()
            if isinstance(exc, AuthNeeded):
                require_login("hh", str(exc))
            e.log(
                c,
                "hh",
                str(exc)
                if isinstance(exc, Halt)
                else "Остановка браузера • " + error_hint(exc),
            )
