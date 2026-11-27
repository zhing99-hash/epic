"""按书顺序批量抽取，余额不足即停（方案 A 的执行器）。

为什么要按书串成一串：单本书动辄 1-2 小时，进程会被环境回收，
每次重跑都要人去喊一声。本脚本顺序跑多本，且每本内部靠 extract.py 的
「跳过已完成」保证幂等；只抽查一点：一旦出现余额不足（HTTP 402），
立刻停下并打印「还差多少钱」，而不是把所有批次都试错一遍白等。

用法：
    python scripts/extract_books.py 旧唐书 新唐书 宋史       # 只抽纪传
    python scripts/extract_books.py --full 旧唐书            # 含志表
    python scripts/extract_books.py --batch 10 旧唐书 新唐书
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
if not PY.exists():
    PY = Path(sys.executable)

INSUFFICIENT = re.compile(r"402|Insufficient Balance|余额不足", re.I)


def balance():
    env = {l.split("=")[0].strip(): l.split("=", 1)[1].strip()
           for l in (ROOT / ".env").read_text(encoding="utf-8").splitlines()
           if "=" in l and not l.strip().startswith("#")}
    try:
        out = subprocess.run(["curl", "-s", "-H",
                              f"Authorization: Bearer {env['LLM_API_KEY']}",
                              "https://api.deepseek.com/user/balance"],
                             capture_output=True, text=True, timeout=30).stdout
        return float(json.loads(out)["balance_infos"][0]["total_balance"])
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("books", nargs="+")
    ap.add_argument("--batch", type=int, default=10)
    ap.add_argument("--full", action="store_true", help="连志表一起抽（默认只抽纪传）")
    args = ap.parse_args()

    b0 = balance()
    print(f"起始余额：¥{b0:.2f}" if b0 else "起始余额：查询失败")
    for bk in args.books:
        cmd = [str(PY), "-u", str(ROOT / "scripts" / "extract.py"),
               "--book", bk, "--batch", str(args.batch)]
        if not args.full:
            cmd.append("--only-narrative")
        print(f"\n{'='*60}\n开始《{bk}》  batch={args.batch} "
              f"{'全量' if args.full else '只纪传'}\n{'='*60}", flush=True)

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", bufsize=1,
                                cwd=str(ROOT))
        hit_402 = False
        tail = []
        for line in proc.stdout:
            print(line, end="", flush=True)
            tail.append(line)
            if INSUFFICIENT.search(line):
                hit_402 = True
                proc.kill()
                break
        proc.wait()

        if hit_402:
            b = balance()
            print(f"\n⛔ 余额不足，已停止。当前余额 ¥{b:.2f}" if b else "\n⛔ 余额不足，已停止")
            print("   充值后重跑本命令即可续抽（已完成篇目自动跳过）")
            return
        print(f"\n《{bk}》本次运行结束。", flush=True)

    b = balance()
    print(f"\n全部完成。余额 ¥{b:.2f}" if b else "\n全部完成。")


if __name__ == "__main__":
    main()
