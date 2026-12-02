# -*- coding: utf-8 -*-
"""端到端测试：把真实脚本作为子进程跑，打本地假服务器，用一次性临时凭据目录。

不碰真实凭据，不发真实网络请求。改动 mapi_client.py 后运行：

    ./mapi-test          或      python3 test_mapi_client.py

覆盖范围与脚本职责一致：凭据存储、授权与 state 校验、令牌生命周期、
串行节流、请求组装，以及保守错误决策树。
"""
import http.server, json, os, shutil, stat, subprocess, sys, tempfile, threading, time, urllib.parse, gzip, io as _io, atexit

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "mapi_client.py")
SP = tempfile.mkdtemp(prefix="mapi-client-test-")
atexit.register(shutil.rmtree, SP, True)
CRED = os.path.join(SP, "it", "credentials.json")
BIG_ID = 7304175099999999901          # 19 位，超出 float64 安全整数范围

CALLS = []
REFRESHES = []
HITS = {}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj, status=200, raw=None, extra=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _record(self, body=None):
        CALLS.append({"t": time.time(), "path": self.path,
                      "auth": self.headers.get("Authorization"),
                      "src": self.headers.get("X-Call-Source"),
                      "version": self.headers.get("X-Sanlian-Skills-Version"),
                      "ua": self.headers.get("User-Agent"), "body": body})
        HITS[self.path] = HITS.get(self.path, 0) + 1

    def _common(self):
        p = self.path
        if "gzip" in p:
            buf = _io.BytesIO()
            with gzip.GzipFile(fileobj=buf, mode="wb") as g:
                g.write(json.dumps({"code": 0, "data": {"ok": True}}).encode())
            return self._send(None, raw=buf.getvalue(), extra={"Content-Encoding": "gzip"})
        if "redirect" in p:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:%d/open_api/moved" % PORT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if "empty" in p:
            return self._send(None, raw=b"")
        if "html" in p:
            return self._send(None, raw=b"<html>502</html>", status=502)
        if "bigint" in p:
            return self._send({"code": 0, "data": {"unit_id": BIG_ID}})
        if "leak" in p:
            return self._send({"code": 0, "data": {"access_token": "leak_me_123456"}})
        if "slow" in p:
            time.sleep(3)
            return self._send({"code": 0, "data": {}})
        if "rate_limit" in p:
            return self._send({"code": 227061, "message": "QPS limit exceeded"})
        if "transient_once" in p and HITS.get(p) == 1:
            return self._send({"code": 999999, "message": "downstream 504 timeout"})
        if "transient_always" in p:
            return self._send({"code": 999999, "message": "downstream 504 timeout"})
        if "umbrella_invalid" in p:
            return self._send({"code": 999999, "message": "invalid json request"})
        if "write_transient" in p:
            return self._send({"code": 999999, "message": "downstream 504 timeout"})
        if "biz_fail" in p:
            # 业务失败但 HTTP 200 —— MAPI 的真实形态
            return self._send({"error_msg": "请求失败", "error_code": 500, "status": "fail"})
        return None

    def do_GET(self):
        self._record()
        if self._common() is None:
            self._send({"status": "success", "code": 200,
                        "result": {"rows": [{"code": 7, "account_id": 123}]}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode()
        self._record(raw)
        if self.path.endswith("/oauth2/token"):
            form = urllib.parse.parse_qs(raw)
            if form.get("grant_type") == ["refresh_token"]:
                REFRESHES.append(time.time())
                refresh_token = (form.get("refresh_token") or [""])[0]
                if refresh_token == "rt-expired":
                    return self._send({"code": 227027,
                                       "message": "REFRESH_TOKEN_NOT_FOUND_OR_EXPIRED"})
                if refresh_token == "rt-replaced":
                    return self._send({"code": 227070,
                                       "message": "REFRESH_TOKEN_REPLACED"})
                time.sleep(0.3)
                return self._send({"code": 0, "message": "success", "data": {
                    "access_token": "access_token_REFRESHED", "refresh_token": "rt-1",
                    "token_type": "Bearer", "expires_in": 86400, "scope": "1,2"}})
            return self._send({"code": 0, "message": "success", "data": {
                "access_token": "access_token_FIRST", "refresh_token": "rt-1",
                "token_type": "Bearer", "expires_in": 86400, "scope": "1,2"}})
        if "echoint" in self.path:
            return self._send({"code": 0, "data": {"got": raw}})
        if self._common() is None:
            self._send({"code": 0, "data": {"echo": json.loads(raw or "{}")}})

    def do_DELETE(self):
        n = int(self.headers.get("Content-Length") or 0)
        b = self.rfile.read(n).decode()
        self._record(b)
        self._send({"code": 0, "data": {"method": "DELETE", "body": b}})


class TestServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


srv = TestServer(("127.0.0.1", 0), H)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

SHIM = os.path.join(SP, "shim.py")
os.makedirs(os.path.dirname(CRED), exist_ok=True)
open(SHIM, "w").write(
    "import importlib.util,sys\n"
    "spec=importlib.util.spec_from_file_location('m',%r)\n"
    "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\n"
    "m.BASE_URL=%r\nm.TRANSIENT_RETRY_BACKOFF_S=0.01\nm.main(sys.argv[1:])\n" %
    (SCRIPT, "http://127.0.0.1:%d" % PORT))


def run(args, cred=None, stdin=None, env_extra=None):
    env = dict(os.environ)
    env["BILIBILI_MAPI_CREDENTIALS"] = cred or CRED
    env.update(env_extra or {})
    p = subprocess.run([sys.executable, SHIM] + args, input=stdin,
                       capture_output=True, text=True, env=env)
    try:
        return p.returncode, json.loads(p.stdout), p.stdout
    except Exception:
        return p.returncode, None, p.stdout + p.stderr


fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "   <<< " + str(detail)[:260]))
    if not cond:
        fails.append(name)


