import threading
import unittest, json, tempfile, os
from unittest.mock import patch
from pathlib import Path
import hh_browser as h
import engine as e
from playwright.sync_api import sync_playwright


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            executable_path=os.getenv("CHROME_BIN")
            or h.shutil.which("google-chrome-stable")
            or h.shutil.which("chromium")
            or h.shutil.which("chromium-browser"),
            headless=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(e.j, "ROOT", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        e.init()
        self.c = e.db()
        self.addCleanup(self.c.close)
        self.cfg = e.defaults | dict(
            words="Support",
            resume="",
            active=True,
            auto=True,
            skills="Linux, Windows",
            letter="Умею {skills}",
            limit=1,
        )
        self.c.execute("update settings set config=?", (json.dumps(self.cfg),))
        self.c.commit()
        context = self.browser.new_context()
        self.addCleanup(context.close)
        self.page = context.new_page()
        h.cancel_requested.clear()
        h.finish_requested.clear()
        self.addCleanup(h.cancel_requested.clear)
        self.addCleanup(h.finish_requested.clear)
        self.addCleanup(h._state, "idle", "", False)
        self.timer = threading.Timer(18, h.cancel_requested.set)
        self.timer.start()
        self.addCleanup(self.timer.cancel)
        self.sent = []
        self.existing = False
        self.confirm = True
        self.extra = ""
        self.requests = []
        self.choice = "<label><input type=radio checked><span>Вариант HH</span></label>"
        self.page.route("**/*", self.route)

    def route(self, r):
        url = r.request.url
        self.requests.append(url)
        if "/account/login" in url:
            html = "<h1>HH</h1>"
        elif "/search/" in url:
            html = '<a data-qa="serp-item__title" href="/vacancy/31">IT Support</a>'
        elif "/vacancy/31" in url:
            html = (
                '<a data-qa="vacancy-response-link-top" href="/applicant/vacancy_response?vacancyId=31&amp;employerId=472">Откликнуться</a><h1>IT Support L2</h1><div data-qa="vacancy-company-name">Acme</div>Москва<div data-qa="vacancy-description">Поддержка рабочих станций Windows, управление доступом сотрудников и настройка принтеров</div>'
                + (
                    "<p>Вы откликнулись</p>"
                    if self.existing or (self.sent and self.confirm)
                    else ""
                )
            )
        elif "vacancy_response" in url:
            html = (
                "<h1>IT Support L2</h1>"
                + self.choice
                + self.extra
                + "<textarea name=\"letter\"></textarea><button onclick=\"fetch('/done',{method:'POST',body:document.querySelector('textarea').value}).then(()=>this.innerText='Отклик отправлен')\">Откликнуться</button>"
            )
        elif "/done" in url:
            self.sent.append(r.request.post_data)
            html = "ok"
        else:
            return r.abort()
        r.fulfill(body="<meta charset=utf-8>" + html, content_type="text/html")

    def cycle(self):
        with patch.object(e.stop, "wait", return_value=False):
            h.run(self.c, self.cfg, self.page)

    def status(self):
        return self.c.execute("select status from jobs").fetchone()[0]

    def test_confirm(self):
        self.cycle()
        self.assertEqual(self.status(), "sent")
        self.cycle()
        self.assertEqual(self.sent, ["Умею Windows"])

    def test_old(self):
        self.existing = True
        self.cycle()
        self.assertEqual(self.status(), "existing")
        self.assertFalse(self.sent)

    def test_form(self):
        self.extra = "<input required>"
        self.cycle()
        self.assertEqual(self.status(), "review")
        self.assertFalse(self.sent)

    def test_unknown(self):
        self.confirm = False
        with self.assertRaises(h.Halt):
            self.cycle()
        self.assertEqual(self.status(), "uncertain")
        self.cycle()
        self.assertEqual(len(self.sent), 1)

    def test_pay(self):
        self.assertEqual(h.salary("от 60 000 до 95 000 ₽ на руки")["to"], 95000)

    def test_login_redirect_failure_keeps_browser(self):
        from playwright.sync_api import Error

        ctx = self.page.context
        ctx.route("**/*", self.route)
        self.page.goto(h.BASE + "/account/login")
        events = []

        def control():
            events.append(h.status()["message"])
            self.assertFalse(self.page.is_closed())
            h.finish_requested.set()

        original = self.page.wait_for_timeout

        def polling(ms):
            if not events:
                control()
            else:
                original(ms)

        with (
            patch.object(self.page, "goto", side_effect=Error("net::ERR_ABORTED")),
            patch.object(self.page, "wait_for_timeout", side_effect=polling),
        ):
            phase, msg = h.interact(self.page)
        self.assertEqual(phase, "ok")
        self.assertIn("ERR_ABORTED", events[0])
        self.assertTrue(h.linked())

    def test_login_no_timer_or_early_success(self):
        calls = []

        def step(ms):
            self.assertFalse(self.page.is_closed())
            calls.append(1)
            if len(calls) == 1050:
                h.cancel_requested.set()

        self.addCleanup(h.cancel_requested.clear)
        with patch.object(self.page, "wait_for_timeout", side_effect=step):
            phase, msg = h.interact(self.page)
        self.assertEqual(phase, "cancelled")
        self.assertFalse(h.linked())

    def test_login_survives_closed_first_tab(self):
        ctx = self.page.context
        ctx.route("**/*", self.route)
        other = ctx.new_page()
        other.goto(h.LOGIN_URL)

        def switch(ms):
            self.page.close()
            h.finish_requested.set()

        with patch.object(other, "wait_for_timeout", side_effect=switch):
            phase, msg = h.interact(self.page)
        self.assertFalse(other.is_closed())
        self.assertEqual(phase, "ok")

    def test_no_resume_request(self):
        h.finish_requested.set()
        self.assertEqual(h.interact(self.page)[0], "ok")
        self.assertTrue(h.linked())
        self.assertEqual(self.requests, [h.LOGIN_URL])
        self.cycle()
        self.assertTrue(self.sent)
        self.assertFalse(any("resume" in url for url in self.requests))

    def test_ignored_old_name(self):
        self.cfg["resume"] = "Old title"
        self.c.execute("update settings set config=?", (json.dumps(self.cfg),))
        self.c.commit()
        self.cycle()
        self.assertEqual(self.status(), "sent")

    def test_choice_not_automatic(self):
        self.choice = "<input type=radio name=which><input type=radio name=which>"
        self.cycle()
        self.assertFalse(self.sent)
        self.assertEqual(self.status(), "review")

    def test_default_no_selector(self):
        self.choice = ""
        self.cycle()
        self.assertEqual(self.status(), "sent")

    def test_no_credentials_in_diagnostic(self):
        failure = Exception(
            "https://hh.ru/?code=SENSITIVE --user-data-dir=private net::ERR_NAME_NOT_RESOLVED"
        )
        hint = h.error_hint(failure)
        self.assertIn("ERR_NAME_NOT_RESOLVED", hint)
        self.assertNotIn("SENSITIVE", hint)
        self.assertNotIn("private", hint)

    def fixture(self, html, url="https://hh.ru/account/login"):
        self.page.unroute("**/*")
        self.page.route(
            "**/*",
            lambda r: r.fulfill(
                content_type="text/html", body='<meta charset="utf-8">' + html
            ),
        )
        self.page.goto(url)

    def test_city_choice(self):
        self.fixture(
            """<button id=area data-qa=geoSwitcher-button aria-label="Выбор региона,Хабаровск" onclick="document.getElementById('cities').hidden=false">Хабаровск</button>
        <div id=cities hidden><div data-qa=geo-switcher-name>Московская область</div>
        <div data-qa=geo-switcher-name onclick="let el=document.getElementById('area');el.innerText='Москва';el.setAttribute('aria-label','Выбор региона,Москва')">Москва</div></div>""",
            "https://khabarovsk.hh.ru/account/login",
        )
        self.assertTrue(h.wrong_city(self.page))
        self.assertTrue(h.moscow(self.page))
        h.region_guard(self.page)

    def test_wrong_region_no_send(self):
        self.fixture("<button data-qa=geoSwitcher-button>Хабаровск</button>")
        with self.assertRaises(h.Halt):
            h.region_guard(self.page)

    def test_region_focus_preserves_otp(self):
        self.fixture(
            "<button data-qa=geoSwitcher-button>Хабаровск</button><input autocomplete=one-time-code>"
        )
        self.page.locator("input").focus()
        self.assertFalse(h.moscow(self.page))

    def test_office_not_header(self):
        self.fixture(
            "<header>Москва</header><h1>IT Support</h1><p>Хабаровск</p><div data-qa=vacancy-description>Москва</div>"
        )
        self.assertEqual(h.vacancy(self.page)["area"]["id"], "0")

    def it_case(self, site="habr", extra="", done=True):
        import it_boards as it

        host = it.HOST[site]
        code = "1234" if site == "habr" else "a" * 24
        url = (
            f"https://{host}/" + ("vacancies/" if site == "habr" else "vacancy/") + code
        )
        key = site + ":" + code
        self.c.execute(
            "insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                "Test",
                "IT Support",
                url,
                "support",
                2,
                "",
                "review",
                e.now(),
                e.now(),
                "",
                "",
                "test|itsupport",
            ),
        )
        self.c.commit()
        desc = "Техническая поддержка Windows, управление правами пользователей и групп, настройка рабочих станций"

        def serve(r):
            if r.request.url.endswith("/send"):
                self.sent.append(r.request.post_data)
                return r.fulfill(body="ok")
            form = (
                """<form><textarea></textarea>"""
                + extra
                + """<button type=button onclick="fetch('/send',{method:'POST',body:document.querySelector('textarea').value}).then(()=>this.innerText='Отклик отправлен')">Отправить отклик</button></form>"""
            )
            if self.sent and done:
                form = "<strong>Вы уже откликнулись</strong>"
            if site == "habr":
                html = f'<article class=vacancy-show><div class=vacancy-header><h1>IT Support</h1>Москва</div><a class=link-comp href="/companies/test">Test</a><div class=basic-section--appearance-vacancy-description><div class=style-ugc>{desc}</div></div>{form}</article>'
            else:
                html = f'<section class=vacancy-content><article class=vacancy><header><h1>IT Support</h1>Москва<div class=company-name><a href="/company/test">Test</a></div></header></article><div class=description>{desc}</div><div id=respond>{form}</div></section>'
            r.fulfill(body="<meta charset=utf-8>" + html, content_type="text/html")

        self.page.route(f"https://{host}/**", serve)
        it.application(
            self.c,
            self.page,
            self.c.execute("select * from jobs where id=?", (key,)).fetchone(),
            self.cfg,
        )

    def test_habr_confirmed(self):
        self.it_case()
        self.assertEqual(self.status(), "sent")
        self.assertEqual(self.sent, ["Умею Windows"])

    def test_geek_confirmed(self):
        self.it_case("geek")
        self.assertEqual(self.status(), "sent")
        self.assertEqual(self.sent, ["Умею Windows"])

    def test_habr_extra_question(self):
        self.it_case(extra="<input required>")
        self.assertEqual(self.status(), "review")
        self.assertEqual(e.count(self.c), 0)

    def test_geek_uncertain(self):
        with self.assertRaises(h.Halt):
            self.it_case("geek", done=False)
        self.assertEqual(self.status(), "uncertain")
        self.assertEqual(e.count(self.c), 1)

    def test_it_paused_does_not_send(self):
        self.c.execute(
            "update settings set config=?", (json.dumps(self.cfg | dict(active=False)),)
        )
        self.it_case()
        self.assertFalse(self.sent)

    def test_it_crosspost(self):
        self.c.execute(
            "insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "hh:2323",
                "Test",
                "IT Support",
                "https://hh.ru/vacancy/2323",
                "support",
                2,
                "",
                "existing",
                e.now(),
                e.now(),
                "",
                "",
                "test|itsupportHH",
            ),
        )
        self.it_case()
        self.assertFalse(self.sent)

    def yj_setup(self, name="Acme", direct=False):
        import youngjunior as y
        from datetime import datetime, timezone

        data = {
            "@type": "JobPosting",
            "identifier": {"value": "33"},
            "title": "IT Support L2",
            "directApply": direct,
            "hiringOrganization": {"name": name},
            "datePosted": datetime.now(timezone.utc).isoformat(),
            "jobLocation": {"address": {"addressLocality": "Москва"}},
            "description": "Windows и Linux",
        }
        path = "/devops/jobs/33"
        doc = (
            '<script type="application/ld+json">'
            + json.dumps(data)
            + "</script><main><button onclick=\"location.href='https://hh.ru/vacancy/31?tracking=on'\">Откликнуться</button></main>"
        )
        self.page.route(
            y.BASE + "/**",
            lambda r: r.fulfill(
                body="<meta charset=utf-8>" + doc, content_type="text/html"
            ),
        )
        e.s.store(self.c, y.candidate(data, path, self.cfg), 7)
        (e.j.ROOT / "hh-session").touch()
        (e.j.ROOT / "yj-session").touch()
        return self.c.execute("select * from jobs where id='yj:33'").fetchone()

    def test_yj_to_hh(self):
        import youngjunior as y

        row = self.yj_setup()
        target = y.resolve(self.page, row)
        self.assertEqual(target, ("hh:31", "https://hh.ru/vacancy/31"))
        y.deliver(self.c, self.page, row, target, self.cfg)
        self.assertEqual(self.status(), "sent")
        self.assertEqual(e.count(self.c), 1)
        self.assertEqual(self.sent, ["Умею Windows"])
        self.assertEqual(
            tuple(self.c.execute("select * from yj_attempts").fetchone()),
            ("yj:33", "hh:31"),
        )

    def test_yj_never_click_direct_submit(self):
        import youngjunior as y

        row = self.yj_setup(direct=True)
        self.assertIsNone(y.resolve(self.page, row))
        self.assertEqual(e.count(self.c), 0)

    def test_yj_wrong_company(self):
        import youngjunior as y

        row = self.yj_setup(name="Other")
        y.deliver(self.c, self.page, row, y.resolve(self.page, row), self.cfg)
        self.assertEqual(self.status(), "review")
        self.assertFalse(self.sent)

    def test_yj_disabled_destination(self):
        import youngjunior as y

        row = self.yj_setup()
        cfg = self.cfg | dict(sources=["yj", "geek"])
        self.c.execute("update settings set config=?", (json.dumps(cfg),))
        self.c.commit()
        y.deliver(self.c, self.page, row, ("hh:31", "https://hh.ru/vacancy/31"), cfg)
        self.assertFalse(self.requests)
        self.assertFalse(self.sent)
