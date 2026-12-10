#!/usr/bin/env python3
"""AI 出口兜底:代理/TUN 失效时,禁止 AI 服务的流量从物理网卡直连发出,并弹系统通知。

背景:AI 服务(Claude、ChatGPT 等)看到国内/非支持地区 IP 会提示"所在地区不支持"。
Clash 的域名规则只在流量进了 Clash 之后才有用;TUN 路由失效的瞬间,流量不进 Clash,
直接从物理网卡发出。pf 防火墙只认 IP 不认域名,所以这里封的是 AI 服务的 IP 网段。

原理:代理正常时,AI 流量走虚拟网卡 utun,物理网卡(en*)上只有到代理服务器的连接
和国内直连流量,去 AI 网段的包为零,所以在 en* 上常驻一条"去 AI 网段就拒绝"的规则
平时无影响;TUN 失效时包落回 en*,被立即拒绝(block return,应用秒失败,不会卡住)。
规则挂在 pf 锚点 com.apple/ai-guard 下,macOS 默认 /etc/pf.conf 的 anchor "com.apple/*"
会自动评估它,不改、不重载系统主规则。

覆盖(2026-10-28 解析与归属实查):
    Anthropic        自有网段 160.79.104.0/21、2607:6bc0::/32(whois)
    Cloudflare 整段  OpenAI(chatgpt/api/auth/oaistatic)、Grok(grok.com、x.ai)、Perplexity、
                     Microsoft Copilot 网页版(copilot.microsoft.com)
    Google 前端网段  Gemini(gemini/aistudio/generativelanguage/ai.google.dev/notebooklm),
                     取自 goog.json 的子集,不含 34.x/35.x 等 Google Cloud 客户段
    GitHub 网段      GitHub Copilot(api.githubcopilot.com 等),取自 api.github.com/meta 的 copilot 键
    未覆盖           Bing 聊天、Microsoft 365 Copilot:落在 Akamai/Azure/微软通用网段(23.55.x、
                     23.103.x、150.171.x),与其他服务共用且含国内可直连的 Bing,封了会误伤

用法(python3 -I scripts/ai_guard.py <命令>;装好后也可直接用 ai-guard <命令>):
  查看与自测(不需要 root)
    list         显示各组开关、自定义封锁、排除、暂停状态
    rules        打印将加载的 pf 规则并用 pfctl -n 做语法检查(不改系统)
    check        解析 AI 域名,报告落在已封网段之外的 IP;对比 Cloudflare/GitHub/Google 官方列表
    selftest     绑定物理网卡直连测试 + 当前物理网卡连接的误伤检查,装前装后各跑一次对比
    notify-test  以当前用户弹一条测试通知,确认能看到
    sync [--dry-run]       按"大变动"判据同步 Cloudflare、GitHub 官方列表(每日检查也会自动执行);
                           --dry-run 只显示会改什么,不生效、不需要 root
  配置(需 sudo,改完立即生效,重装后保留)
    enable|disable <组>    按网段组开关:Anthropic / Cloudflare / Google / GitHub
                           同一网段内的服务不能单独放开(OpenAI、Grok、Perplexity、Copilot 网页版同在 Cloudflare)
    exclude <IP或网段>     不封它(例如走 CDN 的代理节点);unexclude 取消
    add <网段>             自定义多封一段;del 取消。会先检查是否会切断当前经物理网卡的活动连接
    pause [分钟|forever]   暂停拦截,默认 60 分钟后自动恢复;resume 立即恢复
  安装与运维(需 sudo)
    install      装规则 + 常驻后台(LaunchDaemon:中断提示、每日检查、规则被清自动恢复)+ ai-guard 命令
    remove       停后台、清规则、释放 pf 启用引用、删安装目录和 ai-guard 命令(保留日志与配置)
    status       配置、后台状态、规则与命中计数、最近日志
    watch        后台常驻循环,由 LaunchDaemon 调用,一般不手动运行
日志:/var/log/ai-guard.log;配置:/var/db/ai-guard/config.json
拦截明细:/var/db/ai-guard/blocks/blocked.log(仅管理员可读,保留当前及两份轮换日志);
记录时间、网卡、源端口、目标地址/端口及协议,不保存包内容。

官方列表自动同步(每日检查时执行):Cloudflare(OpenAI 等所在)与 GitHub Copilot 的官方网段自动同步进规则。
"大变动"不看条数或百分比(GitHub 一次从 17 条涨到 78 条,实际只多 766 个地址),看实际影响:
新增地址量超上限、新网段过宽或非公网、官方列表为空或疑似不完整、会封掉当前经物理网卡的活动连接
(例如你的代理节点),任一成立就不自动应用,记日志并当作缺口通知,需要你核对后手动更新。
Anthropic 无官方列表、Google 是手选子集,不在自动同步范围内,仍靠每日解析检查发现缺口。
"""
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import ctypes
import fcntl
import select
import socket
import stat
import tempfile
import threading
import time
import urllib.request

ANCHOR = "com.apple/ai-guard"
LABEL = "local.ai-guard"
PLIST = "/Library/LaunchDaemons/%s.plist" % LABEL
APP_SOCKET = "/var/run/ai-limit-guard.sock"
APP_SOCKET_NAME = "AiLimit"
INSTALL_LOCK = "/var/run/ai-guard.install.lock"
INSTALL_DIR = "/Library/Application Support/ai-guard"
INSTALLED_SCRIPT = INSTALL_DIR + "/ai_guard.py"
STATE_DIR = "/var/db/ai-guard"
LAST_CHECK_FILE = STATE_DIR + "/last_check"
TOKEN_FILE = "/var/run/ai-guard.token"
LOG_FILE = "/var/log/ai-guard.log"
BLOCK_LOG_DIR = STATE_DIR + "/blocks"
PFLOG_INTERFACE = "pflog9"
PFLOG_OWNER = "/var/run/ai-guard.pflog9"
PYTHON = "/usr/bin/python3"
CONFIG_FILE = STATE_DIR + "/config.json"
APP_CONFIG_FILE = STATE_DIR + "/app-config.json"
APP_PROFILE_KEY = "AI_GUARD_APP_PROFILE"
BIN_LINK = "/usr/local/bin/ai-guard"
BIN_MARK = "# ai-guard wrapper"
DEFAULT_PAUSE_MIN = 60
MIN_PREFIX_V4, MIN_PREFIX_V6 = 12, 29  # add 允许的最宽网段;内置最宽的是 Cloudflare 的 /13 与 /29
SYNC_FILE = STATE_DIR + "/sync.json"

# 官方列表自动同步的"大变动"判据。阈值是**没测过的猜测**,唯一的真实数据点:2026-11-19 GitHub copilot
# 列表 17→78 条,实际只多 766 个 IPv4 地址——所以不按条数或百分比卡,按地址量和实际影响卡。
SYNCED_GROUPS = ("Cloudflare", "GitHub")   # 有官方列表可自动同步;Anthropic 无官方列表,Google 是手选子集
SYNC_MAX_ADD_V4 = 16384         # 一次同步最多新增的 IPv4 地址数(一个 /18)
SYNC_MAX_ADD_V6_NETS = 16       # 一次同步最多新增的 IPv6 网段数
SYNC_MIN_KEEP_RATIO = 0.5       # 新列表与现有列表重合不足这个比例,按"疑似抓取不完整"处理

POLL_SECONDS = 2
NOTIFY_GAP = 4 * 60 * 60  # 直连拦截通知的最小间隔(秒)
CHECK_INTERVAL = 86400   # 每日检查
CHECK_RETRY = 3600       # 检查时网络不通(正是中断期间),一小时后重试

