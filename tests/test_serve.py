"""Authentication through Tailscale Serve, with no real accounts or network services."""
from email.message import Message
import http.client
from http.server import ThreadingHTTPServer
import json
import sys
from pathlib import Path
import threading
from unittest.mock import patch
import unittest
from test_elves import Base
from elves import config, db, github_app, web

HOST = "studio.test.ts.net"
SITE = "https://" + HOST
HEADERS = {"Host": HOST, "Tailscale-User-Login": "owner@example.org",
           "X-Forwarded-Host": HOST, "X-Forwarded-Proto": "https",
           "X-Forwarded-For": "100.78.1.9"}


class TrustedServe(Base):
    def setUp(self):
        super().setUp()
        self.web = self.cfg["web"]
        self.web.update(public_url=SITE, tailscale_login="owner@example.org",
                        tailscale_ips=["100.78.1.9", "fd7a:115c:a1e0::42"])
        self.cfg["github"]["owner"] = "alice"
        self.cfg["push"].update(owners=["alice"], github_app=True)
        self.cfg["paths"]["db"] = self.tmp + "/demo.db"

    def test_bad_config_rejected(self):
        path = Path(self.tmp)/"test.toml"
        good = '[web]\npublic_url = "https://studio.test.ts.net"\ntailscale_login = "owner"\ntailscale_ips = ["100.78.1.9"]\n'
        path.write_text(good)
        self.assertEqual(config.load(path)["web"]["tailscale_ips"], ["100.78.1.9"])
        for invalid in (good + 'host = "0.0.0.0"\n', good.replace("https:", "http:"),
                        good.replace("100.78.1.9","192.168.0.1"),good.replace("100.78.1.9","100.64.0.0/10"),
                        good.replace("owner",""), good.replace(".ts.net",".example.org")):
            path.write_text(invalid)
            with self.assertRaises(ValueError):
                config.load(path)

    def test_headers_are_bound_to_one_device_and_both_socket_endpoints(self):
        def valid(peer="127.0.0.1", local="127.0.0.1", override=None, duplicate=None):
            headers = Message()
            for k,v in {**HEADERS, **(override or {})}.items():
                headers[k]=v
            if duplicate:
                headers[duplicate]=HEADERS[duplicate]
            return web._trusted_serve(self.web, peer, local, headers)
        self.assertTrue(valid())
        self.assertTrue(valid(override={"X-Forwarded-For":"fd7a:115c:a1e0::42"}))
        self.assertFalse(valid(peer="100.78.1.9"))
        self.assertFalse(valid(local="192.168.40.1"))
        for key in HEADERS:
            self.assertFalse(valid(duplicate=key))
            self.assertFalse(valid(override={key:"wrong"}))
        for claim in ("100.78.1.10","100.78.1.9, 100.1.1.1"):
            self.assertFalse(valid(override={"X-Forwarded-For":claim}))
        self.web["tailscale_login"] = ""
        self.assertFalse(valid())

    @unittest.skipUnless(sys.platform == "darwin", "macOS network extension")
    def test_local_task_cannot_impersonate_serve(self):
        server=ThreadingHTTPServer(("127.0.0.1",0),web.make_handler(self.cfg,"main-token"))
        threading.Thread(target=server.serve_forever,args=(.02,),daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        c=http.client.HTTPConnection(*server.server_address,timeout=5)
        self.addCleanup(c.close)
        c.request("GET","/",headers=HEADERS)
        self.assertIn("id=token",c.getresponse().read().decode())

    @patch.object(web, "_system_proxy", return_value=True)
    def test_automatic_signin_has_no_reusable_cookie_and_requires_post_origin(self, proxy):
        server=ThreadingHTTPServer(("127.0.0.1",0),web.make_handler(self.cfg,"main-token"))
        threading.Thread(target=server.serve_forever,args=(.02,),daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(path, data=None, origin=None, headers=HEADERS):
            c=http.client.HTTPConnection(*server.server_address,timeout=5)
            try:
                h={**headers,"Content-Type":"application/json"}
                if origin:
                    h["Origin"]=origin
                c.request("GET" if data is None else "POST",path,
                          None if data is None else json.dumps(data),h)
                r=c.getresponse()
                self.assertIsNone(r.getheader("Set-Cookie"))
                return r.status,r.read().decode()
            finally:
                c.close()
        self.assertIn("Trusted Tailscale device",request("/")[1])
        self.cfg["jobs"]["night_elves_explore"] = True
        phone = {**HEADERS, "User-Agent": "Mobile iPhone"}
        self.assertIn("id=phone-check",request("/",headers=phone)[1])
        self.assertEqual(request("/soak/phone", {"outcome":"ok"}, SITE)[0],403)
        self.assertEqual(request("/soak/phone", {"outcome":"ok"}, None, phone)[0],403)
        self.assertEqual(request("/soak/phone", {"outcome":"bad"}, SITE, phone)[0],400)
        self.assertEqual(request("/soak/phone", {"outcome":"ok"}, SITE, phone)[0],200)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            self.assertEqual(conn.execute("SELECT outcome FROM phone_check").fetchone()[0], "ok")
        self.assertIn("id=token",request("/",headers={})[1])
        self.assertIn("id=token",request("/github",headers={**HEADERS,"X-Forwarded-For":"100.78.1.8"})[1])
        with patch.object(github_app,"path",return_value=Path(self.tmp)/"fake"), \
             patch.object(github_app,"load",return_value={"slug":"demo"}), \
             patch.object(github_app,"installation",return_value=("",{"id":7,"repository_selection":"all"})):
            (Path(self.tmp)/"fake").touch()
            self.assertIn("Connected",request("/github")[1])
        task={"tier":"agent","prompt":"make a preview","push_target":"alice/demo@main"}
        for origin in (None,"null","https://evil.example.org","http://"+HOST):
            self.assertEqual(request("/tasks",task,origin)[0],401)
        self.assertEqual(request("/login",{"next":"/github"},SITE)[0],303)
        self.assertEqual(request("/tasks",task,SITE)[0],201)
        self.assertEqual(request("/tasks/1")[0],200)
        self.assertEqual(request("/tasks/1",headers={})[0],401)
        with db.connect(self.cfg["paths"]["db"]) as conn:
            self.assertEqual(len(db.list_tasks(conn)),1)
