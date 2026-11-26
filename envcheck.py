"""客户现场环境体检：一条命令跑完，出一份能直接发给客户的报告。

用法：
    python envcheck.py                # 中文报告 + JSON
    python envcheck.py --json-only    # 只出 JSON（给后续脚本用）

做的事：
    1. 系统与硬件：OS 版本、CPU、内存、磁盘剩余
    2. 运行环境：Python / pip / Git / Docker / Node 是否可用与版本
    3. 网络：目标端口连通性（默认测模型服务域名 443）
    4. 端口占用：部署要用的端口有没有被别的程序占着
    5. 结论：按「能不能装、装完能不能跑」给出阻塞项 / 建议项
"""
import argparse
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "reports")

# 部署这台客户机要用的端口（按实际项目改）
REQUIRED_PORTS = [8000, 8010]
# 要测连通性的目标
NET_TARGETS = [("api.github.com", 443), ("open.bigmodel.cn", 443)]


def run(cmd, timeout=15):
    """跑一条命令，返回 (是否成功, 输出前 200 字)。"""
    try:
        p = subprocess.run(
            cmd, shell=True, capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace",
        )
        out = (p.stdout or p.stderr or "").strip().splitlines()
        return p.returncode == 0, (out[0] if out else "")
    except Exception as e:  # 命令不存在、超时
        return False, f"{type(e).__name__}: {e}"


def os_info():
    return {
        "系统": f"{platform.system()} {platform.release()}",
        "版本号": platform.version(),
        "架构": platform.machine(),
        "计算机名": platform.node(),
    }


def cpu_info():
    return {
        "逻辑核数": os.cpu_count(),
        "型号": platform.processor() or "（系统未提供）",
    }


def mem_info():
    """用 GlobalMemoryStatusEx 拿物理内存（不依赖 psutil）。"""
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        gb = 1024 ** 3
        return {
            "总内存GB": round(m.ullTotalPhys / gb, 1),
            "可用内存GB": round(m.ullAvailPhys / gb, 1),
            "内存占用%": m.dwMemoryLoad,
        }
    except Exception:
        return {"总内存GB": None, "可用内存GB": None, "内存占用%": None}


def disk_info():
    out = {}
    for drive in ("C:\\", "D:\\"):
        if os.path.exists(drive):
            try:
                u = shutil.disk_usage(drive)
                out[drive] = {
                    "总GB": round(u.total / 1024 ** 3, 1),
                    "剩余GB": round(u.free / 1024 ** 3, 1),
                    "剩余%": round(u.free / u.total * 100, 1),
                }
            except Exception as e:
                out[drive] = {"错误": str(e)}
    return out


def tools_info():
    """逐个查常用工具：有没有、版本多少。"""
    checks = [
        ("Python", "python --version"),
        ("pip", "python -m pip --version"),
        ("Git", "git --version"),
        ("Node", "node --version"),
        ("Docker", "docker --version"),
    ]
    out = {}
    for name, cmd in checks:
        ok, line = run(cmd)
        out[name] = {"可用": ok, "版本": line if ok else f"未安装或不可用（{line}）"}
    # Docker 装了不代表服务在跑
    if out["Docker"]["可用"]:
        ok, line = run("docker info --format {{.ServerVersion}}", timeout=25)
        out["Docker"]["服务在运行"] = ok
        if not ok:
            out["Docker"]["说明"] = "命令存在但守护进程没起来（Windows 要开 Docker Desktop）"
    return out


def net_info():
    out = {}
    for host, port in NET_TARGETS:
        t0 = time.time()
        try:
            with socket.create_connection((host, port), timeout=6):
                out[f"{host}:{port}"] = {
                    "可达": True,
                    "耗时ms": int((time.time() - t0) * 1000),
                }
        except Exception as e:
            out[f"{host}:{port}"] = {"可达": False, "错误": type(e).__name__}
    return out


def port_info():
    """看要用的端口是不是空的；被占时尽量查出是谁占的。"""
    out = {}
    for port in REQUIRED_PORTS:
        busy = False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            busy = s.connect_ex(("127.0.0.1", port)) == 0
        item = {"状态": "被占用" if busy else "空闲"}
        if busy:
            ok, line = run(f'netstat -ano | findstr ":{port} "')
            if ok and line:
                item["占用进程"] = line.strip()
        out[str(port)] = item
    return out


