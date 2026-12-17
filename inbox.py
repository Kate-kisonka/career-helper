import imaplib, os, email, re, html
from email.policy import default
from urllib.parse import urlsplit
from job_agent import now

PATTERNS = {
    "linkedin.com": r"/jobs/view/(?:[^/?]*-)?(\d+)",
    "rabota.ru": r"/vacancy/(\d+)",
    "getmatch.ru": r"/vacancies/(\d+)",
    "career.habr.com": r"/vacancies/(\d+)",
    "hh.ru": r"/vacancy/(\d+)",
    "superjob.ru": r"/vakansii/[^/?]+-(\d+)\.html",
}


def links(body):
    for url in re.findall(r'https://[^\s<>"\']+', html.unescape(body)):
        u = urlsplit(url)
        for domain, pattern in PATTERNS.items():
            match = re.fullmatch(pattern + "/?", u.path)
            if match and (
                u.hostname == domain or (u.hostname or "").endswith("." + domain)
            ):
                yield domain, match[1], "https://" + u.hostname + u.path


def collect(c):
    if not os.getenv("MAIL_HOST"):
        return "IMAP не настроен"
    n = 0
    with imaplib.IMAP4_SSL(os.environ["MAIL_HOST"], timeout=15) as a:
        a.login(os.environ["MAIL_USER"], os.environ["MAIL_PASSWORD"])
        if a.select(os.getenv("MAIL_FOLDER") or "Jobs", readonly=True)[0] != "OK":
            return "Папка недоступна"
        for uid in a.uid("search", None, "ALL")[1][0].split()[-100:]:
            if c.execute("select 1 from seen where uid=?", (uid,)).fetchone():
                continue
            raw = a.uid("fetch", uid, "(BODY.PEEK[]<0.1000000>)")[1][0][1]
            m = email.message_from_bytes(raw, policy=default)
            for part in m.walk():
                if part.get_content_type() not in ("text/html", "text/plain"):
                    continue
                for site, num, url in links(part.get_content()):
                    key = "mail:" + site + ":" + num
                    if c.execute("select 1 from jobs where url=?", (url,)).fetchone():
                        continue
                    n += c.execute(
                        "insert or ignore into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            key,
                            site,
                            str(m["Subject"] or site)[:160],
                            url,
                            "mail",
                            0,
                            "Из рассылки • условия не проверены",
                            "review",
                            now(),
                            now(),
                            "",
                            "",
                            key,
                        ),
                    ).rowcount
            c.execute("insert or ignore into seen values(?)", (uid,))
            c.commit()
    return f"Новых ссылок: {n}"