def mk(name, content):
    p = os.path.join(SP, name)
    open(p, "w", encoding="utf-8").write(content)
    return p


print("--- 授权流程 ---")
rc, out, _ = run(["auth-url", "20526955128"])
check("auth-url 成功", rc == 0, out)
state = urllib.parse.parse_qs(urllib.parse.urlparse(out["authorization_url"]).query)["state"][0]
check("授权链接含 client_id 与 state",
      "client_id=20526955128" in out["authorization_url"] and len(state) > 20, out)
check("凭据文件权限 0600", stat.S_IMODE(os.stat(CRED).st_mode) == 0o600)
check("凭据目录权限 0700", stat.S_IMODE(os.stat(os.path.dirname(CRED)).st_mode) == 0o700)

rc, out, _ = run(["auth-exchange", "https://sanlian.co/callback?code=c1&state=WRONG"],
                 env_extra={"BILIBILI_MAPI_CLIENT_SECRET": "supersecret"})
check("错误 state 被拒绝", rc == 60 and "state" in out.get("message", ""), out)

rc, out, _ = run(["auth-url", "20526955128"])
state = urllib.parse.parse_qs(urllib.parse.urlparse(out["authorization_url"]).query)["state"][0]
rc, out, raw = run(["auth-exchange", "https://sanlian.co/callback?code=code_x&state=" + state],
                   env_extra={"BILIBILI_MAPI_CLIENT_SECRET": "supersecret"})
check("正确 state 换取成功", rc == 0, out)
check("redirect_uri 由回调 URL 去掉 query 得出",
      json.load(open(CRED))["records"][0]["redirect_uri"] == "https://sanlian.co/callback")
check("client_secret 未出现在 stdout", "supersecret" not in raw)
check("access_token 未出现在 stdout", "access_token_FIRST" not in raw)
check("client_secret 确实已落盘",
      json.load(open(CRED))["records"][0]["client_secret"] == "supersecret")
