#!/usr/bin/env python3
"""泄露扫描：检查仓库文件中是否混入真实账号、本机路径、内网地址或密钥。

用法：
    python tools/check_no_leaks.py --all      # 扫描 git 跟踪及未忽略的新文件
    python tools/check_no_leaks.py --staged   # 仅扫描暂存区内容

退出码 0 表示未发现问题；1 表示发现可疑内容。
合成的测试标识符可写入 tools/leak_allowlist.txt（每行一个精确 token）放行。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("wechat-id", re.compile(r"(?<![0-9A-Za-z_])wxid_[0-9A-Za-z_]+")),
    ("chatroom-id", re.compile(r"(?<![0-9])\d{5,}@chatroom")),
    ("windows-user-path", re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'`<>]+")),
    ("unix-home-path", re.compile(r"/(?:home|Users)/[\w.-]+")),
    (
        "private-ip",
        re.compile(
            r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b"
        ),
    ),
    (
        "internal-host",
        re.compile(r"\b[\w-]+\.(?:home\.arpa|internal|corp)\b"),
    ),
    (
        "email",
        re.compile(r"\b[\w.%+-]+@[\w-]+(?:\.[\w-]+)+\b"),
    ),
    (
        "secret-token",
        re.compile(
            r"(?:sk-\w{16,}|ghp_\w{20,}"
            r"|github_pat_\w{20,}|AKIA[0-9A-Z]{16})"
        ),
    ),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.invalid"}
ALLOWED_EMAIL_SUFFIXES = (".example", ".invalid", ".test", ".localhost")

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build"}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".zip", ".pyc", ".woff", ".woff2"}
SKIP_FILES = {
    "plugins/memory_person/views/memory/assets/vendor/three.min.js",
    "plugins/memory_person/views/memory/assets/vendor/3d-force-graph.min.js",
}


def load_allowlist() -> set[str]:
    path = ROOT / "tools" / "leak_allowlist.txt"
    if not path.exists():
        return set()
    tokens: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            tokens.add(line)
    return tokens


def is_allowed(kind: str, match: str, allow: set[str]) -> bool:
    if match in allow:
        return True
    if kind == "email":
        domain = match.rsplit("@", 1)[-1].lower()
        if domain in ALLOWED_EMAIL_DOMAINS or domain.endswith(ALLOWED_EMAIL_SUFFIXES):
            return True
    return False


def git_files(args: list[str]) -> list[str]:
    proc = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    )
    if proc.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line]


def staged_contents() -> list[tuple[str, str]]:
    names = git_files(["diff", "--cached", "--name-only", "--diff-filter=ACMR"])
    out: list[tuple[str, str]] = []
    for name in names:
        proc = subprocess.run(
            ["git", "show", f":{name}"],
            cwd=ROOT,
            capture_output=True,
        )
        if proc.returncode != 0:
            continue
        out.append((name, proc.stdout.decode("utf-8", errors="replace")))
    return out


def working_files() -> list[str]:
    try:
        return git_files(["ls-files", "-co", "--exclude-standard"])
    except SystemExit:
        files = []
        for path in ROOT.rglob("*"):
            if path.is_file() and not any(part in SKIP_DIRS for part in path.parts):
                files.append(path.relative_to(ROOT).as_posix())
        return files


def should_skip(name: str) -> bool:
    posix = name.replace("\\", "/")
    parts = posix.split("/")
    if any(part in SKIP_DIRS for part in parts):
        return True
    if posix in SKIP_FILES:
        return True
    if Path(posix).suffix.lower() in SKIP_SUFFIXES:
        return True
    return False


def scan(name: str, text: str, allow: set[str]) -> list[str]:
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for kind, rx in PATTERNS:
            for match in rx.finditer(line):
                token = match.group(0)
                if is_allowed(kind, token, allow):
                    continue
                findings.append(f"{name}:{lineno}: [{kind}] {token}")
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="扫描仓库中的隐私/密钥泄露")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="扫描全部跟踪及未忽略文件（默认）")
    group.add_argument("--staged", action="store_true", help="仅扫描暂存的改动")
    args = parser.parse_args()

    allow = load_allowlist()
    findings: list[str] = []
    count = 0
    if args.staged:
        for name, text in staged_contents():
            if should_skip(name):
                continue
            count += 1
            findings.extend(scan(name, text, allow))
    else:
        for name in working_files():
            if should_skip(name):
                continue
            path = ROOT / name
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            count += 1
            findings.extend(scan(name, text, allow))

    if findings:
        print(f"发现 {len(findings)} 处可疑内容：", file=sys.stderr)
        for item in findings:
            print("  " + item, file=sys.stderr)
        return 1
    print(f"泄露扫描通过：已检查 {count} 个文件，未发现可疑内容。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
