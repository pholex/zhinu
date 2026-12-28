#!/usr/bin/env python3
"""release.yml 的门：同一提交的 CI 已经跑过就不再跑一遍，只等结果。

    python scripts/ci_gate.py --repo pholex/zhinu --sha <40 位> --workflow ci.yml

读 GitHub API（经 `gh api`，Actions 里自带 GH_TOKEN）里该 workflow 在这个提交上的运行：

- 有一次 success        → 打印 `result=verified`，退出 0（release.yml 跳过对应测试 job）
- 全部跑完、没有 success → 打印 `result=failed`，退出 1（gate 红，发布链整个停下，版本号烧掉）
  - 例外：没过的只有「没分到机器被取消的 macOS 格子」，其余格子全过 → 按 verified 处理并
    打一条警告（见 only_macos_without_runner）。macOS 上测试真的红了不在此列
- 还在跑                → 轮询等（默认最多 30 分钟）；超时按 missing 处理
- 一次运行都没有        → 等一小会（push 之后 run 的创建有延迟），仍没有就 `result=missing`，
                          退出 0（release.yml 自己跑一遍——只改文档的发版就走这条）

为什么等而不是直接跳过：发版是 `git push --atomic origin main vX.Y.Z` 一次推走，ci.yml 由
main 的 push 触发、release.yml 由 tag 触发，两个同时起跑；release 这边等 ci 的结论，比
三平台矩阵再跑一遍省 10 分钟。

结果写到 $GITHUB_OUTPUT（有就写）和 stdout。判定（decide）与取数（fetch_runs）分开，判定可测。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

VERIFIED, FAILED, PENDING, MISSING = "verified", "failed", "pending", "missing"
_BAD = {"failure", "cancelled", "timed_out", "startup_failure", "action_required", "stale"}


def decide(runs: list[dict]) -> tuple[str, dict | None]:
    """一组运行 → (结论, 依据的那次运行)。success 优先；其次还在跑的；其次失败的。"""
    completed = [r for r in runs if r.get("status") == "completed"]
    for run in completed:
        if run.get("conclusion") == "success":
            return VERIFIED, run
    active = [r for r in runs if r.get("status") in ("queued", "in_progress", "waiting", "requested", "pending")]
    if active:
        return PENDING, active[0]
    bad = [r for r in completed if r.get("conclusion") in _BAD]
    if bad:
        return FAILED, bad[0]
    if completed:
        #  completed 但 conclusion 是 skipped / neutral 之类：没有可信的绿，自己跑
        return MISSING, completed[0]
    return MISSING, None


def only_macos_without_runner(jobs: list[dict]) -> bool:
    """红的那次运行里，没过的是不是只有「没分到机器的 macOS 格子」。

    托管的 macOS 机器常排不上：格子排满 15 分钟没被任何机器接走，GitHub 就把它取消，
    整次运行跟着判红——可它一步都没跑，说不上测试过没过。这一种放行，别的照旧拦：

    - 结论必须是 cancelled，而且没分到过机器（runner_id 为 0、steps 为空）。分到了机器
      再红的（测试失败、跑到一半被取消、超时）是真的红。
    - 只认 macOS。Linux / Windows 的机器不缺，它们没跑起来是别的问题。
    - 其余格子都得是 success / skipped，且至少有一个 success——没有任何格子真的跑过，
      就没有放行的依据。

    放行的那次发版在 macOS 上没有 CI 结果，由本机 pre-push 钩子的全量测试兜底。
    运行被人手动取消时还在排队的 macOS 格子也长这样，分不开，一并放行。
    """
    passed = 0
    waived = 0
    for job in jobs:
        if job.get("status") != "completed":
            return False
        conclusion = job.get("conclusion")
        if conclusion == "success":
            passed += 1
        elif conclusion == "skipped":
            continue
        elif (
            conclusion == "cancelled"
            and not job.get("runner_id")
            and not job.get("steps")
            and any(str(label).lower().startswith("macos") for label in job.get("labels") or [])
        ):
            waived += 1
        else:
            return False
    return passed > 0 and waived > 0


def fetch_jobs(repo: str, run_id: int) -> list[dict]:
    """一次运行最近一轮的全部格子（重跑过的只看最后一轮，接口默认如此）。"""
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", "--jq", ".jobs"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-300:] or f"gh 退出码 {proc.returncode}")
    jobs = json.loads(proc.stdout or "[]")
    return jobs if isinstance(jobs, list) else []


def _waived(repo: str, workflow: str, run: dict | None, fetch_jobs) -> bool:
    """判红的那次运行能不能按「macOS 没分到机器」放行；查不到格子就不放行。"""
    if not run or not run.get("id"):
        return False
    try:
        jobs = fetch_jobs(repo, run["id"])
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(f"::warning::查 {workflow} 的格子失败（{exc}），不放行", file=sys.stderr)
        return False
    if not only_macos_without_runner(jobs):
        return False
    names = "、".join(j.get("name", "?") for j in jobs if j.get("conclusion") == "cancelled")
    print(
        f"::warning::{workflow} 判红只因 macOS 格子没分到机器（{names}），其余格子全过，按通过处理；"
        f"这次发版在 macOS 上没有 CI 结果：{run.get('html_url', '')}",
        file=sys.stderr,
    )
    return True


def fetch_runs(repo: str, workflow: str, sha: str) -> list[dict]:
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/workflows/{workflow}/runs?head_sha={sha}&per_page=20",
         "--jq", ".workflow_runs"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-300:] or f"gh 退出码 {proc.returncode}")
    runs = json.loads(proc.stdout or "[]")
    return runs if isinstance(runs, list) else []


def wait(repo: str, workflow: str, sha: str, *, wait_seconds: float, interval: float,
         missing_grace: float, sleep=time.sleep, now=time.monotonic, fetch=fetch_runs,
         fetch_jobs=fetch_jobs) -> tuple[str, dict | None]:
    start = now()
    while True:
        try:
            runs = fetch(repo, workflow, sha)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            print(f"::warning::查 {workflow} 运行记录失败（{exc}），按没有记录处理", file=sys.stderr)
            runs = []
        result, run = decide(runs)
        elapsed = now() - start
        if result == FAILED and _waived(repo, workflow, run, fetch_jobs):
            return VERIFIED, run
        if result in (VERIFIED, FAILED):
            return result, run
        if result == MISSING and elapsed >= missing_grace:
            return MISSING, run
        if result == PENDING and elapsed >= wait_seconds:
            print(f"::warning::等 {workflow} 超过 {int(wait_seconds)} 秒仍未结束，改为自己跑", file=sys.stderr)
            return MISSING, run
        print(f"{workflow}@{sha[:7]}：{result}（已等 {int(elapsed)} 秒）", flush=True)
        sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--sha", required=True, help="提交 SHA（release.yml 里是 $GITHUB_SHA）")
    parser.add_argument("--workflow", required=True, help="ci.yml / sdk.yml")
    parser.add_argument("--wait", type=float, default=1800.0, help="最多等多少秒（默认 30 分钟）")
    parser.add_argument("--interval", type=float, default=30.0, help="轮询间隔（秒）")
    parser.add_argument("--missing-grace", type=float, default=120.0,
                        help="一次运行都没有时再等多少秒才判 missing（push 后 run 的创建有延迟）")
    args = parser.parse_args(argv)

    result, run = wait(args.repo, args.workflow, args.sha, wait_seconds=args.wait,
                       interval=args.interval, missing_grace=args.missing_grace)
    url = (run or {}).get("html_url", "")
    print(f"result={result}" + (f" {url}" if url else ""))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"result={result}\n")
    if result == FAILED:
        print(f"::error::{args.workflow} 在 {args.sha[:7]} 上是红的：{url}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