tok = [c for c in CALLS if "token" in c["path"]][-1]
check("换取请求未带 Authorization 头", tok["auth"] is None, tok["auth"])
check("换取请求带版本头", tok["version"] == "3.0.4", tok)

print("--- 请求组装与串行 ---")
CALLS.clear()
rc, out, raw = run(["call", "GET", "/open_api/oauth2/subjects"])
check("GET 调用成功", rc == 0 and out["http_status"] == 200, out)
check("带上 X-Call-Source", CALLS[-1]["src"] == "sanlian-skills")
check("带上 X-Sanlian-Skills-Version", CALLS[-1]["version"] == "3.0.4")
check("带上 Bearer 授权头", (CALLS[-1]["auth"] or "").startswith("Bearer "))
check("带上自定义 User-Agent", CALLS[-1]["ua"] == "sanlian-skills-mapi-client/3.0.4")
check("stdout 不含真实 token", "access_token_FIRST" not in raw)

run(["call", "GET", "/open_api/oauth2/subjects"])
run(["call", "GET", "/open_api/oauth2/subjects"])
gap = CALLS[-1]["t"] - CALLS[-2]["t"]
check("连续调用间隔 >= 1s（串行节流生效）", gap >= 0.99, "gap=%.3fs" % gap)

bf = mk("b.json", '{"unit_id":%d}' % BIG_ID)
rc, out, _ = run(["call", "POST", "/open_api/echoint", "--body-file", bf])
check("请求体中 19 位 ID 原样送达（未被重新序列化）",
      rc == 0 and str(BIG_ID) in out["response_body"], out)
rc, out, _ = run(["call", "GET", "/open_api/bigint"])
check("响应中 19 位 ID 精度不丢（原样字符串回传）",
      rc == 0 and str(BIG_ID) in out["response_body"], out)
df = mk("d.json", '{"account_id":1}')
rc, out, _ = run(["call", "DELETE", "/open_api/x/del", "--body-file", df])
check("DELETE 带请求体可用", rc == 0 and '"DELETE"' in out["response_body"], out)

qf = mk("q_list.json", '{"mid":[1001,1002],"status":[0,1],"name":"x y"}')
rc, out, _ = run(["call", "GET", "/open_api/list/page", "--query-file", qf])
sent = CALLS[-1]["path"]
check("多值 query 拼成逗号串而不是重复参数",
      rc == 0 and "mid=1001%2C1002" in sent and "status=0%2C1" in sent, sent)
check("多值 query 不出现重复参数形式",
      "mid=1001&mid=1002" not in sent and sent.count("mid=") == 1, sent)
check("多值 query 保留普通空格编码", "name=x+y" in sent or "name=x%20y" in sent, sent)
qf_empty = mk("q_empty_list.json", '{"mid":[]}')
rc, out, _ = run(["call", "GET", "/open_api/list/page", "--query-file", qf_empty])
check("空列表不产生该参数", rc == 0 and "mid=" not in CALLS[-1]["path"], CALLS[-1]["path"])

print("--- 保守错误决策树 ---")
rc, out, _ = run(["call", "GET", "/open_api/biz_fail"])
check("业务失败但 HTTP 200 → exit 1 并保留原始响应",
      rc == 1 and out.get("classification") == "business_error" and
      "error_code" in out["response_body"], out)
check("仍提醒按接口 reference 判断", "reference" in out.get("note", ""), out)

CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "GET", "/open_api/rate_limit"])
check("频控 → 立即停止，不重试不探测",
      rc == 1 and out.get("classification") == "frequency_control" and
      out.get("retry_count") == 0 and len(CALLS) == 1, out)

CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "GET", "/open_api/transient_once"])
check("只读临时下游故障 → 退避后最多重试一次并成功",
      rc == 0 and out.get("retry_count") == 1 and len(CALLS) == 2, out)

CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "GET", "/open_api/transient_always"])
check("只读临时下游故障连续失败 → 一次重试后停止",
      rc == 1 and out.get("classification") == "transient_read_failure" and
      out.get("retry_count") == 1 and len(CALLS) == 2, out)

CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "GET", "/open_api/umbrella_invalid"])
check("999999 参数类信息不是临时故障，不自动重试",
      rc == 1 and out.get("classification") == "business_error" and len(CALLS) == 1, out)

CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "POST", "/open_api/write_transient", "--body-file", df])
check("写请求临时下游故障 → exit 40，只回读不重发",
      rc == 40 and out.get("classification") == "unknown_write_outcome" and
      out.get("retry_count") == 0 and len(CALLS) == 1 and "绝不自动重发" in out.get("guidance", ""), out)

CALLS.clear(); HITS.clear()
qf = mk("q.json", '{"case":"transient_once"}')
rc, out, _ = run(["call", "POST", "/open_api/report/v3/custom/query",
                  "--body-file", df, "--query-file", qf])
check("文档明确为只读的 POST 可退避重试一次",
      rc == 0 and out.get("retry_count") == 1 and len(CALLS) == 2, out)

rc, out, _ = run(["call", "GET", "/open_api/html"])
check("临时 HTTP 错误 → 一次重试后 exit 1，仍回传原始响应体",
      rc == 1 and out.get("retry_count") == 1 and "502" in out["response_body"], out)
rc, out, _ = run(["call", "GET", "/open_api/empty"])
check("空响应体不崩溃", out is not None, out)
rc, out, _ = run(["call", "GET", "/open_api/gzip"])
check("gzip 响应被解压而非乱码", rc == 0 and '"ok"' in out["response_body"], out)
rc, out, _ = run(["call", "POST", "/open_api/redirect", "--body-file", df])
check("写请求遇 302 不跟随（不会被静默改成 GET）", rc != 0, out)
rc, out, raw = run(["call", "GET", "/open_api/leak"])
check("响应体里混入的 access_token 被遮蔽", "leak_me_123456" not in raw, raw[:200])

print("--- 超时与未知结果 ---")
CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "GET", "/open_api/slow", "--timeout", "1"])
check("读请求超时 → 一次退避重试后 exit 50",
      rc == 50 and out.get("retry_count") == 1 and len(CALLS) == 2, out)
CALLS.clear(); HITS.clear()
rc, out, _ = run(["call", "POST", "/open_api/slow", "--timeout", "1", "--body-file", df])
check("写请求超时 → exit 40 结果未知且绝不重发",
      rc == 40 and len(CALLS) == 1 and "绝不自动重发" in out.get("guidance", ""), out)

print("--- 路径护栏 ---")
rc, out, _ = run(["call", "GET", "/x/web-interface/view"])
check("非 MAPI 路径被拒绝（令牌不会外发）", rc == 60 and "open_api" in out.get("message", ""), out)
rc, out, _ = run(["call", "GET", "open_api/nolead"])
check("路径缺前导斜杠被拦截", rc == 60, out)

print("--- 异形 / 损坏的凭据文件 ---")
rc, out, _ = run(["token-status"], cred=mk("broken.json", "{not json"))
check("损坏 JSON 给出明确本地错误，不抛栈", rc == 60 and "损坏" in out.get("message", ""), out)
rc, out, _ = run(["token-status"], cred=mk("bom.json", "﻿" + json.dumps({"records": []})))
check("带 BOM 的文件不崩溃", out is not None, out)
rc, out, _ = run(["token-status"], cred=mk("dictrec.json", json.dumps({"records": {"a": 1}})))
check("records 是字典而非列表不崩溃", out is not None, out)
rc, out, _ = run(["token-status"], cred=mk("mixed.json", json.dumps({"records": [
    "junk", {"client_id": "1", "access_token": "a",
             "access_token_expires_at": "2099-01-01T00:00:00Z"}]})))