# 网段来源见文件头。Cloudflare: https://www.cloudflare.com/ips-v4 、ips-v6 (2026-10-28 抓取)
# Google: goog.json 子集(13 条 v4 + 4 条 v6,均在 goog.json 内,2026-10-28 核对)
# GitHub: api.github.com/meta 的 copilot 键(2026-10-28 抓取 17 条;2026-11-19 同步为官方当时的 78 条,
#         每日检查按集合逐条比对,必须与官方一致,不能合并网段)
GROUPS = {
    "Anthropic": (["160.79.104.0/21"], ["2607:6bc0::/32"]),
    "Cloudflare": (
        ["173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
         "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
         "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
         "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22"],
        ["2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
         "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32"]),
    "Google": (
        ["74.125.0.0/16", "108.177.0.0/17", "142.250.0.0/15", "172.217.0.0/16",
         "172.253.0.0/16", "173.194.0.0/16", "192.178.0.0/15", "209.85.128.0/17",
         "216.58.192.0/19", "216.239.32.0/19", "64.233.160.0/19", "66.249.64.0/19",
         "72.14.192.0/18"],
        ["2001:4860::/32", "2404:6800::/32", "2607:f8b0::/32", "2a00:1450::/32"]),
    "GitHub": (
        ["192.30.252.0/22", "185.199.108.0/22", "140.82.112.0/20", "143.55.64.0/20",
         "20.85.130.105/32", "4.237.22.41/32", "4.228.31.153/32", "4.249.131.160/32",
         "20.199.39.224/32", "52.175.140.176/32", "52.140.63.241/32", "4.225.11.192/32",
         "20.250.119.64/32", "138.91.182.224/32", "13.107.5.93/32", "4.149.173.80/28",
         "4.158.254.48/28", "4.159.108.160/28", "4.159.197.192/28", "4.163.8.144/28",
         "4.172.7.153/32", "4.186.157.192/28", "4.187.247.160/28", "4.195.217.80/28",
         "4.196.32.112/28", "4.207.215.240/28", "4.208.26.201/32", "4.209.111.112/28",
         "4.209.112.0/28", "4.225.187.240/28", "4.225.189.240/28", "4.234.31.32/28",
         "4.234.31.128/28", "4.234.47.112/28", "4.236.95.112/28", "20.6.7.16/28",
         "20.26.58.32/28", "20.26.68.64/28", "20.26.156.217/32", "20.27.163.208/28",
         "20.27.177.121/32", "20.29.134.26/32", "20.87.245.9/32", "20.169.109.160/28",
         "20.172.24.160/28", "20.200.245.249/32", "20.205.243.169/32", "20.207.73.89/32",
         "20.208.89.80/28", "20.217.135.9/32", "20.233.83.153/32", "20.247.166.64/28",
         "40.121.125.32/28", "40.121.125.128/28", "40.121.125.144/28", "40.121.125.160/28",
         "40.121.125.176/28", "40.121.125.192/28", "40.121.125.208/28", "48.200.82.112/28",
         "48.202.10.80/28", "48.202.91.176/28", "48.202.248.32/32", "48.204.201.0/32",
         "57.155.223.240/28", "57.166.80.144/28", "74.161.79.192/28", "135.235.149.144/28",
         "172.130.18.192/28", "172.130.45.112/28", "172.130.153.16/28",
         "172.130.201.80/28", "172.139.64.112/28", "172.182.252.128/32",
         "172.194.155.208/28", "172.194.218.192/28"],
        ["2a0a:a440::/29", "2606:50c0::/32"]),
}
BUILTIN_V4 = [n for v4, _ in GROUPS.values() for n in v4]
BUILTIN_V6 = [n for _, v6 in GROUPS.values() for n in v6]
GROUP_SERVICES = {"Anthropic": "Claude", "Cloudflare": "OpenAI、Grok、Perplexity、Copilot 网页版",
                  "Google": "Gemini", "GitHub": "GitHub Copilot"}
ALIAS_EXACT = {"claude": "Anthropic", "anthropic": "Anthropic", "gemini": "Google", "github": "GitHub"}
ALIAS_SHARED = {"openai": "Cloudflare", "chatgpt": "Cloudflare", "grok": "Cloudflare",
                "perplexity": "Cloudflare"}

AI_DOMAINS = {
    "Anthropic": ["claude.ai", "api.anthropic.com", "console.anthropic.com",
                  "www.anthropic.com", "claude.com"],
    "OpenAI": ["chatgpt.com", "chat.openai.com", "api.openai.com", "auth.openai.com",
               "cdn.oaistatic.com", "platform.openai.com"],
    "Gemini": ["gemini.google.com", "aistudio.google.com", "generativelanguage.googleapis.com",
               "ai.google.dev", "notebooklm.google.com"],
    "Copilot": ["copilot.microsoft.com", "api.githubcopilot.com",
                "api.individual.githubcopilot.com", "copilot-proxy.githubusercontent.com"],
    "Grok": ["grok.com", "x.ai", "api.x.ai", "accounts.x.ai"],
    "Perplexity": ["perplexity.ai", "www.perplexity.ai", "api.perplexity.ai"],
}
UA = {"user-agent": "Mozilla/5.0 ai_guard"}


def log(msg):
    print("%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


_warned = set()


def warn_once(msg):
    if msg not in _warned:
        _warned.add(msg)
        log(msg)


def default_config(groups_enabled=True):
    return {"groups": {n: groups_enabled for n in GROUPS}, "exclude": [], "extra": [],
            "paused": False, "paused_until": None}


def clean_nets(items, what):
    out = []
    for x in items:
        try:
            out.append(str(ipaddress.ip_network(x, strict=False)))
        except ValueError:
            warn_once("配置里的%s「%s」不是合法网段,已忽略" % (what, x))
    return out


def config_profile():
    try:
        with open(PLIST, "rb") as f:
            job = plistlib.load(f)
    except FileNotFoundError:
        return CONFIG_FILE, True
    if APP_SOCKET_NAME not in job.get("Sockets", {}):
        return CONFIG_FILE, True
    # Existing App installs keep their recorded settings. New ones have their own
    # profile, so old standalone settings cannot enable rules on first use.
    separate = job.get("EnvironmentVariables", {}).get(APP_PROFILE_KEY) == "1"
    return (APP_CONFIG_FILE if separate else CONFIG_FILE), False


def load_config():
    """读当前安装方式的配置；App 防护没有有效设置时默认关闭。"""
    path, groups_enabled = config_profile()
    cfg = default_config(groups_enabled)
    try:
        with open(path) as f:
            data = json.load(f)
        for k in cfg:
            if k in data:
                cfg[k] = data[k]
        cfg["groups"] = {n: bool(cfg["groups"].get(n, groups_enabled)) for n in GROUPS}
        cfg["exclude"] = clean_nets(cfg["exclude"], "排除项")
        cfg["extra"] = clean_nets(cfg["extra"], "自定义封锁")
        cfg["paused"] = bool(cfg["paused"])
        if cfg["paused_until"] is not None:
            cfg["paused_until"] = float(cfg["paused_until"])
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError, TypeError) as e:
        warn_once("配置文件读取失败,按默认配置处理:%s" % e)
        cfg = default_config(groups_enabled)
    return cfg


def save_config(cfg):
    path, _ = config_profile()
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def is_paused(cfg, now):
    return cfg["paused"] and (cfg["paused_until"] is None or now < cfg["paused_until"])


def subtract(nets, ex):
    """从网段列表里挖掉 ex;在 Python 里算好再交给 pf,不依赖 pf 表的否定语法。"""
    res = []
    for n in nets:
        if not n.overlaps(ex):
            res.append(n)
        elif ex.supernet_of(n):
            continue
        else:
            res.extend(n.address_exclude(ex))
    return res


def load_sync():
    """已同步的官方列表:{组: {"v4": [...], "v6": [...]}}。文件不存在或坏了按空处理(用内置快照)。"""
    try:
        with open(SYNC_FILE) as f:
            raw = json.load(f)
        return {g: {"v4": clean_nets(v["v4"], g + " 已同步网段"), "v6": clean_nets(v["v6"], g + " 已同步网段")}
                for g, v in raw.items() if g in SYNCED_GROUPS}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        warn_once("同步状态文件读取失败,按内置快照处理:%s" % e)
        return {}


def save_sync(sync):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)
    tmp = SYNC_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sync, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o644)
    os.replace(tmp, SYNC_FILE)


def group_nets(name, sync=None):
    """某组当前生效的 (v4, v6) 网段:同步过就用同步结果,否则用内置快照。"""
    sync = load_sync() if sync is None else sync
    v4, v6 = sync.get(name, {}).get("v4"), sync.get(name, {}).get("v6")
    if v4 is None:
        v4, v6 = GROUPS[name]
    return list(v4), list(v6)