def judge(data):
    """把检查结果翻译成「能不能装 / 装完能不能跑」。"""
    blockers, warnings, ok_items = [], [], []

    tools = data["运行环境"]
    if not tools["Python"]["可用"]:
        blockers.append("没有可用的 Python（部署脚本全依赖它）")
    else:
        v = tools["Python"]["版本"]
        if "3.1" not in v:
            warnings.append(f"Python 版本是 {v}，建议 3.10 以上")

    for name in ("Git", "Docker"):
        if not tools[name]["可用"]:
            warnings.append(f"{name} 不可用——{ '拉取代码会用到' if name=='Git' else '容器化部署会用到' }")

    if tools.get("Docker", {}).get("服务在运行") is False:
        blockers.append("Docker 命令在但服务没起来（Windows 需启动 Docker Desktop）")

    mem = data["内存"].get("可用内存GB")
    if mem is not None:
        if mem < 2:
            blockers.append(f"可用内存只有 {mem} GB，跑模型服务会频繁换页")
        elif mem < 4:
            warnings.append(f"可用内存 {mem} GB 偏紧，建议关掉无关程序")

    for drive, d in data["磁盘"].items():
        if d.get("剩余GB") is not None and d["剩余GB"] < 10:
            blockers.append(f"{drive} 只剩 {d['剩余GB']} GB，装依赖 + 索引会不够")

    for target, r in data["网络"].items():
        if not r["可达"]:
            blockers.append(f"{target} 不可达——`pip install` 和调模型都会失败")
        elif r.get("耗时ms", 0) > 2000:
            warnings.append(f"{target} 通了但 {r['耗时ms']} ms，建议换网络或镜像源")

    for port, r in data["端口"].items():
        if r["状态"] == "被占用":
            warnings.append(f"端口 {port} 被占用，部署前要先杀掉或换端口")

    if not blockers:
        ok_items.append("阻塞项 0：这台机器可以直接开始部署")
    return {"阻塞项": blockers, "建议项": warnings, "结论": ok_items}


def to_markdown(data, verdict):
    L = []
    L.append("# 客户现场环境体检报告")
    L.append("")
    L.append(f"- 生成时间：{data['生成时间']}")
    L.append(f"- 计算机名：{data['系统']['计算机名']}")
    L.append("")
    L.append("## 一、结论（先看这里）")
    L.append("")
    if verdict["阻塞项"]:
        L.append("**不能直接部署，先解决以下阻塞项：**")
        L.append("")
        for x in verdict["阻塞项"]:
            L.append(f"- ❌ {x}")
    else:
        L.append("**可以部署**，没有发现阻塞项。")
    if verdict["建议项"]:
        L.append("")
        L.append("建议项（不解决也能装，但会留坑）：")
        L.append("")
        for x in verdict["建议项"]:
            L.append(f"- ⚠️ {x}")
    L.append("")
    L.append("## 二、系统与硬件")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    for k, v in data["系统"].items():
        L.append(f"| {k} | {v} |")
    L.append(f"| CPU 逻辑核 | {data['CPU']['逻辑核数']} |")
    L.append(f"| CPU 型号 | {data['CPU']['型号']} |")
    for k, v in data["内存"].items():
        L.append(f"| {k} | {v} |")
    for drive, d in data["磁盘"].items():
        L.append(f"| {drive} 剩余 | {d.get('剩余GB')} GB（{d.get('剩余%')}%） |")
    L.append("")
    L.append("## 三、运行环境")
    L.append("")
    L.append("| 工具 | 可用 | 版本 / 说明 |")
    L.append("|---|---|---|")
    for name, r in data["运行环境"].items():
        L.append(f"| {name} | {'✅' if r['可用'] else '❌'} | {r['版本']} |")
    L.append("")
    L.append("## 四、网络")
    L.append("")
    L.append("| 目标 | 可达 | 耗时 |")
    L.append("|---|---|---|")
    for t, r in data["网络"].items():
        L.append(f"| {t} | {'✅' if r['可达'] else '❌'} | {r.get('耗时ms', '-')} ms |")
    L.append("")
    L.append("## 五、端口占用")
    L.append("")
    L.append("| 端口 | 状态 | 占用进程 |")
    L.append("|---|---|---|")
    for p, r in data["端口"].items():
        L.append(f"| {p} | {r['状态']} | {r.get('占用进程', '-')} |")
    L.append("")
    L.append("## 六、部署建议")
    L.append("")
    L.append("1. 按上面阻塞项逐条处理，处理完重跑一次本工具确认。")
    L.append("2. Python 依赖统一走镜像源：`-i https://pypi.tuna.tsinghua.edu.cn/simple`。")
    L.append("3. 端口被占就改 `config.json` 里的端口，不要硬杀客户进程。")
    L.append("4. 内存 < 4G 的机器，把 `top_k` 调到 3、索引分批建。")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json-only", action="store_true")
    args = ap.parse_args()

    data = {
        "生成时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        "系统": os_info(),
        "CPU": cpu_info(),
        "内存": mem_info(),
        "磁盘": disk_info(),
        "运行环境": tools_info(),
        "网络": net_info(),
        "端口": port_info(),
    }
    verdict = judge(data)
    data["体检结论"] = verdict

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    json_path = os.path.join(OUT_DIR, f"体检-{stamp}.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    if args.json_only:
        print(json_path)
        return 0

    md = to_markdown(data, verdict)
    md_path = os.path.join(OUT_DIR, f"体检报告-{stamp}.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)

    print(md)
    print()
    print(f"报告已存：{md_path}")
    print(f"原始数据：{json_path}")
    return 1 if verdict["阻塞项"] else 0


if __name__ == "__main__":
    sys.exit(main())