check("records 里混入非字典项被跳过", rc == 0 and out["token_state"] == "valid", out)
rc, out, _ = run(["token-status"], cred=mk("badexp.json", json.dumps({"records": [
    {"client_id": "1", "access_token": "a", "access_token_expires_at": "not-a-date"}]})))
check("过期时间格式非法判为 missing 而非崩溃", out.get("token_state") == "missing", out)
rc, out, _ = run(["call", "GET", "/open_api/x"], cred=mk("noref.json", json.dumps({"records": [
    {"client_id": "1", "access_token": "a", "access_token_expires_at": "2020-01-01T00:00:00Z"}]})))
check("令牌过期且无 refresh_token 时明确提示重新授权",
      rc == 60 and "refresh_token" in out.get("message", ""), out)
rc, out, _ = run(["token-status"], cred=mk("stale.json", json.dumps({"records": [
    {"client_id": "1", "access_token": "a", "access_token_expires_at": "2020-01-01T00:00:00Z"},
    {"client_id": "2", "access_token": "b", "access_token_expires_at": "2099-01-01T00:00:00Z"}]})))
check("首条记录失效时优先取可用记录", out.get("token_state") == "valid", out)

print("--- 终态 refresh_token 持久化 ---")
for terminal_code, refresh_token in ((227027, "rt-expired"), (227070, "rt-replaced")):
    terminal = mk("terminal-%s.json" % terminal_code, json.dumps({"version": 1, "records": [{
        "record_id": "terminal-%s" % terminal_code,
        "client_id": str(terminal_code),
        "access_token": "old-access",
        "refresh_token": refresh_token,
        "access_token_expires_at": "2020-01-01T00:00:00Z",
        "refresh_token_expires_at": "2099-01-01T00:00:00Z",
    }]}))
    os.chmod(terminal, 0o600)
    REFRESHES.clear()
    rc, out, _ = run(["call", "GET", "/open_api/x"], cred=terminal)
    saved = json.load(open(terminal))["records"][0]
    check("%s 首次刷新失败后标记需要重新授权" % terminal_code,
          rc == 60 and out.get("error") == "reauthorization_required" and
          saved.get("authorization_state") == "reauthorization_required" and
          str(saved.get("reauthorization_error_code")) == str(terminal_code), out)
    check("%s 终态令牌不再留作可复用凭据" % terminal_code,
          "access_token" not in saved and "refresh_token" not in saved, saved)
    rc, out, _ = run(["call", "GET", "/open_api/x"], cred=terminal)
    check("%s 后续启动不重复刷新" % terminal_code,
          rc == 60 and out.get("error") == "reauthorization_required" and
          len(REFRESHES) == 1, out)
    rc, out, _ = run(["token-status"], cred=terminal)
    check("%s token-status 明确返回重新授权状态" % terminal_code,
          rc == 60 and out.get("token_state") == "reauthorization_required", out)

rc, out, _ = run(["auth-url", "227070"], cred=terminal)
state = urllib.parse.parse_qs(urllib.parse.urlparse(out["authorization_url"]).query)["state"][0]
rc, out, _ = run(["auth-exchange", "https://sanlian.co/callback?code=fresh&state=" + state],
                 cred=terminal, env_extra={"BILIBILI_MAPI_CLIENT_SECRET": "new-secret"})
saved = json.load(open(terminal))["records"][0]
check("重新授权成功后清除终态标记并恢复可用状态",
      rc == 0 and saved.get("authorization_state") == "active" and
      "reauthorization_error_code" not in saved and "access_token" in saved, saved)