def effective_nets(cfg=None, sync=None):
    """当前配置下真正要封的网段:开启的组 + 自定义,再挖掉排除项。返回 (v4 列表, v6 列表),元素为字符串。"""
    cfg = cfg or load_config()
    sync = load_sync() if sync is None else sync
    blocked = {4: [], 6: []}
    for name in GROUPS:
        if cfg["groups"].get(name, True):
            v4, v6 = group_nets(name, sync)
            for n in v4 + v6:
                net = ipaddress.ip_network(n)
                blocked[net.version].append(net)
    for n in cfg["extra"]:
        net = ipaddress.ip_network(n)
        blocked[net.version].append(net)
    ex = [ipaddress.ip_network(n) for n in cfg["exclude"]]
    out = {}
    for ver in (4, 6):
        nets = list(ipaddress.collapse_addresses(blocked[ver]))
        for e in (x for x in ex if x.version == ver):
            nets = subtract(nets, e)
        out[ver] = [str(n) for n in nets]
    return out[4], out[6]


def has_nets(cfg):
    return any(effective_nets(cfg))


def physical_ifaces():
    """硬件端口里的 en* 网卡(Wi-Fi、网线、雷电网卡);Clash 的 utun 不在其中。"""
    out = run(["networksetup", "-listallhardwareports"]).stdout
    devs = [ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("Device:")]
    devs = [d for d in devs if d.startswith("en")]
    return devs or ["en0"]


def default_iface():
    """默认路由所在网卡(本机当前真正上网的那块);读不到就退回第一块硬件网卡。"""
    for ln in run(["route", "-n", "get", "default"]).stdout.splitlines():
        if ln.strip().startswith("interface:"):
            name = ln.split(":", 1)[1].strip()
            if name.startswith("en"):
                return name
    return physical_ifaces()[0]


def build_rules(cfg=None, sync=None, log_blocks=True):
    v4, v6 = effective_nets(cfg, sync)
    ifs = " ".join(physical_ifaces())
    lines = ["# ai-guard: 物理网卡上禁止直连 AI 服务网段(代理正常时这些包只走 utun,此规则不命中)"]
    if v4:
        lines.append("table <ai_v4> const { %s }" % ", ".join(v4))
    if v6:
        lines.append("table <ai_v6> const { %s }" % ", ".join(v6))
    rule = "block return out"
    if log_blocks:
        rule += " log (to %s)" % PFLOG_INTERFACE
    if v4:
        lines.append("%s quick on { %s } inet to <ai_v4>" % (rule, ifs))
    if v6:
        lines.append("%s quick on { %s } inet6 to <ai_v6>" % (rule, ifs))
    return "\n".join(lines + [""])


def write_rules(cfg=None, sync=None, log_blocks=True):
    f = tempfile.NamedTemporaryFile("w", suffix=".pf", delete=False)
    f.write(build_rules(cfg, sync, log_blocks))
    f.close()
    return f.name


def pf(*args, check=True):
    r = run(["pfctl", *args])
    if check and r.returncode != 0:
        sys.exit("pfctl %s 失败:\n%s" % (" ".join(args), r.stderr.strip()))
    return r


def pf_enabled():
    return "Status: Enabled" in pf("-s", "info", check=False).stdout


def ensure_pf_enabled():
    """pf 没启用才启用,并记下引用 token;别人已启用就不动(remove 时也就不会去关别人的)。"""
    if pf_enabled():
        return
    out = pf("-E").stderr  # "Token : 123..." 打印在 stderr
    token = next((l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("Token")), "")
    with open(TOKEN_FILE, "w") as f:
        f.write(token)


def ensure_block_log_interface():
    command = ["/sbin/ifconfig", PFLOG_INTERFACE]
    if run(command).returncode != 0:
        result = run(command + ["create"])
        if result.returncode != 0:
            warn_once("无法创建拦截日志接口:%s" % result.stderr.strip())
            return False
        with open(PFLOG_OWNER, "w"):
            pass
    if not os.path.exists(PFLOG_OWNER):
        warn_once("拦截日志接口 %s 已被其他服务使用" % PFLOG_INTERFACE)
        return False
    return run(command + ["up"]).returncode == 0


_BLOCK_PACKET = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) "
    r"rule \d+\.ai-guard\.\d+/\d+\([^)]+\): block out on ([a-z][a-z0-9]*): "
    r"(?:IP6? )?(\S+) > (\S+): ([\w-]+)"
)


def block_log_entry(line):
    match = _BLOCK_PACKET.match(line)
    if not match:
        return None
    ts, iface, source, target, protocol = match.groups()
    protocol = protocol.lower()
    source_port = dest_port = None
    if protocol in ("tcp", "udp", "sctp"):
        _, _, source_port = source.rpartition(".")
        target, _, dest_port = target.rpartition(".")
        if not (source_port.isdecimal() and dest_port.isdecimal()):
            return None
    try:
        address = str(ipaddress.ip_address(target))
    except ValueError:
        return None
    return json.dumps({"time": ts, "interface": iface, "protocol": protocol,
                       "source_port": int(source_port) if source_port else None,
                       "destination": address, "port": int(dest_port) if dest_port else None})


def watch_block_log(stop=None, prepare=ensure_block_log_interface):
    logger = logging.Logger("ai-guard-blocks")
    while stop is None or not stop.is_set():
        try:
            if prepare():
                os.makedirs(BLOCK_LOG_DIR, mode=0o700, exist_ok=True)
                path = os.path.join(BLOCK_LOG_DIR, "blocked.log")
                handler = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
                logger.addHandler(handler)
                try:
                    with subprocess.Popen(
                        ["/usr/sbin/tcpdump", "-i", PFLOG_INTERFACE, "-nn", "-e", "-q", "-l", "-tttt", "-s", "256"],
                        stdout=subprocess.PIPE, text=True,
                    ) as capture:
                        for line in capture.stdout:
                            event = block_log_entry(line)
                            if event:
                                logger.warning(event)
                    log("拦截日志采集进程退出，将重试")
                finally:
                    logger.removeHandler(handler)
                    handler.close()
        except OSError as error:
            warn_once("拦截日志采集失败:%s" % error)
        if stop is None:
            time.sleep(30)
        else:
            stop.wait(30)


def apply_rules(cfg=None):
    """按配置装规则;暂停中或没有任何要封的网段时只清空锚点,不装规则。"""
    cfg = cfg or load_config()
    if is_paused(cfg, time.time()) or not has_nets(cfg):
        pf("-a", ANCHOR, "-F", "rules", check=False)
        pf("-a", ANCHOR, "-F", "Tables", check=False)
        return
    try:
        log_blocks = ensure_block_log_interface()
    except OSError as error:
        warn_once("拦截日志接口初始化失败:%s" % error)
        log_blocks = False
    path = write_rules(cfg, log_blocks=log_blocks)
    try:
        pf("-a", ANCHOR, "-f", path)
    finally:
        os.unlink(path)
    ensure_pf_enabled()


def anchor_has_rules():
    return bool(pf("-a", ANCHOR, "-sr", check=False).stdout.strip())


def parse_packets(text):
    """把 pfctl -sr -v 输出里各条规则的 Packets 计数加总。"""
    return sum(int(n) for n in re.findall(r"Packets:\s*(\d+)", text))


def anchor_packets():
    return parse_packets(pf("-a", ANCHOR, "-sr", "-v", check=False).stdout)


def notify(msg, title="翻墙可能已中断", uid=None):
    msg, title = msg.replace('"', "'"), title.replace('"', "'")
    script = 'display notification "%s" with title "%s" sound name "Basso"' % (msg, title)
    cmd = ["/usr/bin/osascript", "-e", script]
    if uid is not None and os.geteuid() == 0:
        cmd = ["/bin/launchctl", "asuser", str(uid)] + cmd  # root 进程把通知送进用户会话
    try:
        r = run(cmd, timeout=10)
        if r.returncode != 0:
            log("通知发送失败:%s" % r.stderr.strip())
    except Exception as e:  # noqa: BLE001
        log("通知发送异常:%s" % e)


def fetch(url, tmo=8):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=tmo).read().decode()


