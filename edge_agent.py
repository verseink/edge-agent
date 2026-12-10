# -*- coding: utf-8 -*-
"""边缘节点 · 管理控制台（服务端）

放在服务器上跑的小 HTTP 服务，只做本机上的事情：查/启停计划任务、
看端口和日志、查防火墙、改服务参数。局域网内用令牌访问。

只用标准库。配置文件是同目录的 配置.json。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hmac
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

本目录 = os.path.dirname(os.path.abspath(__file__))
配置路径 = os.path.join(本目录, "配置.json")
启动时间 = time.time()
无窗口 = 0x08000000 if os.name == "nt" else 0


def _读配置() -> dict:
    try:
        with open(配置路径, "r", encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return {}


配置 = _读配置()
令牌 = str(配置.get("令牌") or "")
监听端口 = int(配置.get("端口") or 8765)
任务名 = str(配置.get("任务名") or "示例站点-Web服务")
站点目录 = str(配置.get("站点目录") or os.path.join(本目录, "站点"))
主文件 = str(配置.get("主文件") or "index.html")
防火墙规则 = str(配置.get("防火墙规则") or "示例站点-8080")
网页端口 = int(配置.get("网页端口") or 8080)
日志相对 = str(配置.get("日志文件") or r"logs\access.log")
日志文件 = 日志相对 if os.path.isabs(日志相对) else os.path.join(站点目录, 日志相对)
日志目录 = os.path.dirname(日志文件)
控制台日志 = os.path.join(本目录, "控制台日志.txt")
服务目录 = str(配置.get("服务目录") or os.path.join(本目录, "_服务"))


# ---------------------------------------------------------------- 小工具

def 运行(命令, 超时: float = 20.0):
    try:
        进程 = subprocess.run(命令, capture_output=True, timeout=超时,
                             creationflags=无窗口, shell=False)
        原始 = 进程.stdout or b""
        for 编码 in ("utf-8", "gbk"):
            try:
                输出 = 原始.decode(编码)
                break
            except UnicodeDecodeError:
                continue
        else:
            输出 = 原始.decode("utf-8", "replace")
        错误 = (进程.stderr or b"").decode("gbk", "replace").strip()
        if 输出.strip():
            return 进程.returncode, 输出.strip()   # 标准错误不要混进来，会污染 JSON
        return 进程.returncode, 错误
    except subprocess.TimeoutExpired:
        return -1, "命令超时"
    except Exception as 异常:
        return -1, str(异常)


def _取JSON(文本: str):
    """PowerShell 偶尔会混进警告，从后往前找第一行能解析的 JSON。"""
    for 行 in reversed((文本 or "").strip().splitlines()):
        行 = 行.strip()
        if not 行.startswith(("{", "[")):
            continue
        try:
            return json.loads(行)
        except Exception:
            continue
    return None


def 运行PS(脚本: str, 超时: float = 25.0):
    前缀 = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    return 运行(["powershell", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-Command", 前缀 + 脚本], 超时)


def 写日志(文本: str):
    try:
        if os.path.exists(控制台日志) and os.path.getsize(控制台日志) > 2 * 1024 * 1024:
            shutil.move(控制台日志, 控制台日志 + ".old")
        with open(控制台日志, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), 文本))
    except Exception:
        pass


def 端口监听(端口: int):
    """返回 (是否监听, 进程号)。"""
    码, 出 = 运行(["netstat", "-ano", "-p", "TCP"], 10)
    if 码 != 0:
        return False, 0
    for 行 in 出.splitlines():
        if "LISTENING" not in 行:
            continue
        if re.search(r":%d\s" % int(端口), 行):
            段 = 行.split()
            try:
                return True, int(段[-1])
            except Exception:
                return True, 0
    return False, 0


def 探测网页(端口: int):
    开始 = time.perf_counter()
    结果 = {"ok": False, "状态码": 0, "毫秒": 0.0, "长度": 0}
    try:
        网址 = "http://127.0.0.1:%d/%s" % (端口, urllib.parse.quote(主文件))
        请求 = urllib.request.Request(网址, headers={"User-Agent": "edge-agent/1.0"})
        with urllib.request.urlopen(请求, timeout=3.0) as 响应:
            结果["状态码"] = 响应.status
            结果["长度"] = int(响应.headers.get("Content-Length") or 0)
            结果["ok"] = 200 <= 响应.status < 400
    except Exception as 异常:
        结果["错误"] = str(异常)
    结果["毫秒"] = (time.perf_counter() - 开始) * 1000
    return 结果


def 等端口(端口: int, 期望开: bool, 秒: float = 12.0) -> bool:
    截止 = time.time() + 秒
    while time.time() < 截止:
        开, _ = 端口监听(端口)
        if 开 == 期望开:
            return True
        time.sleep(0.35)
    return False


# ---------------------------------------------------------------- 任务 / 防火墙

_概览缓存 = {"时间": 0.0, "数据": None}
_概览锁 = __import__("threading").Lock()


def _查概览() -> dict:
    """一次 PowerShell 把任务和防火墙都问出来（两次调用太慢）。"""
    任务名_ = 任务名.replace("'", "''")
    规则名_ = 防火墙规则.replace("'", "''")
    脚本 = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$n='%s';"
        "$t=Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue;"
        "if($t){$i=Get-ScheduledTaskInfo -TaskName $n;"
        "$任务=[pscustomobject]@{存在=$true;名称=$n;状态=$t.State.ToString();"
        "上次=$i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss');结果=[int]$i.LastTaskResult;"
        "下次=$i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss');程序=$t.Actions[0].Execute;"
        "参数=$t.Actions[0].Arguments;"
        "触发器=(($t.Triggers|ForEach-Object{$_.CimClass.CimClassName}) -join ',')}}"
        "else{$任务=[pscustomobject]@{存在=$false;名称=$n;"
        "候选=@(Get-ScheduledTask | Where-Object {$_.TaskName -like '*Web服务*'} | ForEach-Object {$_.TaskName})}};"
        "$fn='%s';"
        "$rs=@(Get-NetFirewallRule -DisplayName $fn -ErrorAction SilentlyContinue);"
        "$模糊=$false;"
        "if($rs.Count -eq 0){$rs=@(Get-NetFirewallRule -ErrorAction SilentlyContinue | "
        "Where-Object {$_.DisplayName -like '*Web服务*'});$模糊=$true;};"
        "$规则=@();"
        "foreach($r in $rs){$pf=$r|Get-NetFirewallPortFilter;"
        "$规则 += [pscustomobject]@{名称=[string]$r.DisplayName;启用=[string]$r.Enabled;"
        "方向=[string]$r.Direction;动作=[string]$r.Action;协议=[string]$pf.Protocol;"
        "端口=@($pf.LocalPort);配置=[string]$r.Profile}};"
        "[pscustomobject]@{任务=$任务;防火墙=[pscustomobject]@{名称=$fn;规则=$规则;模糊=$模糊}}"
        "|ConvertTo-Json -Depth 6 -Compress") % (任务名_, 规则名_)
    码, 出 = 运行PS(脚本, 30)
    数据 = _取JSON(出)
    if not 数据:
        return {"任务": {"存在": False, "名称": 任务名, "错误": (出 or "查询失败")[:160]},
                "防火墙": {"名称": 防火墙规则, "规则": []}}
    任务 = 数据.get("任务") or {}
    if 任务.get("触发器"):
        任务["触发器"] = [x for x in str(任务["触发器"]).split(",") if x]
    数据["任务"] = 任务
    数据["防火墙"] = _规范化规则(数据.get("防火墙") or {"名称": 防火墙规则, "规则": []})
    return 数据


def 概览(强制: bool = False) -> dict:
    """任务 + 防火墙，缓存 5 秒——查一次要一两秒，页面 10 秒刷一次不至于卡。"""
    with _概览锁:
        旧 = _概览缓存["数据"]
        if 旧 is not None and not 强制 and time.time() - _概览缓存["时间"] < 12.0:
            return 旧
        数据 = _查概览()
        _概览缓存["数据"] = 数据
        _概览缓存["时间"] = time.time()
        return 数据


def 任务信息(强制: bool = False) -> dict:
    return 概览(强制).get("任务") or {}


def 防火墙信息(强制: bool = False) -> dict:
    return 概览(强制).get("防火墙") or {"名称": 防火墙规则, "规则": []}


def _规范化规则(信息: dict) -> dict:
    for 规则 in 信息.get("规则") or []:
        规则["存在"] = True
        规则["启用"] = str(规则.get("启用", "")).lower() in ("true", "1", "已启用")
        端口们 = 规则.get("端口") or []
        if isinstance(端口们, str):
            端口们 = [端口们]
        规则["端口"] = [str(p) for p in 端口们]
    if 信息.get("规则"):
        信息["存在"] = True
    return 信息


# ---------------------------------------------------------------- 日志

def 读日志(行数: int = 200, 过滤: str = "") -> dict:
    if not os.path.exists(日志文件):
        return {"ok": False, "错误": "日志文件还不存在（serve.py 还没打日志补丁）",
                "日志": [], "路径": 日志文件}
    try:
        大小 = os.path.getsize(日志文件)
        with open(日志文件, "rb") as f:
            读多少 = min(大小, max(64 * 1024, 行数 * 220))
            if 大小 > 读多少:
                f.seek(大小 - 读多少)
                原始 = f.read().split(b"\n", 1)[-1]
            else:
                原始 = f.read()
        行们 = 原始.decode("utf-8", "replace").splitlines()
    except Exception as 异常:
        return {"ok": False, "错误": str(异常), "日志": [], "路径": 日志文件}
    if 过滤:
        行们 = [行 for 行 in 行们 if 过滤.lower() in 行.lower()]
    总数 = len(行们)
    return {"ok": True, "日志": 行们[-int(行数):], "总行数": 总数,
            "大小": 大小, "路径": 日志文件}


# ---------------------------------------------------------------- 服务动作

def 服务动作(动作: str) -> dict:
    _概览缓存["时间"] = 0.0  # 动完要重新查
    动作 = (动作 or "").strip()
    命令们 = []
    开始 = time.time()

    if 动作 in ("停止", "stop", "关闭"):
        命令们.append("schtasks /end /tn %s" % 任务名)
        码, 出 = 运行(["schtasks", "/end", "/tn", 任务名], 15)
        关 = 等端口(网页端口, False, 10)
        return {"ok": 关, "动作": "停止", "输出": 出, "命令": 命令们,
                "说明": "服务已停止" if 关 else "任务已结束，但端口还在（可能有别的进程占着）",
                "耗时": round(time.time() - 开始, 1)}

    if 动作 in ("启动", "start", "开启"):
        命令们.append("schtasks /run /tn %s" % 任务名)
        码, 出 = 运行(["schtasks", "/run", "/tn", 任务名], 15)
        开 = 等端口(网页端口, True, 15)
        网页 = 探测网页(网页端口) if 开 else {}
        return {"ok": 开, "动作": "启动", "输出": 出, "命令": 命令们,
                "网页": 网页,
                "说明": "服务已起来" if 开 else "任务已触发，但端口没起来（看看 serve.py 是不是报错）",
                "耗时": round(time.time() - 开始, 1)}

    if 动作 in ("重启", "restart", "重开"):
        命令们.append("schtasks /end /tn %s" % 任务名)
        运行(["schtasks", "/end", "/tn", 任务名], 15)
        等端口(网页端口, False, 10)
        time.sleep(0.6)
        命令们.append("schtasks /run /tn %s" % 任务名)
        码, 出 = 运行(["schtasks", "/run", "/tn", 任务名], 15)
        开 = 等端口(网页端口, True, 15)
        网页 = 探测网页(网页端口) if 开 else {}
        return {"ok": 开, "动作": "重启", "输出": 出, "命令": 命令们,
                "网页": 网页,
                "说明": "已重启" if 开 else "重启后端口没起来",
                "耗时": round(time.time() - 开始, 1)}

    return {"ok": False, "错误": "不认识的动作：%s" % 动作}


# ---------------------------------------------------------------- 改配置

def 改配置(新端口=None, 新目录=None) -> dict:
    global 网页端口, 站点目录, 防火墙规则, 日志文件
    信息 = 任务信息(强制=True)
    没有任务 = not 信息.get("存在")
    if 没有任务:
        return {"ok": False, "错误": "找不到计划任务「%s」" % 任务名}

    旧端口, 旧目录 = 网页端口, 站点目录
    端口 = int(新端口) if 新端口 else 旧端口
    目录 = (新目录 or 旧目录).rstrip("\\")

    if not (1 <= 端口 <= 65535):
        return {"ok": False, "错误": "端口要在 1–65535 之间"}
    if 端口 == 监听端口:
        return {"ok": False, "错误": "端口 %d 是控制台自己占的" % 端口}
    if not os.path.isdir(目录):
        return {"ok": False, "错误": "目录不存在：%s" % 目录}
    serve = os.path.join(目录, "serve.py")
    if not os.path.isfile(serve):
        return {"ok": False, "错误": "目录里没有 serve.py：%s" % serve}

    程序 = 信息.get("程序") or sys.executable
    新参数 = '"%s" --port %d --dir "%s"' % (serve, 端口, 目录)
    命令行 = '"%s" %s' % (程序, 新参数)
    命令们 = ["schtasks /change /tn %s /tr %s" % (任务名, 命令行)]

    码, 出 = 运行(["schtasks", "/change", "/tn", 任务名, "/tr", 命令行], 20)
    if 码 != 0:
        return {"ok": False, "错误": "改任务参数失败：%s" % 出, "命令": 命令们}

    # 防火墙跟着端口走
    新规则名 = "示例站点-%d" % 端口
    if 端口 != 旧端口 or 新规则名 != 防火墙规则:
        命令们.append("netsh advfirewall firewall delete rule name=%s" % 防火墙规则)
        运行(["netsh", "advfirewall", "firewall", "delete", "rule",
              "name=%s" % 防火墙规则], 15)
        命令们.append("netsh advfirewall firewall add rule name=%s port=%d" % (新规则名, 端口))
        运行(["netsh", "advfirewall", "firewall", "add", "rule",
              "name=%s" % 新规则名, "dir=in", "action=allow", "protocol=TCP",
              "localport=%d" % 端口, "remoteip=localsubnet"], 20)

    动作结果 = 服务动作("重启")

    # 改完把新值记回配置，重启后也能对上
    网页端口, 站点目录, 防火墙规则 = 端口, 目录, 新规则名
    日志文件 = os.path.join(站点目录, 日志相对)
    try:
        配置["网页端口"] = 网页端口
        配置["站点目录"] = 站点目录
        配置["防火墙规则"] = 防火墙规则
        with open(配置路径, "w", encoding="utf-8") as f:
            json.dump(配置, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    return {"ok": bool(动作结果.get("ok")), "端口": 端口, "目录": 目录,
            "命令": 命令们 + 动作结果.get("命令", []),
            "输出": 动作结果.get("输出", ""), "说明": 动作结果.get("说明", ""),
            "网页": 动作结果.get("网页", {}),
            "旧": {"端口": 旧端口, "目录": 旧目录}}


# ---------------------------------------------------------------- serve.py 补丁

补丁们 = [
    {
        "标记": "# [edge-agent] 访问日志",
        "锚点": "        sys.stdout.flush()",
        "代码": '''        # [edge-agent] 访问日志（控制台加的，删掉就没日志看了）
        try:
            _目录 = os.path.join(ROOT, "logs")
            os.makedirs(_目录, exist_ok=True)
            with open(os.path.join(_目录, "access.log"), "a", encoding="utf-8") as _f:
                _f.write("[%s] %s %s\\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    self.address_string(), fmt % args))
        except Exception:
            pass''',
        "说明": "每条访问记录同时写进 %s" % 日志文件,
    },
    {
        "标记": "# [edge-agent] 管理目录",
        "锚点": "\n\nclass Server(",
        "位置": "前",
        "代码": '''    # [edge-agent] 管理目录不对外（保护令牌、安装脚本和备份）
    def translate_path(self, path):
        _真 = super().translate_path(path)
        try:
            _相对 = os.path.relpath(_真, ROOT)
        except Exception:
            return _真
        if _相对.split(os.sep)[0] in ("_控制台", "_备份", "_插件"):
            return os.path.join(ROOT, "__guard_nonexistent__")
        return _真
''',
        "说明": "让网站拒绝访问 _控制台 / _备份 目录（令牌和备份不再能被浏览器读到）",
    },
]


def 日志补丁(预演: bool = True) -> dict:
    路径 = os.path.join(站点目录, "serve.py")
    if not os.path.isfile(路径):
        return {"ok": False, "错误": "找不到 %s" % 路径}
    try:
        with open(路径, "r", encoding="utf-8") as f:
            原文 = f.read()
    except Exception as 异常:
        return {"ok": False, "错误": "读不了 serve.py：%s" % 异常}

    新文 = 原文
    新增行们 = []
    做过的 = []
    没成的 = []
    for 补丁 in 补丁们:
        if 补丁["标记"] in 新文:
            做过的.append(补丁["标记"])
            continue
        if 新文.count(补丁["锚点"]) != 1:
            没成的.append("找不到唯一的插入位置（%s）" % 补丁["标记"])
            continue
        代码 = 补丁["代码"]
        if 补丁.get("位置") == "前":
            新文 = 新文.replace(补丁["锚点"], "\n" + 代码 + "\n" + 补丁["锚点"][2:])
        else:
            新文 = 新文.replace(补丁["锚点"], 补丁["锚点"] + "\n" + 代码)
        新增行们.extend(代码.splitlines())
        if 补丁["标记"] not in 做过的:
            做过的.append(补丁["标记"])

    if not 新增行们:
        if 没成的:
            return {"ok": False, "已打补丁": False,
                    "错误": "serve.py 结构和预期不一样，得手动加：" + "；".join(没成的)}
        return {"ok": True, "已打补丁": True, "说明": "serve.py 的补丁都已经在了",
                "路径": 路径, "日志文件": 日志文件}

    if 预演:
        return {"ok": True, "已打补丁": False, "预演": True, "路径": 路径,
                "备份到": os.path.join(本目录, "备份", "serve.py.%s.bak" %
                                      datetime.now().strftime("%Y%m%d-%H%M%S")),
                "新增的行": 新增行们,
                "说明": "给 serve.py 加 %d 行：① 访问日志写文件 ② 网站不许访问 _控制台/_备份"
                        % len(新增行们)}

    备份目录 = os.path.join(本目录, "备份")
    os.makedirs(备份目录, exist_ok=True)
    备份 = os.path.join(备份目录, "serve.py.%s.bak" %
                        datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(路径, 备份)
    with open(路径, "w", encoding="utf-8", newline="") as f:
        f.write(新文)
    os.makedirs(日志目录, exist_ok=True)
    结果 = 服务动作("重启")
    return {"ok": bool(结果.get("ok")), "已打补丁": True, "备份": 备份,
            "说明": "补丁已打上，服务已重启" if 结果.get("ok") else "补丁打上了，但重启后端口没起来",
            "输出": 结果.get("输出", ""), "网页": 结果.get("网页", {})}


# ---------------------------------------------------------------- 局域网扫描
# 跑在服务器上：服务器 7x24 开着，扫描归它干，本地程序只看结果。
# 识别米家设备靠三条线索：MAC 厂商、反解出来的主机名、路由器给的名字。

import ipaddress

_小米OUI = {
    "04CF8C": "小米", "0C1DAF": "小米", "14F65A": "小米", "18D276": "小米",
    "20A783": "小米", "23F19D": "小米", "24DF6A": "小米", "28E31F": "小米",
    "2C58E8": "小米", "34CE00": "小米", "38A28C": "小米", "3C47B4": "小米",
    "40B0FA": "小米", "44B3C2": "小米", "48A6B8": "小米", "4C49E3": "小米",
    "50EC50": "小米", "54A4C9": "小米", "58B3B1": "小米", "5C50D9": "小米",
    "60AB67": "小米", "64B473": "小米", "6846C5": "小米", "6CBEC5": "小米",
    "70B1C2": "小米", "74B5D5": "小米", "78B3FC": "小米", "7C7A91": "小米",
    "80A2C1": "小米", "84C3E8": "小米", "8CA654": "小米", "9069B3": "小米",
    "94B2CC": "小米", "98B44D": "小米", "9C99A0": "小米", "A0A5BE": "小米",
    "A4B1C1": "小米", "A8B4C5": "小米", "AC0A61": "小米", "B0E235": "小米",
    "B4C4FC": "小米", "B8C6AA": "小米", "BC6E1C": "小米", "C0CB38": "小米",
    "C4C9A9": "小米", "C8A663": "小米", "CC0DF2": "小米", "D0C3D0": "小米",
    "D4B1D1": "小米", "D8E6B6": "小米", "DC4E4E": "小米", "E01E45": "小米",
    "E4B318": "小米", "E8AB10": "小米", "EC3E44": "小米", "F0B429": "小米",
    "F4B7E2": "小米", "F8A45F": "小米", "FC64BA": "小米",
}

_常见厂商 = {
    "54A4C9": "小米", "A4F9E4": "小米", "C46AB7": "小米",
    "001A11": "Google", "3C5AB4": "Google", "F4F5D8": "Google",
    "001CB3": "Apple", "3C2EFF": "Apple", "A860B6": "Apple",
    "0C771A": "华为", "2C9D1E": "华为", "48AD08": "华为",
    "B0E235": "小米", "8CDE52": "华为", "F0B0E4": "华为",
    "001132": "Synology", "0011D8": "ASUS", "B827EB": "树莓派",
    "DC4F22": "阿里", "B44BD2": "Apple",
}

_米家型号 = {
    "chuangmi": ("摄像头", "小白/小方摄像头"),
    "yeelink": ("智能灯", "Yeelight"),
    "miio": ("智能设备", "米家"),
    "miai": ("音箱", "小米音箱"),
    "miaisoundbox": ("音箱", "小米音箱"),
    "cuco": ("智能插座", "米家插座"),
    "lumi": ("传感器", "绿米"),
    "deerma": ("家电", "德尔玛"),
    "roborock": ("扫地机", "石头"),
    "rockrobo": ("扫地机", "石头"),
    "zhimi": ("净化器", "智米"),
    "dmaker": ("风扇", "智米"),
    "hmi": ("投影", "米家投影"),
    "mijia": ("智能设备", "米家"),
    "xiaomi": ("智能设备", "小米"),
    "fimi": ("无人机", "飞米"),
    "ninebot": ("出行", "九号"),
    "viomi": ("家电", "云米"),
    "qmi": ("智能设备", "青米"),
}

_扫描结果 = {"时间": 0.0, "设备": [], "错误": "", "扫描中": False,
          "耗时": 0.0, "数据源": "服务器"}
_扫描锁 = threading.Lock()
_扫描器状态 = {"本机": "", "网关": "", "网段": ""}


def _本机信息():
    import socket as _s
    本机 = ""
    try:
        s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        本机 = s.getsockname()[0]
        s.close()
    except Exception:
        try:
            本机 = _s.gethostbyname(_s.gethostname())
        except Exception:
            本机 = "127.0.0.1"
    段 = 本机.rsplit(".", 1)[0] + ".0/24"
    网关 = 本机.rsplit(".", 1)[0] + ".1"
    return 本机, 网关, 段


def _ping(ip: str, 等待毫秒: int = 400):
    """原生 ICMP，不创建进程。"""
    try:
        import struct as _st
        iphlp = _ICMP环境()
        if not iphlp:
            return False, None
        ctypes_, wintypes_, 句柄函数, 结构, 大小, 发送函数, 关闭函数 = iphlp
        句柄 = 句柄函数()
        if not 句柄 or 句柄 == ctypes_.c_void_p(-1).value:
            return False, None
        try:
            地址 = _st.unpack("<I", socket.inet_aton(ip))[0]
            请求 = ctypes_.create_string_buffer(b"edge-agent-ping", 16)
            回复 = ctypes_.create_string_buffer(大小 + 64)
            个数 = 发送函数(句柄, 地址, ctypes_.cast(请求, ctypes_.c_void_p), 16,
                          None, ctypes_.cast(回复, ctypes_.c_void_p),
                          len(回复), int(等待毫秒))
            if 个数 == 0:
                return False, None
            r = ctypes_.cast(回复, ctypes_.POINTER(结构)).contents
            if r.Status == 0:
                return True, float(r.RoundTripTime)
            return False, None
        finally:
            关闭函数(句柄)
    except Exception:
        return False, None


_ICMP缓存 = None


def _ICMP环境():
    global _ICMP缓存
    if _ICMP缓存 is not None:
        return _ICMP缓存
    try:
        iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)

        class IP_OPTION_INFORMATION(ctypes.Structure):
            _fields_ = [("Ttl", ctypes.c_ubyte), ("Tos", ctypes.c_ubyte),
                        ("Flags", ctypes.c_ubyte), ("OptionsSize", ctypes.c_ubyte),
                        ("OptionsData", ctypes.c_void_p)]

        class ICMP_ECHO_REPLY(ctypes.Structure):
            _fields_ = [("Address", wintypes.ULONG), ("Status", wintypes.ULONG),
                        ("RoundTripTime", wintypes.ULONG), ("DataSize", wintypes.USHORT),
                        ("Reserved", wintypes.USHORT), ("Data", ctypes.c_void_p),
                        ("Options", IP_OPTION_INFORMATION)]

        iphlp.IcmpCreateFile.restype = wintypes.HANDLE
        iphlp.IcmpSendEcho.argtypes = [
            wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.WORD,
            ctypes.POINTER(IP_OPTION_INFORMATION), ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD]
        iphlp.IcmpSendEcho.restype = wintypes.DWORD
        iphlp.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
        _ICMP缓存 = (ctypes, wintypes, iphlp.IcmpCreateFile,
                   ICMP_ECHO_REPLY, ctypes.sizeof(ICMP_ECHO_REPLY),
                   iphlp.IcmpSendEcho, iphlp.IcmpCloseHandle)
    except Exception:
        _ICMP缓存 = False
    return _ICMP缓存


def _读ARP():
    表 = {}
    try:
        码, 出 = 运行(["arp", "-a"], 10)
        if 码 != 0:
            return 表
        for 行 in 出.splitlines():
            段 = 行.split()
            if len(段) >= 2 and 段[0].count(".") == 3:
                mac = 段[1].replace("-", ":").upper()
                if mac.count(":") == 5 and mac != "FF:FF:FF:FF:FF:FF":
                    表[段[0]] = mac
    except Exception:
        pass
    return 表


def _厂商(mac: str) -> str:
    if not mac:
        return ""
    前缀 = mac.replace(":", "")[:6].upper()
    return _小米OUI.get(前缀) or _常见厂商.get(前缀) or ""


def _反解(ip: str, 超时: float = 0.6) -> str:
    try:
        socket.setdefaulttimeout(超时)
        名, _, _ = socket.gethostbyaddr(ip)
        socket.setdefaulttimeout(None)
        return 名.split(".")[0]
    except Exception:
        try:
            socket.setdefaulttimeout(None)
        except Exception:
            pass
        return ""


def _端口指纹(ip: str, 端口们=(80, 443, 445, 8080, 22, 62078, 8765, 54321)) -> list:
    开 = []
    for 端口 in 端口们:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.12)
        try:
            if s.connect_ex((ip, 端口)) == 0:
                开.append(端口)
        finally:
            s.close()
    return 开


def _miio探测(ip: str, 超时: float = 0.25):
    """miIO 握手。设备开了"局域网控制"才会回，回包里有 device id。"""
    try:
        import struct as _st
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(超时)
        try:
            包 = _st.pack(">HHIII", 0x2131, 32, 0, 0, 0) + b"\x00" * 16
            s.sendto(包, (ip, 54321))
            数据, _ = s.recvfrom(512)
            if len(数据) >= 16:
                _, _, _, did = _st.unpack(">HHII", 数据[:12])
                return int(did)
        finally:
            s.close()
    except Exception:
        pass
    return None


def _猜米家(名: str, 厂商: str, 端口们: list) -> tuple:
    """返回 (是否米家, 类型, 型号说明)。"""
    原 = (名 or "").lower()
    # 手机、平板、笔记本不是"米家家电"（Xiaomi-Pad / Redmi-Note / MI-Book…）
    if any(k in 原 for k in ("iphone", "ipad", "pad", "redmi", "phone",
                             "android", "xiaomi", "book", "laptop")):
        return False, "", ""
    小写 = 原.replace("-", "").replace("_", "").replace(".", "")
    for 前缀, (类型, 牌子) in _米家型号.items():
        if 前缀 in 小写:
            return True, 类型, "%s %s" % (牌子, 前缀)
    if 厂商 == "小米":
        # 小米 OUI，但名字看不出来：按端口猜
        if 80 in 端口们 or 443 in 端口们:
            return True, "智能设备", "米家（网页）"
        return True, "智能设备", "米家"
    return False, "", ""


def _猜类型(ip, 名, 厂, 端口们, 本机, 网关):
    小写 = (名 or "").lower()
    if ip == 网关:
        return "路由器", ""
    if ip == 本机:
        return "本机", ""
    # 手机先判：名字里带 xiaomi/redmi 的是手机，不是米家家电
    if any(k in 小写 for k in ("pad", "book", "desktop", "laptop")):
        return "平板/笔记本", ""
    if any(k in 小写 for k in ("iphone", "ipad", "redmi", "huawei", "honor",
                               "xiaomi", "mi-", "phone", "android", "galaxy")):
        return "手机", ""
    米家, 米家类型, 米家说明 = _猜米家(名, 厂, 端口们)
    if 米家:
        return 米家类型, 米家说明
    if any(k in 小写 for k in ("desktop", "laptop", "pc", "thinkpad", "macbook")):
        return "电脑", ""
    return "联网设备", ""


def 扫一次(快速: bool = False) -> dict:
    global _扫描结果
    with _扫描锁:
        _扫描结果["扫描中"] = True
    开始 = time.time()
    本机, 网关, 网段 = _本机信息()
    try:
        网络 = ipaddress.ip_network(网段, strict=False)
        全部 = [str(x) for x in 网络.hosts()]
    except Exception:
        全部 = []

    已知 = {d["ip"] for d in _扫描结果.get("设备", [])}
    目标 = 全部 if (not 快速 or not 已知) else list(已知 | {网关, 本机})

    结果 = {}
    队列 = list(目标)
    队列锁 = threading.Lock()

    def 工人():
        while True:
            with 队列锁:
                if not 队列:
                    return
                ip = 队列.pop()
            通, 延迟 = _ping(ip, 250 if 快速 else 350)
            if 通:
                结果[ip] = 延迟

    线程们 = [threading.Thread(target=工人, daemon=True) for _ in range(48)]
    for t in 线程们:
        t.start()
    for t in 线程们:
        t.join(20)

    arp = _读ARP()
    在线 = sorted(set(结果) | {ip for ip in arp if ip in 目标},
                 key=lambda s: tuple(int(x) for x in s.split(".")))

    前缀 = 本机.rsplit(".", 1)[0] + "."
    旧表 = {d["ip"]: d for d in _扫描结果.get("设备", [])
            if (d.get("ip") or "").startswith(前缀)}

    # 每台设备的"补资料"（反解 + 端口 + miio）并行跑，总共只等 2 秒
    # 以前是串行：20 台 × (0.6 反解 + 1 秒端口) = 三十多秒，接口直接超时
    补料 = {}
    from concurrent.futures import ThreadPoolExecutor

    def 补(ip):
        旧 = 旧表.get(ip) or {}
        mac = arp.get(ip, "")
        名 = 旧.get("名称") or ""
        端口们 = 旧.get("端口") or []
        did = 旧.get("米家ID")
        厂 = _厂商(mac) or 旧.get("厂商") or ""
        要补 = (not 名) or (not 端口们 and not 快速) or (did is None)
        if 要补:
            if not 名:
                名 = _反解(ip)
            if not 端口们 and not 快速:
                端口们 = _端口指纹(ip)
            if did is None and not 快速:
                did = _miio探测(ip)
        补料[ip] = {"名称": 名, "端口": 端口们, "米家ID": did, "厂商": 厂}

    with ThreadPoolExecutor(max_workers=16) as 池:
        期们 = [池.submit(补, ip) for ip in 在线]
        for 期 in 期们:
            try:
                期.result(timeout=3)
            except Exception:
                pass

    设备们 = []
    for ip in 在线:
        mac = arp.get(ip, "")
        资 = 补料.get(ip) or {}
        名 = 资.get("名称") or ""
        厂 = 资.get("厂商") or ""
        端口们 = 资.get("端口") or []
        米家, 米家类型, 米家说明 = _猜米家(名, 厂, 端口们)
        did = 资.get("米家ID")
        类型, 型号 = _猜类型(ip, 名, 厂, 端口们, 本机, 网关)
        设备们.append({
            "ip": ip, "mac": mac, "厂商": 厂, "名称": 名,
            "类型": 类型, "米家": 米家, "米家型号": 米家说明 or 型号,
            "米家ID": did, "端口": 端口们,
            "在线": True, "延迟": 结果.get(ip), "本机": ip == 本机,
        })

    # 这次没扫到的留个离线记录
    for ip, 旧 in 旧表.items():
        if ip not in {d["ip"] for d in 设备们}:
            副本 = dict(旧)
            副本["在线"] = False
            副本["延迟"] = None
            设备们.append(副本)

    设备们.sort(key=lambda d: (not d.get("在线"), tuple(int(x) for x in d["ip"].split("."))))
    with _扫描锁:
        _扫描结果 = {"时间": time.time(), "设备": 设备们, "错误": "",
                  "扫描中": False, "耗时": round(time.time() - 开始, 1),
                  "数据源": "服务器"}
        _扫描器状态.update({"本机": 本机, "网关": 网关, "网段": 网段})
    return 取扫描()


def 触发扫描() -> dict:
    """立即返回，扫描在后台跑；结果从 /api/lan/list 取。"""
    with _扫描锁:
        if _扫描结果.get("扫描中"):
            return {"ok": True, "已开始": False, "说明": "正在扫了"}
        _扫描结果["扫描中"] = True

    def 跑():
        try:
            扫一次(快速=False)
        except Exception:
            写日志("扫描出错：%s" % traceback.format_exc())
            with _扫描锁:
                _扫描结果["扫描中"] = False

    threading.Thread(target=跑, daemon=True).start()
    return {"ok": True, "已开始": True, "说明": "开扫了，几秒后看结果"}


# ---------------------------------------------------------------- 仓库服务
仓库服务脚本 = os.path.join(服务目录, "repo_server.py")
_仓库进程 = {"句柄": None}


def 仓库端口在听(端口: int = 8090) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        return s.connect_ex(("127.0.0.1", 端口)) == 0
    finally:
        s.close()


# ---------------------------------------------------------------- 校园网
校园网脚本 = os.path.join(服务目录, "campus_login.py")
校园网任务 = "示例-校园网自动登录"


校园网配置 = os.path.join(服务目录, "campus.json")


def _读校园配置() -> dict:
    try:
        if os.path.exists(校园网配置):
            with open(校园网配置, encoding="utf-8") as f:
                return json.load(f) or {}
    except Exception:
        写日志("读校园网配置失败：%s" % traceback.format_exc())
    return {}


def _存校园配置(配置: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(校园网配置), exist_ok=True)
        with open(校园网配置, "w", encoding="utf-8") as f:
            json.dump(配置, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        写日志("写校园网配置失败：%s" % traceback.format_exc())
        return False


def _账号们(配置: dict) -> list:
    """取账号列表；老配置只有单个账号时自动迁移。"""
    们 = 配置.get("账号们")
    if isinstance(们, list) and 们:
        return 们
    # 兼容老格式：{"账号": "...", "密码": "..."}
    账号 = str(配置.get("账号") or "").strip()
    if 账号:
        return [{"id": "1", "名称": "默认", "账号": 账号,
                 "密码": str(配置.get("密码") or "")}]
    return []


def _当前账号(配置: dict) -> dict | None:
    们 = _账号们(配置)
    if not 们:
        return None
    当前 = str(配置.get("当前账号") or "").strip()
    for 项 in 们:
        if 项.get("账号") == 当前 or 项.get("id") == 当前:
            return 项
    return 们[0]


def 校园网(动作: str = "status", 体: dict | None = None) -> dict:
    """管理校园网自动登录（计划任务 + 多账号）。"""
    体 = 体 or {}
    脚本 = 校园网脚本

    # ---------- 账号管理 ----------
    if 动作 in ("accounts", "save", "delete", "use"):
        配置 = _读校园配置()
        们 = _账号们(配置)

        if 动作 == "accounts":
            当前 = _当前账号(配置) or {}
            return {"ok": True,
                    "当前": 当前.get("账号") or "",
                    "账号们": [{"id": x.get("id"), "名称": x.get("名称"),
                                "账号": x.get("账号"),
                                # 密码打码，只给长度
                                "密码": ("*" * len(str(x.get("密码") or ""))) or "",
                                "密码长度": len(str(x.get("密码") or ""))}
                               for x in 们],
                    "配置": {k: v for k, v in 配置.items()
                             if k not in ("账号们", "密码")}}

        if 动作 == "save":
            名称 = str(体.get("名称") or "").strip()
            账号 = str(体.get("账号") or "").strip()
            密码 = str(体.get("密码") or "")
            if not 账号:
                return {"ok": False, "错误": "账号不能为空"}
            id_ = str(体.get("id") or "").strip()
            if not id_:
                id_ = str(int(time.time() * 1000))
            # 找到就覆盖，找不到就新增
            找到 = False
            for 项 in 们:
                if 项.get("id") == id_:
                    项["名称"] = 名称 or 项.get("名称") or "未命名"
                    项["账号"] = 账号
                    if 密码:              # 空密码 = 不改
                        项["密码"] = 密码
                    找到 = True
                    break
            if not 找到:
                们.append({"id": id_, "名称": 名称 or 账号,
                          "账号": 账号, "密码": 密码})
            配置["账号们"] = 们
            if not 配置.get("当前账号"):
                配置["当前账号"] = 账号
            配置.pop("密码", None)
            if not _存校园配置(配置):
                return {"ok": False, "错误": "配置写不进去"}
            return {"ok": True, "说明": "保存了", "id": id_}

        if 动作 == "delete":
            id_ = str(体.get("id") or "")
            新们 = [x for x in 们 if x.get("id") != id_ and x.get("账号") != id_]
            if len(新们) == len(们):
                return {"ok": False, "错误": "没找到这个账号"}
            if not 新们:
                return {"ok": False, "错误": "至少要留一个账号"}
            配置["账号们"] = 新们
            当前 = _当前账号(配置)
            if not 当前 or 当前.get("id") == id_:
                配置["当前账号"] = 新们[0].get("账号")
            _存校园配置(配置)
            return {"ok": True, "说明": "删了"}

        if 动作 == "use":
            id_ = str(体.get("id") or 体.get("账号") or "")
            目标 = next((x for x in 们
                       if x.get("id") == id_ or x.get("账号") == id_), None)
            if not 目标:
                return {"ok": False, "错误": "没找到这个账号"}
            配置["账号们"] = 们
            配置["当前账号"] = 目标.get("账号")
            if not _存校园配置(配置):
                return {"ok": False, "错误": "配置写不进去"}
            return {"ok": True, "说明": "切到 %s（%s）"
                                    % (目标.get("名称"), 目标.get("账号"))}

    # ---------- 任务管理 ----------
    if 动作 in ("run", "install"):
        if not os.path.exists(脚本):
            return {"ok": False, "错误": "脚本还没部署（缺 %s）" % 脚本}
    if 动作 == "status":
        _, 出 = 运行(["schtasks", "/query", "/tn", 校园网任务, "/fo", "list"], 15)
        有任务 = "任务名" in (出 or "") or "TaskName" in (出 or "")
        日志 = os.path.join(os.path.dirname(脚本), "校园网登录.log")
        最近 = ""
        if os.path.exists(日志):
            try:
                with io.open(日志, encoding="utf-8", errors="replace") as f:
                    行们 = f.readlines()[-6:]
                最近 = "".join(行们)
            except Exception:
                最近 = ""
        配置 = _读校园配置()
        当前 = _当前账号(配置) or {}
        return {"ok": True, "已安装": 有任务, "任务名": 校园网任务,
                "脚本": 脚本, "最近日志": 最近,
                "当前账号": 当前.get("账号") or "",
                "当前名称": 当前.get("名称") or "",
                "账号数": len(_账号们(配置))}
    if 动作 == "run":
        码, 出 = 运行([sys.executable, 脚本], 180)
        return {"ok": 码 == 0, "退出码": 码, "输出": (出 or "")[-800:]}
    if 动作 == "install":
        命令 = '"%s" "%s"' % (sys.executable, 脚本)
        结果们 = []
        码1, 出1 = 运行(["schtasks", "/create", "/tn", 校园网任务,
                      "/tr", 命令, "/sc", "minute", "/mo", "5",
                      "/ru", "SYSTEM", "/rl", "highest", "/f"], 40)
        结果们.append("每5分钟: %s" % ("OK" if 码1 == 0 else (出1 or "")[:80]))
        码2, 出2 = 运行(["schtasks", "/create", "/tn", 校园网任务 + "-开机",
                      "/tr", 命令, "/sc", "onstart",
                      "/ru", "SYSTEM", "/rl", "highest", "/f"], 40)
        结果们.append("开机: %s" % ("OK" if 码2 == 0 else (出2 or "")[:80]))
        return {"ok": 码1 == 0 or 码2 == 0, "任务": 结果们}
    if 动作 == "uninstall":
        运行(["schtasks", "/delete", "/tn", 校园网任务, "/f"], 20)
        运行(["schtasks", "/delete", "/tn", 校园网任务 + "-开机", "/f"], 20)
        return {"ok": True, "说明": "任务删了（当前连接不受影响）"}
    return {"ok": False, "错误": "动作只有 status/run/install/uninstall/"
                                "accounts/save/delete/use"}



# ---------------------------------------------------------------- 小米云
小米会话 = os.path.join(服务目录, "mi_session.json")
_米缓存 = {"设备": [], "时间": 0.0, "错误": ""}
_米扫码 = {"线程": None, "状态": "空闲", "错误": "", "用户": ""}


# 传感器型号 → 该读哪些属性（siid, piid, 标签, 单位）
# 来源：https://home.miot-spec.com/spec/<型号>，不同型号的 siid 完全不同，不能猜
传感器规范 = {
    "miaomiaoce.sensor_ht.t2": [(2, 1, "温度", "℃"), (2, 2, "湿度", "%"),
                                (3, 1, "电量", "%")],
    "miaomiaoce.sensor_ht.t9": [(3, 1001, "温度", "℃"), (3, 1002, "湿度", "%"),
                                (2, 1003, "电量", "%")],
    "xiaomi.sensor_occupy": [(2, 1078, "状态", ""), (2, 1005, "光照", "lx"),
                             (3, 1003, "电量", "%")],
    "isa.magnet": [(2, 2, "状态", ""), (2, 1, "光照", "lx"), (3, 1, "电量", "%")],
    "miaomiaoce.sensor_ht": [(2, 1, "温度", "℃"), (2, 2, "湿度", "%")],
}

# 什么设备能开关（型号里带这些关键词的）
开关关键词 = ("plug", "outlet", "switch", "light", "lamp", "bulb",
            "airc", "fan", "hood", "diffuser", "cooker")


def 设备能力(型号: str) -> str:
    """返回 传感器 / 开关 / 只读。"""
    m = (型号 or "").lower()
    for 前缀 in 传感器规范:
        if 前缀 in m:
            return "传感器"
    if any(k in m for k in 开关关键词):
        return "开关"
    return "只读"


def _读传感器值(云, 设备们: list):
    """批量读在线传感器的读数，一个请求搞定（按 50 个一批）。"""
    参数 = []
    索引 = []
    for d in 设备们:
        if not d.get("在线"):
            continue
        型号 = (d.get("型号") or "").lower()
        命中 = None
        for 前缀, 属性们 in 传感器规范.items():
            if 前缀 in 型号:
                命中 = 属性们
                break
        if not 命中:
            continue
        for siid, piid, 标签, 单位 in 命中:
            参数.append({"did": d["did"], "siid": siid, "piid": piid})
            索引.append((d["did"], 标签, 单位))
    if not 参数:
        return
    结果 = {}
    for 起 in range(0, len(参数), 50):
        批 = 参数[起:起 + 50]
        r = 云._调接口("/miotspec/prop/get", {"params": 批})
        if not r.get("ok"):
            continue
        for x in (r.get("数据") or {}).get("result") or []:
            if x.get("code") != 0:
                continue
            结果[(x.get("did"), x.get("siid"), x.get("piid"))] = x.get("value")
    # 塞回设备
    for 项 in 参数:
        for d in 设备们:
            if d.get("did") != 项["did"]:
                continue
            编号 = (项["did"], 项["siid"], 项["piid"])
            if 编号 not in 结果:
                continue
            值 = 结果[编号]
            for did, 标签, 单位 in 索引:
                if did != 项["did"]:
                    continue
                # 按 siid/piid 找回标签
                for siid, piid, 名, 位 in (传感器规范.get(
                        next((k for k in 传感器规范
                              if k in (d.get("型号") or "").lower()), ""), []) or []):
                    if siid == 项["siid"] and piid == 项["piid"]:
                        标签, 单位 = 名, 位
                        break
                值 = 结果[编号]
                if 标签 == "状态":
                    型号 = (d.get("型号") or "").lower()
                    if "occupy" in 型号:
                        值 = "有人" if 值 == 1 else "无人"
                    elif "magnet" in 型号:
                        值 = "关闭" if 值 else "打开"
                d.setdefault("值", []).append(
                    {"标签": 标签, "值": 值, "单位": 单位})
                break
            break


def _米模块():
    """延迟导入：小米云只在用到时才加载。

    它可能躺在两个地方：agent 旁边（_控制台）或者 _服务 目录。
    """
    import importlib

    if "小米云" not in sys.modules:
        for 目录 in (os.path.dirname(os.path.abspath(__file__)), 服务目录):
            if os.path.exists(os.path.join(目录, "小米云.py")):
                if 目录 not in sys.path:
                    sys.path.insert(0, 目录)
                break
    return importlib.import_module("小米云")


def _新米实例():
    模块 = _米模块()
    云 = 模块.小米云()
    if not 云.读会话(小米会话):
        return None
    return 云


def 小米(动作: str = "devices", 体: dict | None = None) -> dict:
    """服务器上的小米云：拉设备、控制、扫码登录。"""
    体 = 体 or {}

    if 动作 == "status":
        云 = _新米实例()
        return {"ok": True,
                "已登录": 云 is not None,
                "用户": (str(云.用户ID) if 云 else ""),
                "会话文件": os.path.exists(小米会话),
                "缓存设备数": len(_米缓存["设备"]),
                "缓存时间": _米缓存["时间"],
                "扫码": _米扫码["状态"],
                "错误": _米缓存["错误"]}

    if 动作 == "devices":
        强制 = bool(体.get("刷新"))
        现在 = time.time()
        if not 强制 and _米缓存["设备"] and (现在 - _米缓存["时间"] < 60):
            return {"ok": True, "设备": _米缓存["设备"], "缓存": True,
                    "时间": _米缓存["时间"]}
        云 = _新米实例()
        if not 云:
            return {"ok": False, "错误": "服务器上还没登录（先扫码）"}
        结果 = 云.设备列表()
        if not 结果.get("ok"):
            _米缓存["错误"] = 结果.get("错误") or "拉取失败"
            return {"ok": False, "错误": _米缓存["错误"]}
        设备 = 结果.get("设备") or []
        for d in 设备:
            d["_源"] = "云"
            d["能力"] = 设备能力(d.get("型号") or "")
        try:
            _读传感器值(云, 设备)      # 顺手把传感器的读数也读了
        except Exception as e:
            写日志("读传感器值失败：%s" % e)
        设备.sort(key=lambda d: (not bool(d.get("在线")), d.get("名称") or ""))
        _米缓存.update({"设备": 设备, "时间": 现在, "错误": ""})
        return {"ok": True, "设备": 设备, "缓存": False, "时间": 现在}

    if 动作 == "control":
        did = str(体.get("did") or "").strip()
        if not did:
            return {"ok": False, "错误": "缺 did"}
        打开 = bool(体.get("打开"))
        云 = _新米实例()
        if not 云:
            return {"ok": False, "错误": "服务器上还没登录"}
        结果 = 云.开关(did, 打开)
        if not 结果.get("ok"):
            return 结果
        数据 = 结果.get("数据") or {}
        if isinstance(数据.get("result"), list) and 数据["result"]:
            码 = 数据["result"][0].get("code")
            if 码 not in (0, None):
                return {"ok": False, "错误": "设备拒绝（code=%s）" % 码}
        _米缓存["时间"] = 0          # 控制完清缓存，下次重新拉
        return {"ok": True, "说明": "已%s" % ("打开" if 打开 else "关闭")}

    if 动作 == "read":
        did = str(体.get("did") or "").strip()
        参数们 = 体.get("params") or []
        if not did or not 参数们:
            return {"ok": False, "错误": "要 did 和 params"}
        云 = _新米实例()
        if not 云:
            return {"ok": False, "错误": "服务器上还没登录"}
        结果 = 云._调接口("/miotspec/prop/get", {"params": [
            {"did": did, "siid": int(x.get("siid") or 2),
             "piid": int(x.get("piid") or 1)} for x in 参数们]})
        if not 结果.get("ok"):
            return 结果
        return {"ok": True, "值": (结果.get("数据") or {}).get("result") or []}

    if 动作 == "qr":
        if _米扫码["状态"] == "等待":
            return {"ok": True, "状态": "等待", "说明": "已经在等了"}
        云 = _米模块().小米云()
        结果 = 云.要二维码()
        if not 结果.get("ok"):
            return {"ok": False, "错误": 结果.get("错误")}
        import base64 as _b64
        图 = os.path.join(os.path.dirname(小米会话), "小米二维码.png")
        os.makedirs(os.path.dirname(图), exist_ok=True)
        with open(图, "wb") as f:
            f.write(_b64.b64decode(结果["图片"]))
        _米扫码.update({"状态": "等待", "错误": "", "用户": ""})

        def 等():
            try:
                等结果 = 云.等扫码()
                if 等结果.get("ok"):
                    云.存会话(小米会话)
                    _米扫码.update({"状态": "成功",
                                    "用户": str(云.用户ID or "")})
                    _米缓存["时间"] = 0
                else:
                    _米扫码.update({"状态": "失败",
                                    "错误": 等结果.get("错误") or "扫码失败"})
            except Exception as 异常:
                _米扫码.update({"状态": "失败", "错误": str(异常)})

        线程 = threading.Thread(target=等, daemon=True)
        线程.start()
        _米扫码["线程"] = 线程
        return {"ok": True, "状态": "等待",
                "图片": 结果["图片"], "超时": 结果.get("超时")}

    if 动作 == "qr状态":
        return {"ok": True, "状态": _米扫码["状态"],
                "错误": _米扫码["错误"], "用户": _米扫码["用户"]}

    if 动作 == "logout":
        try:
            if os.path.exists(小米会话):
                os.remove(小米会话)
        except Exception:
            pass
        _米缓存.update({"设备": [], "时间": 0, "错误": ""})
        return {"ok": True, "说明": "服务器上的登录态清了"}

    return {"ok": False, "错误": "动作只有 status/devices/control/read/qr/qr状态/logout"}


def 放行端口(端口: int, 名称: str = "") -> dict:
    """给某个端口加入站放行规则（重复调用不会报错）。"""
    端口 = int(端口)
    名 = 名称 or ("edge-放行-%d" % 端口)
    # 先删同名的旧规则，再建新的（避免重复堆规则）
    运行(["netsh", "advfirewall", "firewall", "delete", "rule",
          "name=" + 名], 15)
    码, 出 = 运行(["netsh", "advfirewall", "firewall", "add", "rule",
                   "name=" + 名, "dir=in", "action=allow",
                   "protocol=TCP", "localport=%d" % 端口, "profile=any"], 25)
    在 = False
    try:
        _, 查 = 运行(["netsh", "advfirewall", "firewall", "show", "rule",
                      "name=" + 名], 15)
        在 = 名 in (查 or "")
    except Exception:
        pass
    return {"ok": 码 == 0, "规则": 名, "已存在": 在,
            "说明": "放行了 %d" % 端口 if 码 == 0 else (出 or "加规则失败")}


def 仓库服务(动作: str = "status") -> dict:
    """启停文件仓库网页（8090）。只在服务器本机跑，不依赖谁开电脑。"""
    脚本 = 仓库服务脚本
    if not os.path.exists(脚本):
        return {"ok": False, "错误": "仓库服务还没部署（缺 %s）" % 脚本}
    在听 = 仓库端口在听()
    if 动作 == "status":
        return {"ok": True, "运行": 在听, "端口": 8090,
                "说明": "在跑" if 在听 else "没在跑"}
    if 动作 == "start":
        if 在听:
            return {"ok": True, "说明": "本来就在跑"}
        try:
            进程 = subprocess.Popen(
                [sys.executable, 脚本], cwd=os.path.dirname(脚本),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _仓库进程["句柄"] = 进程
            for _ in range(20):
                time.sleep(0.4)
                if 仓库端口在听():
                    return {"ok": True, "说明": "起来了", "pid": 进程.pid}
            return {"ok": False, "错误": "启动了但端口没通（看 仓库服务.log）"}
        except Exception as 异常:
            return {"ok": False, "错误": str(异常)}
    if 动作 == "stop":
        结果 = []
        try:
            _, 出 = 运行(["netstat", "-ano"], 20)
            for 行 in (出 or "").splitlines():
                段 = 行.split()
                if len(段) >= 5 and 段[1].endswith(":8090") and "LISTENING" in 行.upper():
                    if 段[-1].isdigit() and 段[-1] not in 结果:
                        运行(["taskkill", "/f", "/pid", 段[-1]], 10)
                        结果.append(段[-1])
        except Exception:
            pass
        time.sleep(1)
        return {"ok": not 仓库端口在听(), "说明": "停了 %d 个进程" % len(结果),
                "运行": 仓库端口在听()}
    if 动作 == "install":
        # 建开机自启任务（SYSTEM），服务器重启后自己起来
        任务名 = str(配置.get("仓库任务名") or "文件仓库")
        命令 = '"%s" "%s"' % (sys.executable, 脚本)
        码, 出 = 运行(["schtasks", "/create", "/tn", 任务名, "/tr", 命令,
                      "/sc", "onstart", "/ru", "SYSTEM", "/rl", "highest",
                      "/f"], 40)
        if 码 != 0:
            return {"ok": False, "错误": (出 or "建任务失败")[:200]}
        # 建完立刻跑一次
        运行(["schtasks", "/run", "/tn", 任务名], 20)
        for _ in range(15):
            time.sleep(0.4)
            if 仓库端口在听():
                break
        return {"ok": True, "说明": "开机自启装好了，现在也在跑",
                "运行": 仓库端口在听()}
    if 动作 == "uninstall":
        运行(["schtasks", "/delete", "/tn", str(配置.get("仓库任务名") or "文件仓库"), "/f"], 20)
        return {"ok": True, "说明": "自启任务删了（服务还在跑的话要手动停）"}
    return {"ok": False, "错误": "动作只有 start/stop/status/install/uninstall"}


def 响一声(时长: int = 400, 频率: int = 880) -> dict:
    """让服务器叫一声，用来确认"这台机器还活着、我在跟它说话"。

    注意：agent 跑在计划任务（SYSTEM，session 0）里，**session 0 没有音频设备**。
    所以先试 winsound（可能只有主板蜂鸣器），再试系统声音，把结果如实报回来。
    """
    import winsound
    记录 = []

    def 试(名字, 函数):
        try:
            函数()
            记录.append("%s：成功" % 名字)
            return True
        except Exception as 异常:
            记录.append("%s：%s" % (名字, 异常))
            return False

    ok = 试("蜂鸣器 Beep(%d,%d)" % (频率, 时长),
           lambda: winsound.Beep(int(频率), int(时长)))
    if not ok:
        ok = 试("系统提示音",
               lambda: winsound.PlaySound("SystemAsterisk",
                                          winsound.SND_ALIAS | winsound.SND_ASYNC))
    # 顺带把音频设备报回去，方便判断"是没设备还是没权限"
    设备们 = []
    try:
        _, 出 = 运行PS("Get-CimInstance Win32_SoundDevice | "
                     "Select-Object Name,Status | ConvertTo-Json -Compress", 15)
        数据 = _取JSON(出) or []
        if isinstance(数据, dict):
            数据 = [数据]
        设备们 = [d.get("Name") for d in 数据 if d.get("Name")]
    except Exception:
        pass
    # session 0 是没有桌面的，声音走不到音箱；查一下有没有登录的桌面会话
    用户会话 = []
    try:
        _, 出用户 = 运行(["query", "user"], 8)
        for 行 in (出用户 or "").splitlines():
            行 = 行.strip()
            if not 行:
                continue
            # "没有用户" / "No User" / "* 没有用户" 都是没人登录，别当会话
            小写 = 行.lower().lstrip("* ").strip()
            if ("没有用户" in 行 or "no user" in 小写
                    or 行.startswith("用户名") or "USERNAME" in 行.upper()):
                continue
            if "  " in 行 and (">" in 行 or "Active" in 行):
                用户会话.append(行)
    except Exception:
        pass
    有桌面 = bool(用户会话)
    if ok and 有桌面:
        说明 = "已执行（有登录桌面，应该能听到）"
    elif ok:
        说明 = "已执行（当前是系统会话，没有桌面音频；听不到是正常的）"
    else:
        说明 = "没响成"
    return {"ok": bool(ok), "记录": 记录, "音频设备": 设备们,
            "会话": os.environ.get("SESSIONNAME") or "",
            "用户会话": 用户会话[:4], "有桌面": 有桌面, "说明": 说明}


def 智能家居() -> dict:
    """只挑米家设备出来，单独给"智能家居"页用。"""
    数据 = (取扫描().get("数据") or {})
    全部 = 数据.get("设备") or []
    米家 = [x for x in 全部 if x.get("米家")]
    分类 = {}
    for x in 米家:
        类型 = x.get("类型") or "智能设备"
        分类[类型] = 分类.get(类型, 0) + 1
    在线 = [x for x in 米家 if x.get("在线")]
    return {"ok": True, "设备": 米家, "分类": 分类,
            "总数": len(米家), "在线": len(在线),
            "扫描时间": 数据.get("时间"), "扫描耗时": 数据.get("耗时"),
            "扫描中": bool(数据.get("扫描中")),
            "网段": 数据.get("网段"), "网关": 数据.get("网关")}


def 取扫描() -> dict:
    with _扫描锁:
        return {"ok": True, "数据": dict(_扫描结果), **_扫描器状态}


def _扫描循环():
    """
    每 30 秒快速刷一遍（只 ping 已知），每 2 分钟全量一次。
    """
    time.sleep(8)      # 等系统起来
    上次全扫 = 0.0
    while True:
        try:
            全 = time.time() - 上次全扫 > 120 or not _扫描结果.get("设备")
            if 全:
                上次全扫 = time.time()
            扫一次(快速=not 全)
        except Exception:
            写日志("局域网扫描出错：%s" % traceback.format_exc())
        time.sleep(30)


def 启动扫描():
    threading.Thread(target=_扫描循环, daemon=True).start()


# ---------------------------------------------------------------- 文件仓库
# 独立于站点目录，专门放备份和开发过程要推上去的文件。
# 走 HTTP 而不是 SMB：SMB 只能看到共享里的东西，仓库在共享外面。

仓库目录 = 配置.get("仓库目录") or os.path.join(本目录, "仓库")


def 仓库根() -> str:
    路径 = os.path.abspath(仓库目录)
    try:
        os.makedirs(路径, exist_ok=True)
    except Exception:
        pass
    return 路径


def 仓库路径(相对: str) -> str:
    相对 = (相对 or "").replace("/", "\\").strip("\\")
    根 = 仓库根()
    全 = os.path.abspath(os.path.join(根, 相对))
    if 全 != 根 and not 全.startswith(根 + os.sep):
        raise ValueError("路径越界了")
    return 全


def 仓库列表(相对: str) -> dict:
    路径 = 仓库路径(相对)
    if not os.path.isdir(路径):
        return {"ok": False, "错误": "目录不存在：%s" % (相对 or "仓库根")}
    项们 = []
    try:
        with os.scandir(路径) as 迭代:
            for 项 in 迭代:
                try:
                    信息 = 项.stat()
                    项们.append({"名称": 项.name, "目录": 项.is_dir(),
                                "大小": 信息.st_size, "修改": 信息.st_mtime})
                except OSError:
                    continue
    except OSError as 异常:
        return {"ok": False, "错误": str(异常)}
    项们.sort(key=lambda x: (not x["目录"], x["名称"].lower()))
    return {"ok": True, "项们": 项们, "相对": 相对, "仓库": 仓库根()}


def 仓库建目录(相对: str) -> dict:
    名称 = (相对 or "").replace("/", "\\").strip("\\")
    if not 名称:
        return {"ok": False, "错误": "没给路径"}
    if any(c in 名称 for c in '*?"<>|'):
        return {"ok": False, "错误": "名字里有不能用的字符"}
    路径 = 仓库路径(名称)
    if os.path.exists(路径):
        return {"ok": False, "错误": "已经有同名的了"}
    try:
        os.makedirs(路径)
        return {"ok": True, "说明": "建好了"}
    except Exception as 异常:
        return {"ok": False, "错误": str(异常)}


def 仓库改名(相对: str, 新名: str) -> dict:
    新名 = (新名 or "").strip().strip("\\/")
    if not 新名 or any(c in 新名 for c in '\\/:*?"<>|'):
        return {"ok": False, "错误": "名字不合法"}
    源 = 仓库路径(相对)
    if not os.path.exists(源):
        return {"ok": False, "错误": "没了"}
    目的 = os.path.join(os.path.dirname(源), 新名)
    if os.path.exists(目的) and os.path.abspath(目的) != os.path.abspath(源):
        return {"ok": False, "错误": "已经有同名的了"}
    try:
        os.rename(源, 目的)
        return {"ok": True, "说明": "改好了"}
    except Exception as 异常:
        return {"ok": False, "错误": str(异常)}


def 仓库删除(相对们: list) -> dict:
    if not 相对们:
        return {"ok": False, "错误": "没给路径"}
    回收 = 仓库路径("_回收站\\" + time.strftime("%Y%m%d-%H%M%S"))
    try:
        os.makedirs(回收, exist_ok=True)
    except Exception as 异常:
        return {"ok": False, "错误": "建回收站失败：%s" % 异常}
    成功 = 0
    失败 = []
    for 相对 in 相对们:
        try:
            源 = 仓库路径(相对)
        except Exception as 异常:
            失败.append("%s：%s" % (相对, 异常))
            continue
        if not os.path.exists(源):
            失败.append("%s：不在了" % 相对)
            continue
        名 = os.path.basename(源)
        目的 = os.path.join(回收, 名)
        i = 1
        while os.path.exists(目的):
            基, 扩 = os.path.splitext(名)
            目的 = os.path.join(回收, "%s(%d)%s" % (基, i, 扩))
            i += 1
        try:
            shutil.move(源, 目的)
            成功 += 1
        except Exception as 异常:
            失败.append("%s：%s" % (相对, 异常))
    if 失败 and not 成功:
        return {"ok": False, "错误": "；".join(失败[:3])}
    return {"ok": True, "说明": "移走 %d 项到 _回收站" % 成功, "失败": 失败}


def 仓库收文件(相对: str, 长度: int, 读) -> dict:
    """流式收：读多少写多少，大文件也不吃内存。"""
    开始 = time.time()
    try:
        return _仓库收文件(相对, 长度, 读, 开始)
    except Exception as 异常:
        写日志("收文件异常 %s：%s" % (相对, traceback.format_exc()))
        return {"ok": False, "错误": str(异常)}


def _仓库收文件(相对: str, 长度: int, 读, 开始: float) -> dict:
    路径 = 仓库路径(相对)
    os.makedirs(os.path.dirname(路径), exist_ok=True)
    临时 = 路径 + ".part"
    已收 = 0
    try:
        with open(临时, "wb") as 出:
            while 已收 < 长度:
                块 = 读(min(256 * 1024, 长度 - 已收))
                if not 块:
                    break
                出.write(块)
                已收 += len(块)
        if 已收 != 长度:
            os.remove(临时)
            写日志("上传不完整 %s：收到 %d/%d 字节，用时 %.1f 秒"
                  % (相对, 已收, 长度, time.time() - 开始))
            return {"ok": False, "错误": "只收到 %d/%d 字节" % (已收, 长度)}
        os.replace(临时, 路径)
        return {"ok": True, "大小": 已收, "用时": round(time.time() - 开始, 1)}
    except Exception as 异常:
        try:
            os.remove(临时)
        except Exception:
            pass
        return {"ok": False, "错误": str(异常)}


# ---------------------------------------------------------------- 插着的盘 → 仓库（NAS 式备份）
# 服务器自己读盘、本地复制，再逐文件校验大小；可选"校验通过后清空设备"。
# 全程走本机磁盘，不经过网络，速度就是盘本身的速度。

媒体分类 = {
    "照片": {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp", ".tif", ".tiff",
             ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2", ".srw", ".pef"},
    "视频": {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".lrf", ".3gp", ".mts", ".m2ts",
             ".insv", ".flv", ".wmv", ".webm", ".ts"},
}
设备类型名 = {2: "可移动", 3: "本地磁盘", 4: "网络盘", 5: "光驱", 6: "内存盘"}

设备锁 = threading.Lock()
设备任务 = {
    "状态": "空闲", "盘符": "", "目标": "", "当前": "", "当前大小": 0,
    "已数": 0, "总数": 0, "已字节": 0, "总字节": 0, "速度": 0.0,
    "错误": "", "开始": 0.0, "完成": 0.0, "跳过": 0, "失败": 0,
    "清空": False, "只要": "全部",
}
设备取消 = threading.Event()


def _取卷标(盘: str):
    卷标 = ctypes.create_unicode_buffer(261)
    文件系统 = ctypes.create_unicode_buffer(261)
    序号 = wintypes.DWORD()
    最大组件 = wintypes.DWORD()
    标志 = wintypes.DWORD()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(盘 + "\\"), 卷标, 261, ctypes.byref(序号),
        ctypes.byref(最大组件), ctypes.byref(标志), 文件系统, 261)
    if not ok:
        raise OSError("读卷信息失败")
    return 卷标.value, 文件系统.value


def _取容量(盘: str):
    可用 = ctypes.c_ulonglong(0)
    总量 = ctypes.c_ulonglong(0)
    总可用 = ctypes.c_ulonglong(0)
    ok = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        ctypes.c_wchar_p(盘 + "\\"), ctypes.byref(可用),
        ctypes.byref(总量), ctypes.byref(总可用))
    if not ok:
        raise OSError("读容量失败")
    return 总量.value, 可用.value


def 设备列表() -> dict:
    """服务器上插着的盘（含固定磁盘），标出类型和剩余空间。"""
    if os.name != "nt":
        return {"ok": False, "错误": "这个功能只支持 Windows"}
    盘们 = ctypes.windll.kernel32.GetLogicalDrives()
    结果 = []
    for i in range(26):
        if not (盘们 & (1 << i)):
            continue
        盘 = chr(65 + i) + ":"
        类型 = ctypes.windll.kernel32.GetDriveTypeW(盘 + "\\")
        项 = {"盘符": 盘, "类型": 设备类型名.get(类型, "未知"), "类型码": 类型}
        if 类型 in (2, 3, 5):
            try:
                总量, 可用 = _取容量(盘)
                项["总"] = 总量
                项["可用"] = 可用
            except Exception:
                项["总"] = 0
                项["可用"] = 0
            try:
                卷标, 文件系统 = _取卷标(盘)
                项["卷标"] = 卷标
                项["文件系统"] = 文件系统
            except Exception:
                项["卷标"] = ""
                项["文件系统"] = ""
        结果.append(项)
    return {"ok": True, "设备": 结果}


def _扫设备(根: str, 只要: str = "全部") -> list:
    """扫媒体文件。只要 = 全部 / 照片 / 视频 / 其他。"""
    文件们 = []
    for 目录, 子目录们, 文件名们 in os.walk(根):
        子目录们[:] = [d for d in 子目录们
                      if d not in ("System Volume Information", "$RECYCLE.BIN")]
        for 名 in 文件名们:
            扩展 = os.path.splitext(名)[1].lower()
            类 = "其他"
            for 类别, 扩展们 in 媒体分类.items():
                if 扩展 in 扩展们:
                    类 = 类别
                    break
            if 只要 != "全部" and 类 != 只要:
                continue
            全 = os.path.join(目录, 名)
            try:
                大小 = os.path.getsize(全)
            except OSError:
                continue
            文件们.append({
                "本地": 全,
                "相对": os.path.relpath(全, 根).replace("\\", "/"),
                "大小": 大小,
                "类别": 类,
            })
    文件们.sort(key=lambda x: x["相对"].lower())
    return 文件们


def 设备扫描(盘符: str, 只要: str = "全部") -> dict:
    盘 = (盘符 or "").strip().upper()
    if not re.fullmatch(r"[A-Z]:", 盘):
        return {"ok": False, "错误": "盘符不对，应该像 G: 这样"}
    if not os.path.isdir(盘 + "\\"):
        return {"ok": False, "错误": "这个盘现在不在"}
    文件们 = _扫设备(盘 + "\\", 只要)
    汇总 = {}
    for 项 in 文件们:
        桶 = 汇总.setdefault(项["类别"], {"数": 0, "字节": 0})
        桶["数"] += 1
        桶["字节"] += 项["大小"]
    最大 = sorted(文件们, key=lambda x: -x["大小"])[:8]
    return {
        "ok": True,
        "盘符": 盘,
        "只要": 只要,
        "总数": len(文件们),
        "总字节": sum(x["大小"] for x in 文件们),
        "汇总": 汇总,
        "样本": [{"相对": x["相对"], "大小": x["大小"], "类别": x["类别"]} for x in 最大],
    }


def _设备进度(**变更):
    with 设备锁:
        设备任务.update(变更)


def 设备状态() -> dict:
    with 设备锁:
        数据 = dict(设备任务)
    if 数据["状态"] == "复制中" and 数据["开始"]:
        用时 = max(time.time() - 数据["开始"], 0.001)
        数据["速度"] = round(数据["已字节"] / 用时 / 1024 / 1024, 1)
        剩余 = 数据["总字节"] - 数据["已字节"]
        if 数据["速度"] > 0:
            数据["剩余秒"] = int(剩余 / (数据["速度"] * 1024 * 1024))
    return {"ok": True, "数据": 数据}


def _复制到仓库(源: str, 目的: str):
    临时 = 目的 + ".part"
    os.makedirs(os.path.dirname(目的), exist_ok=True)
    try:
        with open(源, "rb") as 入, open(临时, "wb") as 出:
            while True:
                if 设备取消.is_set():
                    raise InterruptedError("用户取消")
                块 = 入.read(1024 * 1024)
                if not 块:
                    break
                出.write(块)
                with 设备锁:
                    设备任务["已字节"] += len(块)
        os.replace(临时, 目的)
    except Exception:
        try:
            os.remove(临时)
        except Exception:
            pass
        raise


def _设备备份线程(盘: str, 目标相对: str, 清空: bool, 只要: str):
    开始 = time.time()
    try:
        目标根 = 仓库路径(目标相对)
        os.makedirs(目标根, exist_ok=True)
        _设备进度(状态="扫描中", 开始=开始, 错误="", 当前="", 已数=0, 总数=0,
                  已字节=0, 总字节=0, 跳过=0, 失败=0)
        文件们 = _扫设备(盘 + "\\", 只要)
        总字节 = sum(x["大小"] for x in 文件们)
        _设备进度(状态="复制中", 总数=len(文件们), 总字节=总字节, 已字节=0)
        已数 = 0
        删了 = 0
        # 第一遍：仓库里已经有、且大小一致的，直接删源 —— 不占时间，也不挡后面
        剩下的 = []
        for 项 in 文件们:
            目的 = os.path.join(目标根, 项["相对"].replace("/", "\\"))
            if os.path.isfile(目的) and os.path.getsize(目的) == 项["大小"]:
                with 设备锁:
                    设备任务["已字节"] += 项["大小"]
                    设备任务["跳过"] += 1
                已数 += 1
                _设备进度(已数=已数, 当前=项["相对"], 当前大小=项["大小"])
                if 清空:
                    try:
                        os.remove(项["本地"])
                        删了 += 1
                    except Exception as 异常:
                        写日志("清空设备失败 %s：%s" % (项["本地"], 异常))
            else:
                剩下的.append(项)

        # 第二遍：真正要传的，传一个校验一个，校验过就删源
        for 项 in 剩下的:
            if 设备取消.is_set():
                _设备进度(状态="已取消", 完成=time.time())
                写日志("设备备份取消：%s → %s（%d/%d，删了 %d）"
                     % (盘, 目标相对, 已数, len(文件们), 删了))
                return
            目的 = os.path.join(目标根, 项["相对"].replace("/", "\\"))
            _设备进度(当前=项["相对"], 当前大小=项["大小"])
            已备份 = False
            try:
                _复制到仓库(项["本地"], 目的)
                if os.path.getsize(目的) != 项["大小"]:
                    raise OSError("复制后大小对不上")
                已备份 = True
            except InterruptedError:
                _设备进度(状态="已取消", 完成=time.time())
                写日志("设备备份取消（复制中）：%s → %s（已数 %d，删了 %d）"
                     % (盘, 目标相对, 已数, 删了))
                return
            except Exception as 异常:
                with 设备锁:
                    设备任务["失败"] += 1
                写日志("设备备份失败 %s：%s" % (项["本地"], 异常))
            已数 += 1
            _设备进度(已数=已数)
            if 已备份 and 清空:
                try:
                    os.remove(项["本地"])
                    删了 += 1
                except Exception as 异常:
                    写日志("清空设备失败 %s：%s" % (项["本地"], 异常))

        写日志("设备备份完成：%s → %s，%d/%d 个，跳过 %d，失败 %d，删了 %d"
             % (盘, 目标相对, 已数, len(文件们), 设备任务["跳过"],
                设备任务["失败"], 删了))
        _设备进度(状态="完成", 完成=time.time(), 当前="")
    except Exception as 异常:
        写日志("设备备份异常：%s" % traceback.format_exc())
        _设备进度(状态="失败", 错误=str(异常), 完成=time.time())


def 开始设备备份(盘符: str, 目标相对: str, 清空: bool = False,
                 只要: str = "全部") -> dict:
    with 设备锁:
        当前 = 设备任务["状态"]
    if 当前 in ("扫描中", "复制中", "清理中"):
        return {"ok": False, "错误": "上一轮还没跑完（%s）" % 当前}
    盘 = (盘符 or "").strip().upper()
    if not re.fullmatch(r"[A-Z]:", 盘):
        return {"ok": False, "错误": "盘符不对，应该像 G: 这样"}
    if 盘 == "C:":
        return {"ok": False, "错误": "系统盘不能做这个"}
    if not os.path.isdir(盘 + "\\"):
        return {"ok": False, "错误": "这个盘现在不在"}
    目标相对 = (目标相对 or "").replace("\\", "/").strip("/")
    if not 目标相对:
        return {"ok": False, "错误": "没给目标目录"}
    try:
        仓库路径(目标相对)
    except Exception as 异常:
        return {"ok": False, "错误": "目标不合法：%s" % 异常}
    设备取消.clear()
    _设备进度(状态="准备中", 盘符=盘, 目标=目标相对, 清空=bool(清空),
              只要=只要 or "全部", 错误="", 开始=time.time())
    threading.Thread(target=_设备备份线程, args=(盘, 目标相对, bool(清空), 只要 or "全部"),
                     daemon=True).start()
    return {"ok": True, "说明": "开始了", "数据": 设备状态()["数据"]}


def 取消设备备份() -> dict:
    设备取消.set()
    return {"ok": True, "说明": "已请求取消，传完当前文件就停"}



# 全部走 Windows 自带接口（ctypes），不起进程、不装东西。
# CPU / 内存 / 网卡每 1.5 秒采一次放进缓存，接口只读缓存，不会拖慢请求。

_性能缓存 = {"时间": 0.0, "数据": {}}
_性能锁 = __import__("threading").Lock()
_上次CPU = None
_上次网卡 = None
_显卡缓存 = {"时间": 0.0, "数据": []}

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class _MIB_IFROW(ctypes.Structure):
    _fields_ = [
        ("wszName", wintypes.WCHAR * 256),
        ("dwIndex", wintypes.DWORD),
        ("dwType", wintypes.DWORD),
        ("dwMtu", wintypes.DWORD),
        ("dwSpeed", wintypes.DWORD),
        ("dwPhysAddrLen", wintypes.DWORD),
        ("bPhysAddr", wintypes.BYTE * 8),
        ("dwAdminStatus", wintypes.DWORD),
        ("dwOperStatus", wintypes.DWORD),
        ("dwLastChange", wintypes.DWORD),
        ("dwInOctets", wintypes.DWORD),
        ("dwInUcastPkts", wintypes.DWORD),
        ("dwInNUcastPkts", wintypes.DWORD),
        ("dwInDiscards", wintypes.DWORD),
        ("dwInErrors", wintypes.DWORD),
        ("dwInUnknownProtos", wintypes.DWORD),
        ("dwOutOctets", wintypes.DWORD),
        ("dwOutUcastPkts", wintypes.DWORD),
        ("dwOutNUcastPkts", wintypes.DWORD),
        ("dwOutDiscards", wintypes.DWORD),
        ("dwOutErrors", wintypes.DWORD),
        ("dwOutQLen", wintypes.DWORD),
        ("dwDescrLen", wintypes.DWORD),
        ("bDescr", wintypes.BYTE * 256),
    ]


_k32.GetSystemTimes.argtypes = [ctypes.POINTER(_FILETIME)] * 3
_k32.GetSystemTimes.restype = wintypes.BOOL
_k32.GetTickCount64.restype = ctypes.c_ulonglong


def _系统时间():
    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                               ctypes.byref(user)):
        return None

    def 值(ft):
        return (ft.hi << 32) | ft.lo

    return 值(idle), 值(kernel), 值(user)


def _CPU百分比():
    global _上次CPU
    现在 = _系统时间()
    if not 现在:
        return None
    上次 = _上次CPU
    _上次CPU = 现在
    if not 上次:
        return None
    空转 = 现在[0] - 上次[0]
    总 = (现在[1] - 上次[1]) + (现在[2] - 上次[2])
    if 总 <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * (1.0 - 空转 / 总)))


def _内存():
    状态 = _MEMORYSTATUSEX()
    状态.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not _k32.GlobalMemoryStatusEx(ctypes.byref(状态)):
        return {}
    总 = 状态.ullTotalPhys
    可用 = 状态.ullAvailPhys
    return {"总": 总, "可用": 可用, "已用": 总 - 可用,
            "比例": (总 - 可用) / 总 if 总 else 0}


def _磁盘们():
    位 = _k32.GetLogicalDrives()
    结果 = []
    for i in range(26):
        if not (位 >> i) & 1:
            continue
        盘 = chr(65 + i) + ":\\"
        类型 = _k32.GetDriveTypeW(盘)
        if 类型 not in (2, 3):      # 只看固定盘和可移动盘
            continue
        可用 = ctypes.c_ulonglong()
        总 = ctypes.c_ulonglong()
        自由 = ctypes.c_ulonglong()
        if not _k32.GetDiskFreeSpaceExW(盘, ctypes.byref(可用),
                                        ctypes.byref(总), ctypes.byref(自由)):
            continue
        总值 = 总.value
        if not 总值:
            continue
        结果.append({"盘符": 盘, "总": 总值, "可用": 自由.value,
                    "已用": 总值 - 自由.value,
                    "比例": (总值 - 自由.value) / 总值})
    结果.sort(key=lambda d: d["盘符"])
    return 结果


def _网卡累计():
    """整机累计收发字节数。

    GetIfTable 在新系统上只给 0，GetIfTable2 的结构又太容易对齐错，
    所以用 netstat -e：它是原生小程序（25ms），输出第一行数字就是
    Bytes 收/发，跟语言无关（按"第一个三个字段且后两个是数字"的行取）。
    """
    码, 出 = 运行(["netstat", "-e"], 8)
    if 码 != 0:
        return None
    for 行 in 出.splitlines():
        段 = 行.split()
        if len(段) == 3 and 段[1].isdigit() and 段[2].isdigit():
            return int(段[1]), int(段[2])
        if len(段) == 2 and 段[0].isdigit() and 段[1].isdigit():
            return int(段[0]), int(段[1])
    return None


def _网卡速率():
    global _上次网卡
    现在 = _网卡累计()
    时刻 = time.time()
    if not 现在:
        return {"上": 0.0, "下": 0.0}
    上次 = _上次网卡
    _上次网卡 = (现在, 时刻)
    if not 上次:
        return {"上": 0.0, "下": 0.0}
    (上次值, 上次时刻) = 上次
    间隔 = max(0.2, 时刻 - 上次时刻)

    def 差(新, 旧):
        d = 新 - 旧
        return d + (1 << 32) if d < 0 else d

    return {"上": 差(现在[1], 上次值[1]) / 间隔,
            "下": 差(现在[0], 上次值[0]) / 间隔}


def 显卡信息():
    if _显卡缓存["数据"] and time.time() - _显卡缓存["时间"] < 600:
        return _显卡缓存["数据"]
    try:
        码, 出 = 运行PS(
            "Get-CimInstance Win32_VideoController | "
            "Select-Object Name,DriverVersion,AdapterRAM | ConvertTo-Json -Compress", 20)
        数据 = _取JSON(出) or []
        if isinstance(数据, dict):
            数据 = [数据]
        结果 = []
        for d in 数据:
            名 = 数据_取(d, "Name") or "显卡"
            if "Oray" in 名 or "Remote" in 名 or "虚拟" in 名:
                continue
            结果.append({"名称": 名, "驱动": 数据_取(d, "DriverVersion") or "",
                        "显存": int(数据_取(d, "AdapterRAM") or 0)})
        _显卡缓存["数据"] = 结果
        _显卡缓存["时间"] = time.time()
    except Exception:
        pass
    return _显卡缓存["数据"]


def 数据_取(字典: dict, 键: str):
    for k in (键, 键.lower(), 键.capitalize()):
        if k in 字典:
            return 字典[k]
    return None


def 性能快照() -> dict:
    with _性能锁:
        数据 = dict(_性能缓存["数据"])
    数据["时间"] = datetime.now().strftime("%H:%M:%S")
    数据.setdefault("显卡", 显卡信息())
    return 数据


def _性能采样():
    上次时刻 = 0.0
    上次收 = 上次发 = 0
    while True:
        try:
            cpu = _CPU百分比()
            网 = _网卡速率()
            数据 = {
                "CPU": cpu,
                "内存": _内存(),
                "磁盘": _磁盘们(),
                "网卡": 网,
                "开机时长": _k32.GetTickCount64() / 1000.0,
                "核心数": os.cpu_count() or 0,
            }
            with _性能锁:
                _性能缓存["数据"] = 数据
                _性能缓存["时间"] = time.time()
        except Exception:
            traceback.print_exc()
        time.sleep(1.5)


def 启动性能采样():
    threading.Thread(target=_性能采样, daemon=True).start()


# ---------------------------------------------------------------- 状态

def 状态() -> dict:
    概览数据 = 概览()
    任务 = 概览数据.get("任务") or {}
    开, 进程号 = 端口监听(网页端口)
    网页 = 探测网页(网页端口) if 开 else {"ok": False, "状态码": 0}
    防火墙 = 概览数据.get("防火墙") or {"名称": 防火墙规则, "规则": []}
    站点 = {"目录": 站点目录, "存在": os.path.isdir(站点目录)}
    try:
        项们 = os.listdir(站点目录) if 站点["存在"] else []
        站点["文件数"] = len(项们)
        主 = os.path.join(站点目录, 主文件)
        if os.path.exists(主):
            信息 = os.stat(主)
            站点["主文件"] = {"存在": True, "大小": 信息.st_size,
                            "修改": datetime.fromtimestamp(信息.st_mtime).strftime("%Y-%m-%d %H:%M")}
        else:
            站点["主文件"] = {"存在": False}
    except Exception as 异常:
        站点["错误"] = str(异常)
    磁盘 = {}
    try:
        用量 = shutil.disk_usage(站点目录 if os.path.isdir(站点目录) else 本目录)
        磁盘 = {"总": 用量.total, "剩余": 用量.free}
    except Exception:
        pass
    日志 = {"路径": 日志文件, "存在": os.path.exists(日志文件)}
    if 日志["存在"]:
        try:
            日志["大小"] = os.path.getsize(日志文件)
            日志["修改"] = datetime.fromtimestamp(
                os.path.getmtime(日志文件)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass

    return {
        "主机": socket.gethostname(),
        "系统": platform.platform(),
        "时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "运行时长": round(time.time() - 启动时间, 1),
        "任务": 任务,
        "端口": {"监听": 开, "进程": 进程号, "端口": 网页端口},
        "网页": 网页,
        "站点": 站点,
        "日志": 日志,
        "防火墙": 防火墙,
        "磁盘": 磁盘,
        "控制台版本": "1.0.0",
    }


# ---------------------------------------------------------------- HTTP

class 处理(BaseHTTPRequestHandler):
    server_version = "EdgeAgent/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 自己的日志格式，别写 stderr
        pass

    def _回(self, 对象, 码: int = 200):
        数据 = json.dumps(对象, ensure_ascii=False).encode("utf-8")
        self.send_response(码)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(数据)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(数据)

    def _认证(self) -> bool:
        if not 令牌:
            self._回({"ok": False, "错误": "控制台没设令牌，拒绝服务"}, 401)
            return False
        收到 = urllib.parse.unquote(self.headers.get("X-Token", "") or "")
        if not hmac.compare_digest(收到.encode("utf-8"), 令牌.encode("utf-8")):
            self._回({"ok": False, "错误": "令牌不对"}, 401)
            return False
        return True

    def _发文件(self, 相对: str):
        try:
            路径 = 仓库路径(相对)
        except Exception as 异常:
            return self._回({"ok": False, "错误": str(异常)}, 400)
        if not os.path.isfile(路径):
            return self._回({"ok": False, "错误": "没有这个文件"}, 404)
        try:
            大小 = os.path.getsize(路径)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(大小))
            self.send_header("X-File-Name",
                             urllib.parse.quote(os.path.basename(路径)))
            self.end_headers()
            with open(路径, "rb") as f:
                while True:
                    块 = f.read(256 * 1024)
                    if not 块:
                        break
                    self.wfile.write(块)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            写日志("发文件出错：%s" % traceback.format_exc())

    def do_GET(self):
        if not self._认证():
            return
        路径 = urllib.parse.urlsplit(self.path)
        路由 = 路径.path.rstrip("/")
        参数 = urllib.parse.parse_qs(路径.query)
        开始 = time.perf_counter()
        try:
            if 路由 == "/api/ping":
                return self._回({"ok": True, "数据": {
                    "主机": socket.gethostname(),
                    "系统": platform.platform(),
                    "时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "版本": "1.1.0",
                }})
            if 路由 == "/api/status":
                return self._回({"ok": True, "数据": 状态(),
                                 "耗时": round(time.perf_counter() - 开始, 3)})
            if 路由 == "/api/logs":
                行数 = int((参数.get("lines") or ["200"])[0])
                过滤 = (参数.get("filter") or [""])[0]
                return self._回({"ok": True, "数据": 读日志(行数, 过滤)})
            if 路由 == "/api/firewall":
                return self._回({"ok": True, "数据": _规范化规则(防火墙信息())})
            if 路由 == "/api/perf":
                return self._回({"ok": True, "数据": 性能快照()})
            if 路由 == "/api/beep":
                return self._回(响一声())
            if 路由 == "/api/home/list":
                return self._回(智能家居())
            if 路由 == "/api/lan/list":
                return self._回(取扫描())
            if 路由 == "/api/lan/scan":
                return self._回(触发扫描())
            if 路由 == "/api/fs/list":
                return self._回(仓库列表((参数.get("path") or [""])[0]))
            if 路由 == "/api/fs/get":
                return self._发文件((参数.get("path") or [""])[0])
            if 路由 == "/api/device/list":
                return self._回(设备列表())
            if 路由 == "/api/device/scan":
                return self._回(设备扫描((参数.get("drive") or [""])[0],
                                       (参数.get("type") or ["全部"])[0]))
            if 路由 == "/api/device/status":
                return self._回(设备状态())
            if 路由 == "/api/restart":
                self._回({"ok": True, "说明": "正在重启，三秒后再连"})

                def 稍后():
                    time.sleep(0.8)
                    try:
                        写日志("按请求重启控制台")
                    except Exception:
                        pass
                    try:
                        subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                                         cwd=本目录, creationflags=0x00000008,
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL,
                                         stdin=subprocess.DEVNULL)
                    except Exception:
                        pass
                    os._exit(0)

                threading.Thread(target=稍后, daemon=True).start()
                return
            return self._回({"ok": False, "错误": "没有这个接口：%s" % 路由}, 404)
        except Exception as 异常:
            写日志("GET %s 出错：%s" % (路由, traceback.format_exc()))
            return self._回({"ok": False, "错误": str(异常)}, 500)

    def do_POST(self):
        if not self._认证():
            return
        路径 = urllib.parse.urlsplit(self.path).path.rstrip("/")
        长度 = int(self.headers.get("Content-Length") or 0)
        if 路径 == "/api/fs/put":
            查询 = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            相对 = (查询.get("path") or [""])[0]
            if not 相对:
                return self._回({"ok": False, "错误": "没给 path"}, 400)
            return self._回(仓库收文件(相对, 长度, self.rfile.read))

        原文 = self.rfile.read(长度) if 长度 else b"{}"
        try:
            体 = json.loads(原文.decode("utf-8") or "{}")
        except Exception:
            体 = {}
        开始 = time.perf_counter()
        try:
            if 路径 == "/api/service":
                动作 = 体.get("动作") or ""
                结果 = 服务动作(动作)
                写日志("服务动作 %s → %s" % (动作, 结果.get("说明") or 结果.get("错误")))
                return self._回({"ok": bool(结果.get("ok")), "数据": 结果,
                                 "耗时": round(time.perf_counter() - 开始, 1)})
            if 路径 == "/api/config":
                结果 = 改配置(体.get("端口"), 体.get("目录"))
                写日志("改配置 → %s" % (结果.get("说明") or 结果.get("错误")))
                return self._回({"ok": bool(结果.get("ok")), "数据": 结果,
                                 "耗时": round(time.perf_counter() - 开始, 1)})
            if 路径 == "/api/xiaomi":
                return self._回(小米(体.get("动作") or "devices", 体))
            if 路径 == "/api/campus":
                return self._回(校园网(体.get("动作") or "status", 体))
            if 路径 == "/api/firewall/open":
                return self._回(放行端口(int(体.get("端口") or 8090),
                                        体.get("名称") or ""))
            if 路径 == "/api/warehouse":
                return self._回(仓库服务(体.get("动作") or "status"))
            if 路径 == "/api/fs/mkdir":
                return self._回(仓库建目录(体.get("path") or ""))
            if 路径 == "/api/fs/rename":
                return self._回(仓库改名(体.get("path") or "", 体.get("to") or ""))
            if 路径 == "/api/fs/delete":
                return self._回(仓库删除(体.get("paths") or []))
            if 路径 == "/api/device/backup":
                结果 = 开始设备备份(体.get("drive") or "", 体.get("目标") or "",
                                    bool(体.get("清空")), 体.get("只要") or "全部")
                写日志("设备备份请求 %s → %s：%s" % (体.get("drive"), 体.get("目标"),
                                               结果.get("说明") or 结果.get("错误")))
                return self._回(结果)
            if 路径 == "/api/device/cancel":
                return self._回(取消设备备份())
            if 路径 == "/api/patch/log":
                结果 = 日志补丁(bool(体.get("预演", True)))
                写日志("日志补丁 预演=%s → %s" % (体.get("预演", True),
                                             结果.get("说明") or 结果.get("错误")))
                return self._回({"ok": bool(结果.get("ok")), "数据": 结果})
            return self._回({"ok": False, "错误": "没有这个接口：%s" % 路径}, 404)
        except Exception as 异常:
            写日志("POST %s 出错：%s" % (路径, traceback.format_exc()))
            return self._回({"ok": False, "错误": str(异常)}, 500)


def main():
    # 安装脚本里用：python agent.py --打补丁  → 给 serve.py 打补丁并重启
    if "--打补丁" in sys.argv:
        print("给 %s\\serve.py 打补丁……" % 站点目录)
        结果 = 日志补丁(False)
        print(结果.get("说明") or 结果.get("错误") or 结果)
        if 结果.get("备份"):
            print("旧文件备份在：%s" % 结果["备份"])
        return 0 if 结果.get("ok") else 1

    启动性能采样()
    启动扫描()
    # Windows 上 SO_REUSEADDR 会让两个进程都能绑同一个端口，
    # 于是"重启"出来的新进程和旧进程一起在应答 —— 一会儿新代码一会儿老代码。
    # 关掉它，第二次启动就会直接报端口占用，一眼看得出来。
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        服务 = ThreadingHTTPServer(("0.0.0.0", 监听端口), 处理)
    except OSError as 异常:
        写日志("端口 %d 被占用，启动失败：%s" % (监听端口, 异常))
        print("端口 %d 已被占用（可能还有旧的控制台在跑）：%s" % (监听端口, 异常))
        return 2
    服务.daemon_threads = True
    print("=" * 56)
    print("  边缘节点 · 管理控制台")
    print("  监听 : 0.0.0.0:%d" % 监听端口)
    print("  任务 : %s" % 任务名)
    print("  站点 : %s" % 站点目录)
    print("  日志 : %s" % 日志文件)
    if not 令牌:
        print("  [!] 配置.json 里没有令牌，所有请求都会被拒绝")
    print("=" * 56)
    写日志("控制台启动，端口 %d" % 监听端口)
    try:
        服务.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