print("--- 存量文件：record_id 不可推导 ---")
full = mk("full.json", json.dumps({"version": 1,
    "default_record_id": "sha256:808ff75e9926ba0ad7ddfd8842c2bcdbc317de663614ad4c587ab0d8c67ddebd",
    "records": [{"record_id": "sha256:808ff75e9926ba0ad7ddfd8842c2bcdbc317de663614ad4c587ab0d8c67ddebd",
                 "client_id": "2052695512858947586", "client_secret": "s",
                 "redirect_uri": "https://example.com/callback",
                 "access_token": "at", "refresh_token": "rt",
                 "access_token_expires_at": "2099-01-01T00:00:00Z",
                 "refresh_token_expires_at": "2099-01-01T00:00:00Z",
                 "subjects": [{"subject_type": 1, "subject_id": 555}],
                 "advertiser_accounts": [{"account_id": 1}],
                 "selected_account_ids": [1]}]}))
os.chmod(full, 0o600)
before = json.load(open(full))
rc, out, _ = run(["token-status"], cred=full)
check("不可推导的 record_id 仍能读取", rc == 0 and out["token_state"] == "valid", out)
rc, out, _ = run(["--client-id", "2052695512858947586", "token-status"], cred=full)
check("按 client_id 命中（不依赖 record_id 推导）", rc == 0, out)
rc, out, _ = run(["--client-id", "999", "token-status"], cred=full)
check("不存在的 client_id 明确报错而非静默取默认", rc == 60, out)
rc, out, _ = run(["call", "GET", "/open_api/x"], cred=full)
check("可正常发起调用", rc == 0, out)
check("只读调用不改动凭据文件", json.load(open(full)) == before)

print("--- 并发刷新竞态 ---")
race = mk("race.json", json.dumps({"version": 1, "records": [
    {"record_id": "opaque", "client_id": "9", "client_secret": "s",
     "access_token": "old", "refresh_token": "rt-orig",
     "redirect_uri": "https://x.co/cb",
     "access_token_expires_at": "2020-01-01T00:00:00Z",
     "refresh_token_expires_at": "2099-01-01T00:00:00Z",
     "subjects": [{"subject_type": 1, "subject_id": 555}],
     "advertiser_accounts": [{"account_id": 1}, {"account_id": 2}],
     "selected_account_ids": [42]}]}))
os.chmod(race, 0o600)
REFRESHES.clear(); CALLS.clear()
env = dict(os.environ); env["BILIBILI_MAPI_CREDENTIALS"] = race
ps = [subprocess.Popen([sys.executable, SHIM, "call", "GET", "/open_api/x"],
                       stdout=subprocess.PIPE, text=True, env=env) for _ in range(4)]
[p.wait() for p in ps]
check("4 个进程同时遇到过期令牌全部成功", all(p.returncode == 0 for p in ps),
      [p.returncode for p in ps])
check("只刷新了 1 次，未各刷各的（实际 %d 次）" % len(REFRESHES), len(REFRESHES) == 1)
d = json.load(open(race))
check("刷新后仍只有 1 条记录，未追加重复", len(d["records"]) == 1)
r = d["records"][0]
check("刷新保留 subjects", r.get("subjects") == [{"subject_type": 1, "subject_id": 555}])
check("刷新保留 advertiser_accounts", len(r.get("advertiser_accounts", [])) == 2)
check("刷新保留 selected_account_ids", r.get("selected_account_ids") == [42])
check("刷新保留 client_secret", r.get("client_secret") == "s")
check("刷新保留原有不透明 record_id", r.get("record_id") == "opaque")
check("刷新写入了新 access_token", r.get("access_token") == "access_token_REFRESHED")
check("文件权限仍为 0600", stat.S_IMODE(os.stat(race).st_mode) == 0o600)
gaps = [CALLS[i + 1]["t"] - CALLS[i]["t"] for i in range(len(CALLS) - 1)]
check("并发进程被强制串行（两两间隔 >= 1s）", all(g >= 0.99 for g in gaps),
      ["%.3f" % g for g in gaps])

srv.shutdown()
print()
if fails:
    print("失败 %d 项: %s" % (len(fails), fails))
    sys.exit(1)
print("全部测试通过")