def doh(name, rtype):
    req = urllib.request.Request("https://1.1.1.1/dns-query?name=%s&type=%s" % (name, rtype),
                                 headers={"accept": "application/dns-json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.load(resp)
    code = 1 if rtype == "A" else 28
    return [a["data"] for a in data.get("Answer", []) if a.get("type") == code]


def fetch_official(group, fetch_fn=None):
    """抓某组的官方列表,返回 (v4 列表, v6 列表);抓取或格式失败抛异常。"""
    fetch_fn = fetch_fn or fetch
    if group == "Cloudflare":
        return (fetch_fn("https://www.cloudflare.com/ips-v4").split(),
                fetch_fn("https://www.cloudflare.com/ips-v6").split())
    if group == "GitHub":
        items = json.loads(fetch_fn("https://api.github.com/meta"))["copilot"]
        return [n for n in items if ":" not in n], [n for n in items if ":" in n]
    raise ValueError("没有官方列表来源:%s" % group)


def addr_is_public(a):
    """可路由的公网地址。Python 的 is_global 对多播(224.0.0.0/4)也返回真,所以要额外排除。"""
    return (a.is_global and not (a.is_multicast or a.is_reserved or a.is_unspecified
                                 or a.is_loopback or a.is_link_local))


def net_key(x):
    n = ipaddress.ip_network(x)
    return (n.version, int(n.network_address), n.prefixlen)


def plan_group_sync(official_v4, official_v6, cur_v4, cur_v6, peers=(), exclude=()):
    """比较官方新列表与现有列表,按"实际影响"判断是不是大变动。纯函数,不读写任何状态。
    返回 {"problems": [说明文字], "added", "removed", "new_v4", "new_v6"};problems 为空 = 可以自动应用。"""
    problems = []
    parsed = {4: [], 6: []}
    invalid = []
    for fam, items in ((4, official_v4), (6, official_v6)):
        for x in items:
            try:
                net = ipaddress.ip_network(x, strict=False)
            except ValueError:
                invalid.append(str(x))
                continue
            if net.version != fam:
                invalid.append(str(x))
                continue
            parsed[fam].append(net)
    if invalid:
        problems.append("官方列表里有无法解析的条目:%s" % ", ".join(invalid[:3]))
    if not parsed[4]:
        problems.append("官方列表里没有 IPv4 网段(可能抓取不完整)")
    if cur_v6 and not parsed[6]:
        problems.append("官方列表里没有 IPv6 网段,而此前有")
    new_all = sorted({str(n) for n in parsed[4] + parsed[6]}, key=net_key)
    cur, off = set(cur_v4) | set(cur_v6), set(new_all)
    if cur and len(off & cur) < SYNC_MIN_KEEP_RATIO * len(cur):
        problems.append("官方新列表与现有列表重合不足 %d%%,疑似抓取不完整" % int(SYNC_MIN_KEEP_RATIO * 100))
    added = sorted(off - cur, key=net_key)
    removed = sorted(cur - off, key=net_key)
    add_nets = [ipaddress.ip_network(n) for n in added]
    for n in add_nets:
        minp = MIN_PREFIX_V4 if n.version == 4 else MIN_PREFIX_V6
        if n.prefixlen < minp:
            problems.append("新增网段 %s 太宽(IPv%d 最宽允许 /%d)" % (n, n.version, minp))
        if not (addr_is_public(n.network_address) and addr_is_public(n[-1])):
            problems.append("新增网段 %s 不是公网地址" % n)
    add4 = sum(n.num_addresses for n in add_nets if n.version == 4)
    if add4 > SYNC_MAX_ADD_V4:
        problems.append("新增 IPv4 地址 %d 个,超过一次同步的上限 %d" % (add4, SYNC_MAX_ADD_V4))
    add6 = sum(1 for n in add_nets if n.version == 6)
    if add6 > SYNC_MAX_ADD_V6_NETS:
        problems.append("新增 IPv6 网段 %d 条,超过一次同步的上限 %d" % (add6, SYNC_MAX_ADD_V6_NETS))
    ex = [ipaddress.ip_network(x) for x in exclude]
    for proto, local, foreign, ip in peers:
        if any(ip in n for n in add_nets) and not any(ip in e for e in ex):
            problems.append("新增网段会封掉当前经物理网卡的活动连接 %s(若是代理节点请先 exclude 它)" % foreign)
            break
    return {"problems": problems, "added": added, "removed": removed,
            "new_v4": [str(n) for n in sorted(parsed[4], key=net_key)],
            "new_v6": [str(n) for n in sorted(parsed[6], key=net_key)]}


def sync_groups(cfg, fetch_fn=None, peers_fn=None, apply_fn=None, syntax_fn=None, dry_run=False):
    """同步各组官方列表。返回事件列表 {"group", "kind": applied|held|unchanged|fetch_failed|
    rules_invalid|apply_failed, ...}。dry_run:只算不写、不应用、不需要 root。
    规则语法检查不过或应用失败都会回退,不让"状态文件已变、内核规则没变"。"""
    old = load_sync()
    new = {g: dict(v) for g, v in old.items()}
    _, peers = (peers_fn or physical_peers)()
    events, rules_changed = [], False
    for g in SYNCED_GROUPS:
        cur_v4, cur_v6 = group_nets(g, old)
        try:
            off4, off6 = fetch_official(g, fetch_fn)
        except Exception as e:  # noqa: BLE001
            events.append({"group": g, "kind": "fetch_failed", "error": str(e)})
            continue
        plan = plan_group_sync(off4, off6, cur_v4, cur_v6, peers, cfg["exclude"])
        if plan["problems"]:
            events.append({"group": g, "kind": "held", "problems": plan["problems"],
                           "added_nets": plan["added"][:20], "removed_nets": plan["removed"][:20]})
            continue
        first = g not in old
        if not plan["added"] and not plan["removed"] and not first:
            events.append({"group": g, "kind": "unchanged"})
            continue
        new[g] = {"v4": plan["new_v4"], "v6": plan["new_v6"]}
        rules_changed = rules_changed or bool(plan["added"] or plan["removed"])   # 首次登记且与快照相同:只记状态
        events.append({"group": g, "kind": "applied", "added": len(plan["added"]), "removed": len(plan["removed"]),
                       "added_nets": plan["added"][:20], "removed_nets": plan["removed"][:20]})
    if new != old and not dry_run:
        if rules_changed:
            ok, err = (syntax_fn or check_rules_syntax)(cfg, new)
            if not ok:
                return events + [{"group": "*", "kind": "rules_invalid", "error": err}]
        save_sync(new)
        if rules_changed:
            try:
                (apply_fn or apply_rules)()
            except (Exception, SystemExit) as e:  # noqa: BLE001  pf() 失败时是 sys.exit
                save_sync(old)
                return events + [{"group": "*", "kind": "apply_failed", "error": str(e) or "应用规则失败"}]
    return events


def describe_sync_event(ev):
    g, k = ev["group"], ev["kind"]
    if k == "unchanged":
        return "%s:官方列表无变化" % g
    if k == "fetch_failed":
        return "%s:抓取官方列表失败,保持现状(%s)" % (g, ev["error"])
    if k == "applied":
        return "%s:已同步,新增 %d 段、官方下架 %d 段" % (g, ev["added"], ev["removed"])
    if k == "held":
        return "%s:大变动,未自动应用——%s" % (g, ";".join(ev["problems"]))
    return "同步未生效(%s):%s" % ("规则语法检查未通过" if k == "rules_invalid" else "应用规则失败,已回退", ev["error"])


def list_gaps():
    """与官方列表比对;返回 (消息列表, 缺口数)。抓取失败只提示,不算缺口。
    Cloudflare/GitHub 比的是"当前生效的列表";正常情况下每日检查已先同步过,有差异就说明是被"大变动"判据挡下了。"""
    msgs, gaps = [], 0
    for g in SYNCED_GROUPS:
        cur_v4, cur_v6 = group_nets(g)
        try:
            off4, off6 = fetch_official(g)
        except Exception as e:  # noqa: BLE001
            msgs.append("%s 官方列表抓取失败:%s" % (g, e))
            continue
        diff = (set(off4) | set(off6)) ^ (set(cur_v4) | set(cur_v6))
        msgs.append("%s 官方列表:%s" % (g, "与当前生效一致" if not diff else
                    "有差异 %d 处(每日检查按判据自动同步;没同步成功说明被判为大变动,见日志;可 ai-guard sync --dry-run 查看)" % len(diff)))
        gaps += bool(diff)
    try:
        goog = json.loads(fetch("https://www.gstatic.com/ipranges/goog.json"))
        listed = {p.get("ipv4Prefix") or p.get("ipv6Prefix") for p in goog["prefixes"]}
        gone = [n for n in GROUPS["Google"][0] + GROUPS["Google"][1] if n not in listed]
        msgs.append("Google 子集:%s" % ("仍全部在官方 goog.json 内" if not gone else "已不在官方列表 " + " ".join(gone)))
        gaps += bool(gone)
    except Exception as e:  # noqa: BLE001
        msgs.append("Google goog.json 抓取失败:%s" % e)
    return msgs, gaps


def run_check(verbose=False):
    """返回 (缺口描述列表, 解析失败数, 解析成功的 IP 数)。只读,不改任何规则。"""
    cfg = load_config()
    sync = load_sync()
    nets = [ipaddress.ip_network(n) for name in GROUPS for n in sum(group_nets(name, sync), [])]
    nets += [ipaddress.ip_network(n) for n in cfg["extra"]]
    excl = [ipaddress.ip_network(n) for n in cfg["exclude"]]
    gaps, failed, total, streak = [], 0, 0, 0
    for group, domains in AI_DOMAINS.items():
        for d in domains:
            for rtype in ("A", "AAAA"):
                try:
                    ips = doh(d, rtype)
                    streak = 0
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    streak += 1
                    if verbose:
                        print("解析失败 %s %s: %s" % (d, rtype, e))
                    if streak >= 3:
                        return gaps, failed, total
                    continue
                total += len(ips)
                for ip in ips:
                    addr = ipaddress.ip_address(ip)
                    excluded = any(addr in n for n in excl)
                    covered = excluded or any(addr in n for n in nets)
                    if verbose:
                        label = "已排除" if excluded else ("已覆盖" if covered else "** 未覆盖 **")
                        print("%-10s %-36s %-4s %-40s %s" % (group, d, rtype, ip, label))
                    if not covered:
                        gaps.append("%s %s 解析到未覆盖的 %s" % (group, d, ip))
    msgs, _ = list_gaps()
    for m in msgs:
        if verbose:
            print(m)
        if "有差异" in m or "已不在" in m:
            gaps.append(m)
    return gaps, failed, total


def check_rules_syntax(cfg=None, sync=None):
    """用 pfctl -n 检查按给定状态生成的规则语法,不改系统。返回 (是否通过, 错误文本)。"""
    path = write_rules(cfg, sync)
    try:
        r = pf("-n", "-a", ANCHOR, "-f", path, check=False)
    finally:
        os.unlink(path)
    err = "\n".join(l for l in r.stderr.splitlines()
                    if "flushing of rules" not in l and "main ruleset" not in l
                    and "/etc/pf.conf" not in l and l.strip())
    return r.returncode == 0 and not err, err


def cmd_rules():
    cfg = load_config()
    print(build_rules(cfg) if has_nets(cfg) else "(当前配置下没有要封的网段,不会装任何规则)")
    if not has_nets(cfg):
        return 0
    ok, err = check_rules_syntax(cfg)
    print("语法检查:", "通过" if ok else "失败\n" + err)
    print("网卡:", " ".join(physical_ifaces()))
    return 0 if ok else 1


def cmd_check():
    gaps, failed, total = run_check(verbose=True)
    print("共解析到 %d 个 IP,解析失败 %d 次,缺口 %d 项" % (total, failed, len(gaps)))
    for g in gaps:
        print("缺口:", g)
    return 1 if gaps else 0


def probe(ip, port, ifname, tmo=3.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(tmo)
    s.setsockopt(socket.IPPROTO_IP, 25, socket.if_nametoindex(ifname))  # IP_BOUND_IF,绕过 utun
    try:
        s.connect((ip, port))
        return "连通"
    except ConnectionRefusedError:
        return "被拒绝(RST)"
    except socket.timeout:
        return "超时"
    except OSError as e:
        return "错误:%s" % e
    finally:
        s.close()


def local_ips(ifaces):
    ips = set()
    for i in ifaces:
        for ln in run(["ifconfig", i]).stdout.splitlines():
            p = ln.split()
            if len(p) >= 2 and p[0] in ("inet", "inet6"):
                ips.add(p[1].split("%")[0])
    return ips


def physical_peers():
    """当前经物理网卡的活动连接。返回 (非回环连接总数, [(协议, 本地, 对端, 对端IP对象)])。
    只看 ESTABLISHED/SYN 状态的 TCP 与已连接 UDP,是时间点快照。"""
    mine = local_ips(physical_ifaces())
    total = 0
    peers = []
    for ln in run(["netstat", "-an"]).stdout.splitlines():
        p = ln.split()
        if len(p) < 5 or not p[0].startswith(("tcp", "udp")) or p[4] == "*.*":
            continue
        if p[0].startswith("tcp") and (len(p) < 6 or p[5] not in ("ESTABLISHED", "SYN_SENT", "SYN_RCVD")):
            continue  # TIME_WAIT 等是已关闭连接的残留(含本脚本自己的探测),不代表当前在用
        try:
            f = ipaddress.ip_address(p[4].rsplit(".", 1)[0].split("%")[0])
        except ValueError:
            continue
        if f.is_loopback or f.is_multicast:
            continue
        total += 1
        if p[3].rsplit(".", 1)[0].split("%")[0] in mine:
            peers.append((p[0], p[3], p[4], f))
    return total, peers


def blocked_hits(v4, v6, peers):
    nets = [ipaddress.ip_network(n) for n in v4 + v6]
    return [(a, b, c) for a, b, c, f in peers if any(f in n for n in nets)]


def collateral():
    """经物理网卡的活动连接里,有多少落在当前生效的封锁网段内(应为 0)。"""
    v4, v6 = effective_nets()
    total, peers = physical_peers()
    return total, len(peers), blocked_hits(v4, v6, peers)


def cmd_selftest():
    all_nets = [ipaddress.ip_network(n) for n in BUILTIN_V4 + BUILTIN_V6]
    for ip in ("160.79.104.10", "104.18.32.47", "142.251.157.2", "140.82.114.22",
               "2607:6bc0::10", "2404:6800:400a:1007::65"):  # 内置阳性对照:这些必须命中
        assert any(ipaddress.ip_address(ip) in n for n in all_nets), "网段表漏了 " + ip
    cfg = load_config()
    v4, v6 = effective_nets(cfg)
    blocked = [ipaddress.ip_network(n) for n in v4 + v6]
    ifname = default_iface()
    # 误伤检查必须在下面的探测之前做:探测本身会在物理网卡上留下去 AI 网段的连接
    total, phys, hits = collateral()
    print("误伤检查:非回环连接 %d 条,其中经物理网卡 %d 条,落在封锁网段内 %d 条(应为 0)" % (total, phys, len(hits)))
    for h in hits:
        print("  命中:", h)
    print("网卡 %s(绕过 Clash 虚拟网卡);网段表阳性对照通过" % ifname)
    if is_paused(cfg, time.time()):
        print("注意:当前处于暂停,下面的 AI 目标不会被拦截")
    print("对照  223.5.5.5:443(国内,应当通): ", probe("223.5.5.5", 443, ifname))
    for label, ip in (("Anthropic", "160.79.104.10"), ("Cloudflare/OpenAI", "104.18.32.47"),
                      ("Google/Gemini", "142.251.157.2"), ("GitHub/Copilot", "140.82.114.22")):
        want = "被拒绝" if any(ipaddress.ip_address(ip) in n for n in blocked) and not is_paused(cfg, time.time()) \
            else "不拦(该组已关、已排除或暂停中)"
        print("目标  %s:443(%s,应%s): %s" % (ip, label, want, probe(ip, 443, ifname)))
    return 1 if hits else 0


def fmt_remaining(cfg, now):
    if not cfg["paused"]:
        return "否"
    if cfg["paused_until"] is None:
        return "是(永久,直到 resume)"
    left = int(cfg["paused_until"] - now)
    return "是(%d 分 %d 秒后自动恢复)" % (left // 60, left % 60) if left > 0 else "已到期,等后台自动恢复"


def cmd_list():
    cfg = load_config()
    now = time.time()
    print("覆盖组(按网段开关;同一网段内的服务不能单独放开):")
    sync = load_sync()
    for n in GROUPS:
        v4, v6 = group_nets(n, sync)
        mark = "" if n not in SYNCED_GROUPS else ("  [已自动同步官方列表]" if n in sync else "  [内置快照,尚未同步]")
        print("  %-11s %s  %2d 段  %s%s" % (n, "开" if cfg["groups"][n] else "关", len(v4) + len(v6), GROUP_SERVICES[n], mark))
    print("自定义封锁:", "、".join(cfg["extra"]) or "(无)")
    print("排除:", "、".join(cfg["exclude"]) or "(无)")
    print("暂停:", fmt_remaining(cfg, now))
    v4, v6 = effective_nets(cfg)
    print("当前生效:%d 段 IPv4 + %d 段 IPv6" % (len(v4), len(v6)))
    return 0


def resolve_group(name):
    key = name.lower()
    for g in GROUPS:
        if g.lower() == key:
            return g
    if key in ALIAS_EXACT:
        return ALIAS_EXACT[key]
    if key in ALIAS_SHARED:
        sys.exit("「%s」没有单独的开关:%s 网段同时承载 %s,放开会一起放开。要这样做请用组名:%s"
                 % (name, ALIAS_SHARED[key], GROUP_SERVICES[ALIAS_SHARED[key]], ALIAS_SHARED[key]))
    if key == "copilot":
        sys.exit("Copilot 分两处:GitHub Copilot 在 GitHub 组;Microsoft Copilot 网页版在 Cloudflare 组(与 OpenAI 等共用)。请用组名。")
    sys.exit("未知的组「%s」。可用:%s" % (name, "、".join(GROUPS)))


def parse_one_net(args, usage):
    if len(args) != 1:
        sys.exit("用法:%s" % usage)
    try:
        return ipaddress.ip_network(args[0], strict=False)
    except ValueError:
        sys.exit("不是合法的 IP 或网段:%s" % args[0])


def refuse_if_cuts_active(cfg):
    """会扩大封锁范围的改动(开组/加网段/取消排除):若会切断当前经物理网卡的活动连接就拒绝。"""
    v4, v6 = effective_nets(cfg)
    _, peers = physical_peers()
    hits = blocked_hits(v4, v6, peers)
    if hits:
        print("拒绝:这个改动会封掉当前经物理网卡的活动连接:")
        for proto, local, foreign in hits[:10]:
            print("  %s %s -> %s" % (proto, local, foreign))
        print("如果其中有代理节点,先 exclude 它的 IP 再重试;不是你要封的就不要做这个改动。")
        sys.exit(2)


def commit(cfg, what):
    save_config(cfg)
    apply_rules(cfg)
    v4, v6 = effective_nets(cfg)
    print("%s。当前生效 %d 段 IPv4 + %d 段 IPv6%s" % (what, len(v4), len(v6),
          "(处于暂停,恢复后才拦截)" if is_paused(cfg, time.time()) else ""))
    return 0


def set_group(args, on):
    need_root()
    if len(args) != 1:
        sys.exit("用法:ai-guard %s <组>   组:%s" % ("enable" if on else "disable", "、".join(GROUPS)))
    g = resolve_group(args[0])
    cfg = load_config()
    if cfg["groups"][g] == on:
        print("%s 本来就是%s的" % (g, "开启" if on else "关闭"))
        return 0
    cfg["groups"][g] = on
    if on:
        refuse_if_cuts_active(cfg)
    return commit(cfg, "已%s %s(%s)" % ("开启" if on else "关闭", g, GROUP_SERVICES[g]))


def cmd_enable(args):
    return set_group(args, True)


def cmd_disable(args):
    return set_group(args, False)


def cmd_exclude(args):
    need_root()
    net = parse_one_net(args, "ai-guard exclude <IP或网段>")
    cfg = load_config()
    if str(net) in cfg["exclude"]:
        print("%s 已在排除表里" % net)
        return 0
    cfg["exclude"].append(str(net))
    return commit(cfg, "已排除 %s(不再封它)" % net)


def cmd_unexclude(args):
    need_root()
    net = parse_one_net(args, "ai-guard unexclude <IP或网段>")
    cfg = load_config()
    if str(net) not in cfg["exclude"]:
        print("%s 不在排除表里" % net)
        return 0
    cfg["exclude"].remove(str(net))
    refuse_if_cuts_active(cfg)
    return commit(cfg, "已取消排除 %s" % net)


def cmd_add(args):
    need_root()
    net = parse_one_net(args, "ai-guard add <网段>")
    if net.is_private or net.is_loopback or net.is_link_local or net.is_multicast or net.is_unspecified:
        sys.exit("拒绝:%s 是内网/回环/本地链路/组播地址,不能封" % net)
    minp = MIN_PREFIX_V4 if net.version == 4 else MIN_PREFIX_V6
    if net.prefixlen < minp:
        sys.exit("拒绝:%s 太宽(IPv%d 最宽允许 /%d),会误伤大量无关网站" % (net, net.version, minp))
    cfg = load_config()
    if str(net) in cfg["extra"]:
        print("%s 已在自定义封锁里" % net)
        return 0
    cfg["extra"].append(str(net))
    refuse_if_cuts_active(cfg)
    return commit(cfg, "已加入自定义封锁 %s" % net)


def cmd_del(args):
    need_root()
    net = parse_one_net(args, "ai-guard del <网段>")
    cfg = load_config()
    if str(net) not in cfg["extra"]:
        print("%s 不在自定义封锁里(内置组里的网段请用 disable 或 exclude)" % net)
        return 0
    cfg["extra"].remove(str(net))
    return commit(cfg, "已取消自定义封锁 %s" % net)


def cmd_sync(args):
    if args not in ([], ["--dry-run"]):
        sys.exit("用法:ai-guard sync [--dry-run]")
    dry = bool(args)
    if not dry:
        need_root()
    events = sync_groups(load_config(), dry_run=dry)
    for ev in events:
        print(describe_sync_event(ev))
        for n in ev.get("added_nets", []):
            print("    + " + n)
        for n in ev.get("removed_nets", []):
            print("    - " + n)
    if dry:
        print("(dry-run:只显示,没有改动任何东西)")
    return 1 if any(ev["kind"] in ("held", "rules_invalid", "apply_failed") for ev in events) else 0


def cmd_pause(args):
    need_root()
    if len(args) > 1:
        sys.exit("用法:ai-guard pause [分钟|forever]")
    cfg = load_config()
    cfg["paused"] = True
    if args and args[0] == "forever":
        cfg["paused_until"] = None
        when = "永久,直到你 resume"
    else:
        try:
            minutes = int(args[0]) if args else DEFAULT_PAUSE_MIN
            assert minutes > 0
        except (ValueError, AssertionError):
            sys.exit("分钟数要是正整数,或写 forever")
        cfg["paused_until"] = time.time() + minutes * 60
        when = "%d 分钟后自动恢复" % minutes
    save_config(cfg)
    apply_rules(cfg)
    print("已暂停拦截(%s)。暂停期间直连 AI 不会被拦,也不会弹通知。" % when)
    return 0


def do_resume():
    cfg = load_config()
    cfg["paused"] = False
    cfg["paused_until"] = None
    save_config(cfg)
    apply_rules(cfg)


def cmd_resume():
    need_root()
    do_resume()
    print("已恢复拦截。")
    return 0


def cmd_notify_test():
    notify("这是一条测试通知:如果你看到它,中断提示就能送达。", title="AI 兜底测试")
    print("已发送,请看屏幕右上角通知(或通知中心)。")
    return 0


def console_uid():
    try:
        return int(os.environ.get("SUDO_UID") or os.stat("/dev/console").st_uid)
    except (OSError, ValueError):
        return 501


def need_root():
    if os.geteuid() != 0:
        sys.exit("需要 root:sudo python3 -I %s %s" % (os.path.abspath(sys.argv[0]), sys.argv[1]))


def launchctl(*args):
    return run(["/bin/launchctl", *args])


def build_plist(uid):
    return {
        "Label": LABEL,
        "ProgramArguments": [PYTHON, "-I", INSTALLED_SCRIPT, "watch", "--uid", str(uid)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": LOG_FILE,
        "StandardErrorPath": LOG_FILE,
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
    }


def build_app_plist(uid):
    job = build_plist(uid)
    del job["RunAtLoad"], job["KeepAlive"]
    job["ProgramArguments"] = [PYTHON, "-I", INSTALLED_SCRIPT, "watch-app", str(uid)]
    job["EnvironmentVariables"][APP_PROFILE_KEY] = "1"
    job["Sockets"] = {APP_SOCKET_NAME: {
        "SockPathName": APP_SOCKET, "SockPathOwner": uid, "SockPathMode": 0o600,
    }}
    return job


def write_service_plist(job):
    with open(PLIST, "wb") as f:
        plistlib.dump(job, f)
    os.chown(PLIST, 0, 0)
    os.chmod(PLIST, 0o644)


def install_script():
    # The system job and administrator actions always use the root-owned copy.
    os.makedirs(INSTALL_DIR, mode=0o755, exist_ok=True)
    shutil.copy2(os.path.abspath(__file__), INSTALLED_SCRIPT)
    os.chown(INSTALL_DIR, 0, 0)
    os.chown(INSTALLED_SCRIPT, 0, 0)
    os.chmod(INSTALLED_SCRIPT, 0o755)
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)


def install_wrapper():
    """装 /usr/local/bin/ai-guard 短命令。已有同名的非本脚本文件就不覆盖。"""
    if os.path.exists(BIN_LINK) and BIN_MARK not in open(BIN_LINK).read():
        print("提示:%s 已存在且不是本脚本生成的,未覆盖,ai-guard 短命令不可用" % BIN_LINK)
        return
    os.makedirs(os.path.dirname(BIN_LINK), mode=0o755, exist_ok=True)
    with open(BIN_LINK, "w") as f:
        f.write('#!/bin/sh\n%s\nexec %s -I "%s" "$@"\n' % (BIN_MARK, PYTHON, INSTALLED_SCRIPT))
    os.chown(BIN_LINK, 0, 0)
    os.chmod(BIN_LINK, 0o755)


def cmd_install():
    need_root()
    uid = console_uid()
    if installed_by_app():
        sys.exit("请先卸载由 AI Limit 安装的后台，再独立安装 ai-guard。")
    apply_rules()
    install_script()
    install_wrapper()
    write_service_plist(build_plist(uid))
    launchctl("bootout", "system/" + LABEL)  # 已存在就先卸掉再装;不存在时的报错忽略
    r = launchctl("bootstrap", "system", PLIST)
    if r.returncode != 0:
        sys.exit("launchctl bootstrap 失败:\n%s" % r.stderr.strip())
    print("已加载规则并安装后台(%s),配置沿用 %s。" % (LABEL, CONFIG_FILE))
    print("以后直接用 ai-guard 命令:ai-guard list / selftest;sudo ai-guard status / pause / disable <组> ...")
    return 0


def installed_by_app():
    if os.path.lexists(APP_SOCKET):
        return True
    try:
        with open(PLIST, "rb") as f:
            return APP_SOCKET_NAME in plistlib.load(f).get("Sockets", {})
    except FileNotFoundError:
        return False


def cmd_install_app(args):
    need_root()
    if len(args) != 1 or not args[0].isascii() or not args[0].isdecimal():
        sys.exit("Invalid AI Limit user ID")
    uid = int(args[0])
    if uid == 0 or uid != console_uid():
        sys.exit("AI Limit must be installed for the current console user")
    if (any(os.path.lexists(path) for path in (PLIST, INSTALLED_SCRIPT, APP_SOCKET))
            or launchctl("print", "system/" + LABEL).returncode == 0
            or anchor_has_rules()):
        sys.exit("ai-guard is already installed")
    if os.path.lexists(INSTALL_DIR):
        info = os.lstat(INSTALL_DIR)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            sys.exit("Unsafe ai-guard installation directory")
    registered = False
    try:
        install_script()
        write_service_plist(build_app_plist(uid))
        result = launchctl("bootstrap", "system", PLIST)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip())
        registered = True
        # A successful bootstrap can return before launchd creates the socket.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                info = os.lstat(APP_SOCKET)
            except FileNotFoundError:
                time.sleep(0.1)
                continue
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == uid and info.st_mode & 0o777 == 0o600:
                return 0
            time.sleep(0.1)
        raise RuntimeError("launchd did not create the AI Limit protection socket")
    except (OSError, RuntimeError):
        if registered:
            launchctl("bootout", "system/" + LABEL)
        for path in (PLIST, INSTALLED_SCRIPT):
            if os.path.lexists(path):
                os.unlink(path)
        raise


def clear_app_rules():
    pf("-a", ANCHOR, "-F", "rules")
    pf("-a", ANCHOR, "-F", "Tables")
    if anchor_has_rules():
        raise RuntimeError("ai-guard rules are still loaded")
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
        if token and pf_enabled():
            pf("-X", token)
        os.unlink(TOKEN_FILE)
    if os.path.exists(PFLOG_OWNER):
        interface = ["/sbin/ifconfig", PFLOG_INTERFACE]
        if run(interface).returncode == 0:
            result = run(interface + ["destroy"])
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip())
        os.unlink(PFLOG_OWNER)


def cmd_remove():
    need_root()
    launchctl("bootout", "system/" + LABEL)  # 先停后台,否则它会把规则重新加载回来
    if os.path.exists(PLIST):
        os.unlink(PLIST)
    pf("-a", ANCHOR, "-F", "rules", check=False)
    pf("-a", ANCHOR, "-F", "Tables", check=False)
    if os.path.exists(PFLOG_OWNER):
        run(["/sbin/ifconfig", PFLOG_INTERFACE, "destroy"])
        os.unlink(PFLOG_OWNER)
    if os.path.exists(TOKEN_FILE):
        token = open(TOKEN_FILE).read().strip()
        if token:
            pf("-X", token, check=False)
        os.unlink(TOKEN_FILE)
    shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    if os.path.exists(BIN_LINK) and BIN_MARK in open(BIN_LINK).read():
        os.unlink(BIN_LINK)
    print("已停后台、清空锚点 %s、释放 pf 启用引用、删除 %s 和 ai-guard 命令。日志 %s 与配置目录 %s 保留。"
          % (ANCHOR, INSTALL_DIR, LOG_FILE, STATE_DIR))
    return 0


def cmd_status():
    need_root()
    cmd_list()
    print("--- 后台与规则")
    r = launchctl("print", "system/" + LABEL)
    keep = [l.strip() for l in r.stdout.splitlines() if re.match(r"\s*(state|pid|last exit code) =", l)]
    print("后台:", "; ".join(keep) if r.returncode == 0 else "未安装/未运行")
    print("pf:", "已启用" if pf_enabled() else "未启用")
    print(pf("-a", ANCHOR, "-sr", "-v", check=False).stdout or "(锚点无规则)")
    if os.path.exists(LOG_FILE):
        print("--- 最近日志")
        print("".join(open(LOG_FILE).readlines()[-15:]))
    return 0


class Watcher:
    """后台循环的逻辑。依赖都以可替换的函数传入,便于不用 root 做离线测试。"""

    def __init__(self, io, now=time.time):
        self.io, self.now = io, now
        self.last_pkts = None
        self.last_notify = 0.0
        self.next_check = io["initial_next_check"]()
        self.checking = False

    def step(self):
        io, now = self.io, self.now()
        cfg = io["config"]()
        if is_paused(cfg, now):
            self.last_pkts = None  # 暂停中:不重装规则、不通知、不做每日检查
            return
        if cfg["paused"]:  # 暂停已到期
            io["resume"]()
            io["log"]("暂停已到期,自动恢复拦截")
            io["notify"]("暂停已到期,AI 兜底已自动恢复拦截。", "AI 兜底")
            self.last_pkts = None
            return
        if not has_nets(cfg):  # 所有组都关了、没有自定义:没有规则可维护
            self.last_pkts = None
            return
        if not io["has_rules"]():
            io["reapply"]()
            io["log"]("锚点规则为空(被其他程序清空?),已重新加载")
            io["notify"]("AI 兜底规则曾被清空,已自动重新加载。", "AI 兜底")
            self.last_pkts = None
        else:
            pk = io["packets"]()
            if self.last_pkts is not None and pk > self.last_pkts:
                delta = pk - self.last_pkts
                io["log"]("物理网卡上拦截到 %d 个发往 AI 网段的包(累计 %d)" % (delta, pk))
                if now - self.last_notify >= NOTIFY_GAP:
                    io["notify"]("物理网卡上有直连 AI 的请求被拦截(%d 个包),请检查翻墙软件(Clash 等)的 TUN 和代理是否正常。" % delta,
                                 "翻墙可能已中断")
                    self.last_notify = now
            self.last_pkts = pk
        if now >= self.next_check and not self.checking:
            self.checking = True
            threading.Thread(target=self._check, daemon=True).start()

    def _report_sync(self, ev):
        io = self.io
        io["log"]("官方列表同步:" + describe_sync_event(ev))
        if ev["kind"] == "applied" and (ev["added"] or ev["removed"]):
            io["notify"]("%s 官方网段已自动同步:新增 %d 段、下架 %d 段。" % (ev["group"], ev["added"], ev["removed"]), "AI 兜底")
        elif ev["kind"] in ("rules_invalid", "apply_failed"):
            io["notify"]("官方列表同步没有生效:" + describe_sync_event(ev), "AI 兜底")

    def _check(self):
        io = self.io
        try:
            try:  # 同步失败不影响后面的缺口检查;被判为大变动的会留下"有差异"缺口,下面的检查会通知
                for ev in io["sync"]():
                    self._report_sync(ev)
            except Exception as e:  # noqa: BLE001
                io["log"]("官方列表同步异常:%s" % e)
            gaps, failed, total = io["check"]()
            if total == 0:  # 一个 IP 都没解析到:网络不通,稍后重试,不记入"已检查"
                self.next_check = self.now() + CHECK_RETRY
                io["log"]("每日检查:解析全部失败(网络不通?),%d 秒后重试" % CHECK_RETRY)
                return
            io["mark_checked"]()
            self.next_check = self.now() + CHECK_INTERVAL
            io["log"]("每日检查完成:解析到 %d 个 IP,解析失败 %d 次,缺口 %d 项" % (total, failed, len(gaps)))
            for g in gaps:
                io["log"]("缺口:" + g)
            if gaps:
                io["notify"]("发现 %d 项缺口(IP 变化或官方网段更新),详见 %s" % (len(gaps), LOG_FILE), "AI 兜底每日检查")
        except Exception as e:  # noqa: BLE001
            self.next_check = self.now() + CHECK_RETRY
            io["log"]("每日检查异常:%s" % e)
        finally:
            self.checking = False


def make_watcher(uid, reapply=apply_rules, resume=do_resume):
    os.makedirs(STATE_DIR, mode=0o755, exist_ok=True)

    def initial_next_check():
        try:
            return float(open(LAST_CHECK_FILE).read()) + CHECK_INTERVAL
        except (OSError, ValueError):
            return time.time() + 60  # 从没检查过:启动 1 分钟后做第一次

    def mark_checked():
        with open(LAST_CHECK_FILE, "w") as f:
            f.write(str(time.time()))

    io = {
        "has_rules": anchor_has_rules, "reapply": reapply, "packets": anchor_packets,
        "log": log, "notify": lambda m, t="翻墙可能已中断": notify(m, t, uid),
        "sync": lambda: sync_groups(load_config(), apply_fn=reapply),
        "check": run_check, "initial_next_check": initial_next_check, "mark_checked": mark_checked,
        "config": load_config, "resume": resume,
    }
    return Watcher(io)


def watch_step(watcher):
    try:
        watcher.step()
    except Exception as error:
        log("循环异常:%s" % error)


def cmd_watch(uid):
    need_root()
    w = make_watcher(uid)
    cfg0 = load_config()
    if not is_paused(cfg0, time.time()) and has_nets(cfg0) and not anchor_has_rules():
        apply_rules()
    threading.Thread(target=watch_block_log, daemon=True).start()
    log("后台启动:uid=%s,网卡=%s,生效网段=%d 条" % (uid, " ".join(physical_ifaces()), sum(len(x) for x in effective_nets())))
    while True:
        watch_step(w)
        time.sleep(POLL_SECONDS)


def activated_app_socket():
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    descriptors = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    code = system.launch_activate_socket(APP_SOCKET_NAME.encode(), ctypes.byref(descriptors), ctypes.byref(count))
    if code:
        raise OSError(code, os.strerror(code))
    try:
        if count.value != 1:
            for index in range(count.value):
                os.close(descriptors[index])
            raise RuntimeError("Expected one ai-guard listening socket")
        return socket.socket(fileno=descriptors[0])
    finally:
        system.free(descriptors)


def app_peer_uid(connection):
    system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if system.getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return uid.value


def apply_app_settings(changes):
    if not isinstance(changes, dict) or changes.keys() - GROUPS.keys() or any(
            type(enabled) is not bool for enabled in changes.values()):
        raise ValueError("Invalid protection settings")
    if changes:
        before = load_config()
        cfg = {**before, "groups": {**before["groups"], **changes}}
        if any(enabled and not before["groups"][group] for group, enabled in changes.items()):
            refuse_if_cuts_active(cfg)
        try:
            apply_rules(cfg)
            save_config(cfg)
        except (OSError, SystemExit):
            apply_rules(before)
            raise
    return pf_enabled() and anchor_has_rules()


def app_reply(connection, **reply):
    connection.sendall(json.dumps(reply).encode() + b"\n")


def serve_app_session(connection, uid):
    if app_peer_uid(connection) != uid:
        return
    connection.settimeout(8)
    with connection.makefile("rb", buffering=0) as requests:
        if requests.readline(16) != b"start\n":
            return
        stopped = threading.Event()
        rule_lock = threading.Lock()

        def while_running(action):
            with rule_lock:
                if stopped.is_set():
                    return False
                return action()

        watcher = make_watcher(uid, lambda: while_running(apply_rules), lambda: while_running(do_resume))
        try:
            apply_rules()
            threading.Thread(target=watch_block_log,
                             args=(stopped, lambda: while_running(ensure_block_log_interface)),
                             daemon=True).start()
            app_reply(connection, started=True)
            while True:
                readable, _, _ = select.select([connection], [], [], POLL_SECONDS)
                if readable:
                    message = requests.readline(1024)
                    if not message:
                        break  # graceful shutdown or app process gone
                    try:
                        if not message.endswith(b"\n"):
                            raise ValueError("Invalid protection request")
                        verified = while_running(lambda: apply_app_settings(json.loads(message)))
                    except (OSError, ValueError, SystemExit) as error:
                        app_reply(connection, error=str(error))
                    else:
                        app_reply(connection, verified=verified)
                watch_step(watcher)
        except (OSError, SystemExit) as error:
            log("AI Limit 防护会话异常:%s" % error)
            try:
                app_reply(connection, error=str(error))
            except OSError:
                pass
        finally:
            stopped.set()
            with rule_lock:
                clear_app_rules()
        try:
            app_reply(connection, stopped=True)
        except OSError:
            pass


def cmd_watch_app(args):
    need_root()
    uid = int(args[0])
    with activated_app_socket() as listener:
        # launchd can start the job to set up its Unix socket before any client connects.
        listener.settimeout(1)
        try:
            connection, _ = listener.accept()
        except socket.timeout:
            return 0
        with connection:
            serve_app_session(connection, uid)
    return 0


NOARG = {"rules": cmd_rules, "check": cmd_check, "selftest": cmd_selftest, "notify-test": cmd_notify_test,
         "install": cmd_install, "remove": cmd_remove, "status": cmd_status, "list": cmd_list,
         "resume": cmd_resume}
WITHARGS = {"enable": cmd_enable, "disable": cmd_disable, "exclude": cmd_exclude,
            "unexclude": cmd_unexclude, "add": cmd_add, "del": cmd_del, "pause": cmd_pause,
            "sync": cmd_sync, "install-app": cmd_install_app, "watch-app": cmd_watch_app}


def installation_command(command, args):
    need_root()
    with open(INSTALL_LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return command(*args)


if __name__ == "__main__":
    cmd, args = (sys.argv[1], sys.argv[2:]) if len(sys.argv) >= 2 else (None, [])
    if cmd == "watch":
        sys.exit(cmd_watch(int(args[1]) if len(args) >= 2 and args[0] == "--uid" else console_uid()))
    if cmd in NOARG and not args:
        run_command = NOARG[cmd]
        sys.exit(installation_command(run_command, ()) if cmd in ("install", "remove") else run_command())
    if cmd == "install-app":
        sys.exit(installation_command(cmd_install_app, (args,)))
    if cmd in WITHARGS:
        sys.exit(WITHARGS[cmd](args))
    sys.exit(__doc__)
