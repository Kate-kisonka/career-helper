import json, os, threading, fcntl
from contextlib import closing
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

os.umask(0o077)
if Path(".env").is_file():
    for line in Path(".env").read_text().splitlines():
        if line.strip() and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
import engine as e
import hh_browser as hh
import it_boards

PORT = 8787


class Handler(BaseHTTPRequestHandler):
    def reply(self, obj):
        html = isinstance(obj, bytes)
        data = obj if html else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header(
            "Content-Type",
            ("text/html" if html else "application/json") + "; charset=utf-8",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(data)

    def valid(self):
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self):
        if not self.valid():
            return self.send_error(403)
        if self.path == "/":
            return self.reply(Path("index.html").read_bytes())
        if self.path != "/state":
            return self.send_error(404)
        with closing(e.db()) as c:

            def rows(q):
                return [dict(x) for x in c.execute(q)]

            self.reply(
                dict(
                    version="0.4.7",
                    config=e.config(c),
                    login=hh.status(),
                    names=e.names,
                    attention={k: hh.blocked(k) for k in hh.locks if hh.blocked(k)},
                    ready=[k for k in e.names if e.ready(k)],
                    today=e.now()[:10],
                    attempts=e.count(c),
                    counts={
                        src: c.execute(
                            "select count(*) from attempts where substr(at,1,10)=? and id like ?",
                            (e.now()[:10], src + ":%"),
                        ).fetchone()[0]
                        for src in e.names
                    },
                    jobs=rows(
                        "select jobs.id,title,company,url,score,notes,status,updated,proof,message,attempts.at as attempted,o.link as original,o.detail as route,o.target as destination from jobs left join attempts using(id) left join originals o on o.origin=jobs.id order by updated desc"
                    ),
                    events=rows("select * from events order by rowid desc limit 80"),
                )
            )

    def do_POST(self):
        if (
            not self.valid()
            or self.headers.get("Origin") != "http://" + self.headers["Host"]
            or self.headers.get("X-Agent") != "1"
        ):
            return self.send_error(403)
        with closing(e.db()) as c:
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size < 32000:
                    raise ValueError
                d = json.loads(self.rfile.read(size))
                cfg = e.config(c)
                if self.path in ("/login", "/login/finish", "/login/cancel"):
                    with hh.control:
                        if self.path == "/login":
                            site = d.get("site", "hh")
                            if e.config(c)["active"] or not (
                                hh.start_login()
                                if site == "hh"
                                else it_boards.start_login(site)
                            ):
                                return self.reply(
                                    {
                                        "error": "Поставьте кампанию на паузу и дождитесь закрытия рабочего окна площадки."
                                    }
                                )
                        elif not hh.signal_login(self.path.split("/")[-1]):
                            return self.reply({"error": "Проверьте окно входа."})
                    return self.reply({})
                if self.path == "/resolve":
                    if cfg["active"]:
                        return self.reply(
                            {"error": "Сначала поставьте кампанию на паузу"}
                        )
                    c.execute(
                        "update jobs set status='review',proof='Сверено вручную. Повтор отключён' where status='uncertain' and id=?",
                        (d["id"],),
                    )
                    c.commit()
                    return self.reply({})
                if self.path == "/skip":
                    c.execute(
                        "update jobs set status='skipped',updated=? where id=? and status in ('queued','review')",
                        (e.now(), d["id"]),
                    )
                    c.commit()
                    return self.reply({})
                if self.path == "/send-start":
                    if cfg["active"]:
                        return self.reply(
                            {"error": "Сначала поставь кампанию на паузу"}
                        )
                    d = cfg | dict(auto=True, active=True)
                if self.path in ("/save", "/send-start"):
                    if (
                        not isinstance(d, dict)
                        or set(d) != set(cfg)
                        or any(type(d[k]) != type(e.defaults[k]) for k in d)
                    ):
                        raise ValueError
                    if (
                        not 1 <= d["minutes"] <= 1440
                        or not 1 <= d["limit"] <= 10000
                        or d["minimum"] < 0
                        or not d["sources"]
                        or not set(d["sources"]) <= set(e.names)
                        or not e.parts(d["words"])
                    ):
                        raise ValueError
                    if d["auto"] and (
                        not e.parts(d["skills"])
                        or not d["letter"].strip()
                        or not any(
                            e.ready(k)
                            for k in set(d["sources"]) & {"hh", "sj", "habr", "geek"}
                        )
                    ):
                        return self.reply(
                            {"error": "Нужны навыки, письмо и подключение площадки"}
                        )
                    d["active"] = cfg["active"] or self.path == "/send-start"
                    cfg = d
                elif self.path in ("/start", "/pause"):
                    cfg["active"] = self.path == "/start"
                else:
                    return self.send_error(404)
                with hh.control:
                    if cfg["active"] and hh.status()["busy"]:
                        return self.reply(
                            {
                                "error": "Сначала завершите вход на площадку или нажмите «Отменить вход»."
                            }
                        )
                    e.stop.set()
                    c.execute("update settings set config=?", (json.dumps(cfg),))
                    c.commit()
                    e.wake.set()
                self.reply({})
            except (ValueError, TypeError, KeyError):
                self.send_error(400)


if __name__ == "__main__":
    first_habr = e.init()
    lock = open(e.j.ROOT / "service.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=e.worker, daemon=True).start()
    if first_habr:
        with closing(e.db()) as c:
            cfg = e.config(c)
            if not cfg["active"]:
                threading.Thread(target=e.scan, args=("habr", cfg), daemon=True).start()
    import signal

    def finish(*args):
        raise SystemExit

    signal.signal(signal.SIGTERM, finish)
    try:
        server.serve_forever()
    finally:
        hh.shutdown()
        server.server_close()
