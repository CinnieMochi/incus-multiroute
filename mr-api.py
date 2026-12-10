#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Incus MultiRoute 用户端 API
供容器内的 out 客户端调用，只做三件事：报状态、改绑定、触发下发。
鉴权：请求源 IP 必须对应某个已绑定的容器，且 X-Egress-Token 与该容器的令牌一致。
"""

import fcntl
import hmac
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONF_DIR = "/etc/incus-multiroute"
EXITS_CONF = os.path.join(CONF_DIR, "exits.conf")
LOGIC_CONF = os.path.join(CONF_DIR, "logical.conf")
BIND_CONF = os.path.join(CONF_DIR, "bindings.conf")
TOKEN_CONF = os.path.join(CONF_DIR, "tokens.conf")
ALLOW_CONF = os.path.join(CONF_DIR, "clients.conf")
API_CONF = os.path.join(CONF_DIR, "api.conf")
EGRESS_BIN = "/usr/local/bin/mr"

LOCK = threading.Lock()
RATE = {}

# 与 mr.sh 的 flock 共用同一个锁文件：菜单/定时器/API 三方串行化，避免配置被并发写坏
FILE_LOCK_PATH = "/var/lib/incus-multiroute/.mr.lock"


class FileLock:
    def __enter__(self):
        try:
            os.makedirs(os.path.dirname(FILE_LOCK_PATH), exist_ok=True)
            self._f = open(FILE_LOCK_PATH, "a+")
            fcntl.flock(self._f, fcntl.LOCK_EX)
        except OSError:
            self._f = None
        return self

    def __exit__(self, *exc):
        if getattr(self, "_f", None):
            try:
                fcntl.flock(self._f, fcntl.LOCK_UN)
                self._f.close()
            except OSError:
                pass
        return False
RATE_LOCK = threading.Lock()
RATE_MIN_INTERVAL = 2.0   # 同一容器两次切换的最小间隔，防止刷接口导致 nft 反复重载


def read_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [l.rstrip("\n") for l in f if l.strip() and not l.startswith("#")]
    except FileNotFoundError:
        return []


def load_exits():
    """name -> dict"""
    out = {}
    for line in read_lines(EXITS_CONF):
        f = line.split("|")
        if len(f) < 12 and len(f) < 11:
            continue
        while len(f) < 12:
            f.append("")
        out[f[0]] = dict(name=f[0], proto=f[1], host=f[2], port=f[3],
                         method=f[4], password=f[5], mark=f[6],
                         wgkey=f[7], wgif=f[8], local=f[9],
                         expect=f[10], enable=f[11])
    return out


def is_extend_exit(name):
    """拓展节点：逻辑节点里含 direct 成员（本机直出 + 远端补另一家族）。
    这类出口要排在「入口机」之后、其它出口之前，用户一眼就能找到。"""
    try:
        with open(LOGIC_CONF, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("|")
                if len(parts) >= 3 and parts[0] == name and parts[2] == "direct":
                    return True
    except OSError:
        return False
    return False


def ordered_exit_names(exits):
    names = list(exits.keys())
    return sorted(names, key=lambda n: (0 if is_extend_exit(n) else 1, names.index(n)))


def load_bindings():
    out = {}
    for line in read_lines(BIND_CONF):
        f = line.split("|")
        if len(f) < 4:
            continue
        out[f[0]] = dict(name=f[0], ip=f[1], exit=f[2], mark=f[3])
    return out


def load_tokens():
    out = {}
    for line in read_lines(TOKEN_CONF):
        f = line.split("|")
        if len(f) >= 2:
            out[f[0]] = f[1]
    return out


def load_allow():
    out = set()
    for line in read_lines(ALLOW_CONF):
        out.add(line.split("|")[0].strip())
    return out


_LOOKUP = {"ts": 0.0, "map": {}}


def _bridge_cidr():
    """网桥网段（如 10.10.0.0/22）；取不到返回 None。"""
    try:
        bridge = "incusbr0"
        try:
            with open(os.path.join(CONF_DIR, "mr.conf"), "r", encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"^BRIDGE=\"?([A-Za-z0-9_.-]+)\"?", line.strip())
                    if m:
                        bridge = m.group(1)
                        break
        except OSError:
            pass
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", bridge],
                             capture_output=True, timeout=5).stdout.decode("utf-8", "ignore")
        mm = re.search(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out)
        if mm:
            return ipaddress.ip_network(mm.group(1), strict=False)
    except Exception:  # noqa: BLE001
        return None
    return None


def incus_ip_map():
    """容器IP -> 容器名（5 秒缓存）。

    用 incus 的 JSON 输出：CSV 会把**容器内部**的网卡（wg0 等）也列出来、
    多地址时字段内还含换行，逐行解析会错位 → 认错容器 → 令牌校验失败。
    """
    now = time.time()
    if now - _LOOKUP["ts"] < 5 and _LOOKUP["map"]:
        return _LOOKUP["map"]
    m = {}
    net = _bridge_cidr()
    try:
        raw = subprocess.run(["incus", "list", "--format=json"],
                             capture_output=True, timeout=10).stdout
        data = json.loads(raw or b"[]")
    except Exception:  # noqa: BLE001
        return _LOOKUP["map"]
    for c in data:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        ips = []
        nw = (c.get("state") or {}).get("network") or {}
        # 结构是 {"eth0": {"addresses": [{"family":"inet","address":...}, ...]}}
        for _iface, info in (nw.items() if isinstance(nw, dict) else []):
            if not isinstance(info, dict):
                continue
            for it in info.get("addresses") or []:
                if not isinstance(it, dict):
                    continue
                if it.get("family") != "inet":
                    continue
                a = (it.get("address") or "").strip()
                if a and not a.startswith("127."):
                    ips.append(a)
        if not ips:
            continue
        pick = None
        if net is not None:
            for a in ips:
                try:
                    if ipaddress.ip_address(a) in net:
                        pick = a
                        break
                except Exception:  # noqa: BLE001
                    pass
        ip = pick or ips[0]
        m[ip] = name
    _LOOKUP["ts"] = now
    _LOOKUP["map"] = m
    return m


def container_by_ip(ip):
    # 先用 incus 的实时映射（唯一真相），再退回绑定表：
    # 绑定表可能残留已删除容器的旧 IP，IP 被新容器复用时会认错人（token 就会对不上）
    name = incus_ip_map().get(ip)
    if name:
        return name
    for name, b in load_bindings().items():
        if b["ip"] == ip:
            return name
    return None


def exit_display(name):
    return name if name else "入口机"


def write_binding(name, ip, exit_name, mark):
    lines = []
    replaced = False
    with open(BIND_CONF, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("#") or not line.strip():
                lines.append(line)
                continue
            if line.split("|")[0] == name:
                lines.append("%s|%s|%s|%s" % (name, ip, exit_name, mark))
                replaced = True
            else:
                lines.append(line)
    if not replaced:
        lines.append("%s|%s|%s|%s" % (name, ip, exit_name, mark))
    tmp = BIND_CONF + ".api.tmp"
    with FileLock(), open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, BIND_CONF)


def clear_binding(name, fallback_ip=""):
    """保留行、只清空出口与 mark：否则该容器会因“未识别来源”而再也切不回来"""
    lines = []
    ip = ""
    with open(BIND_CONF, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("#") or not line.strip():
                lines.append(line)
                continue
            parts = line.split("|")
            if parts[0] == name:
                ip = parts[1] if len(parts) > 1 else ""
                if not ip:
                    ip = fallback_ip
                lines.append("%s|%s||" % (name, ip))
            else:
                lines.append(line)
    if not ip:
        ip = fallback_ip
    if not ip:
        return
    tmp = BIND_CONF + ".api.tmp"
    with FileLock(), open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, BIND_CONF)


def drop_binding(name):
    lines = []
    with open(BIND_CONF, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if line.startswith("#") or not line.strip():
                lines.append(line)
                continue
            if line.split("|")[0] == name:
                continue
            lines.append(line)
    tmp = BIND_CONF + ".api.tmp"
    with FileLock(), open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, BIND_CONF)


def apply_rules():
    try:
        # 用 apply-nft：只重建 nft，不重启 sing-box。
        # 绑定切换不该打断其它人（以及自己）已经建立的连接。
        r = subprocess.run([EGRESS_BIN, "apply-nft"], capture_output=True, timeout=90)
        return r.returncode == 0, (r.stderr or b"").decode("utf-8", "ignore")[-400:]
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def host_ping(ip):
    # 严格校验，绝不把容器传来的字符串当参数传给 ping（防 -f 之类的选项注入）
    try:
        addr = str(ipaddress.ip_address(ip.strip()))
    except ValueError:
        return ""
    try:
        r = subprocess.run(["ping", "-c", "3", "-W", "2", addr],
                           capture_output=True, timeout=15)
        text = r.stdout.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""
    times = re.findall(r"time=([0-9.]+)", text)
    return "\n".join(times)


class Handler(BaseHTTPRequestHandler):
    server_version = "shlii-egress/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------------- helpers

    def reply(self, body, code=200, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def jreply(self, obj, code=200):
        # 用户端 out 用 sed 's/.*"key":"\([^"]*\)".*/\1/p' 解析，必须是紧凑 JSON（冒号后不能有空格）
        self.reply(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), code)

    def client_ip(self):
        return self.client_address[0]

    def auth(self):
        ip = self.client_ip()
        token = self.headers.get("X-Egress-Token", "")
        name = container_by_ip(ip)
        if not name and token:
            # 兜底：IP 认不出容器时（多网卡/容器重建/绑定表过期），用令牌反查
            for cand, tk in load_tokens().items():
                if tk and hmac.compare_digest(token, tk):
                    name = cand
                    break
        if not name:
            self.jreply({"ok": False,
                         "error": "未识别的容器来源 %s：该容器还没有身份记录，请管理员在菜单 [7] 绑定，或 [10] → [2] 重新授权" % ip}, 403)
            return None
        if name not in load_allow():
            self.jreply({"ok": False, "error": "该容器未获授权使用 out"}, 403)
            return None
        expect = load_tokens().get(name, "")
        if not expect or not hmac.compare_digest(token, expect):
            self.jreply({"ok": False, "error": "令牌无效"}, 403)
            return None
        return name

    def rate_ok(self, name):
        # 检查与写入必须原子，否则并发请求会同时通过，导致规则被重复下发
        with RATE_LOCK:
            now = time.time()
            last = RATE.get(name, 0)
            if now - last < RATE_MIN_INTERVAL:
                wait = round(RATE_MIN_INTERVAL - (now - last), 1)
                ok = False
            else:
                RATE[name] = now
                ok = True
        if not ok:
            self.jreply({"ok": False, "error": "操作太频繁，请 %.1f 秒后再试" % wait}, 429)
        return ok

    def current_of(self, name):
        b = load_bindings().get(name)
        return b["exit"] if b and b["exit"] else None

    # ---------------- routes

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            return self.reply("ok", 200, "text/plain; charset=utf-8")
        if path in ("/host-ping.txt", "/split.txt", "/split-targets.txt"):
            # 这三个也走鉴权：否则任意容器用户都能把宿主当 ICMP 探测器，且无并发上限
            name = self.auth()
            if not name:
                return
            if path == "/host-ping.txt":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ip = (q.get("ip") or [""])[0]
                if not ip or not __import__("re").match(r"^[0-9a-fA-F:.]+$", ip):
                    return self.reply("bad ip", 400, "text/plain; charset=utf-8")
                return self.reply(host_ping(ip), 200, "text/plain; charset=utf-8")
            return self.reply("", 200, "text/plain; charset=utf-8")
        if path == "/exits":
            name = self.auth()
            if not name:
                return
            _all = load_exits()
            exits = [e for e in ordered_exit_names(_all) if _all[e]["enable"] != "0"]
            current = self.current_of(name)
            return self.jreply({"ok": True, "container": name,
                                "current": exit_display(current),
                                "exits": ["入口机"] + exits})
        return self.reply("not found", 404, "text/plain; charset=utf-8")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError):
            length = 0
        if length < 0 or length > 8192:
            return self.reply("bad request", 400, "text/plain; charset=utf-8")
        body = self.rfile.read(length).decode("utf-8", "ignore")
        form = urllib.parse.parse_qs(body)

        if path == "/use":
            name = self.auth()
            if not name:
                return
            target = (form.get("exit") or [""])[0].strip()
            if not target:
                return self.jreply({"ok": False, "error": "缺少 exit 参数"}, 400)

            bindings = load_bindings()
            # 优先用 incus 实时地址：容器换 IP 后旧值会把别人流量代理走
            ip = (incus_ip_map().get(name) or bindings.get(name, {}).get("ip")
                  or self.client_ip())

            if target in ("-", "入口机"):
                if not self.rate_ok(name):
                    return
                with LOCK:
                    clear_binding(name, ip)
                    good, err = apply_rules()
                if not good:
                    return self.jreply({"ok": False, "error": "下发失败: %s" % err}, 500)
                return self.jreply({"ok": True, "current": "入口机"})

            exits = load_exits()
            if target not in exits:
                return self.jreply({"ok": False, "error": "出口不存在: %s" % target}, 404)
            if exits[target].get("enable") == "0":
                return self.jreply({"ok": False, "error": "出口已停用: %s" % target}, 409)
            if not self.rate_ok(name):
                return
            with LOCK:
                write_binding(name, ip, target, exits[target]["mark"])
                good, err = apply_rules()
            if not good:
                return self.jreply({"ok": False, "error": "下发失败: %s" % err}, 500)
            return self.jreply({"ok": True, "current": target})

        if path == "/split/use":
            return self.jreply({"ok": False, "error": "应用分流未启用"}, 501)
        return self.reply("not found", 404, "text/plain; charset=utf-8")


def listen_addr():
    try:
        with open(API_CONF, "r", encoding="utf-8") as f:
            for line in f:
                m = re.match(r'\s*LISTEN\s*=\s*"?([^"\s]+)"?', line)
                if m:
                    return m.group(1)
    except FileNotFoundError:
        # 没有 api.conf 时优先绑定网桥网关；拿不到才退回全部地址（并明确警告）
        gw = ""
        try:
            with open(os.path.join(CONF_DIR, "mr.conf"), "r", encoding="utf-8") as f:
                for line in f:
                    m = re.match(r'\s*SUBNET_GW\s*=\s*"?([0-9.]+)"?', line)
                    if m:
                        gw = m.group(1)
                        break
        except OSError:
            gw = ""
        if gw:
            print("WARN: %s 不存在，API 绑定网桥地址 %s:18988" % (API_CONF, gw), flush=True)
            return "%s:18988" % gw
        print("WARN: %s 不存在且取不到网桥地址，API 将监听 0.0.0.0:18988（有暴露风险）"
              % API_CONF, flush=True)
        return "0.0.0.0:18988"


def main():
    addr = listen_addr()
    host, _, port = addr.rpartition(":")
    host = host or "0.0.0.0"
    server = ThreadingHTTPServer((host, int(port)), Handler)
    print("incus-multiroute api listening on %s:%s" % (host, port), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
