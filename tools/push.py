#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把一个本地提交用 GitHub Git Data API 推到远端 main。

为什么需要它：这台机器上 `git push` 会 `CONNECT tunnel failed, response 502`
（本机代理不放行 github.com 的 git 端点），但 `api.github.com` 是通的，
而 `gh` 又已经登录。于是「提交在本地做，推送走 API」是唯一稳的路。

用法：
    git add -A && git commit -m "..."     # 先本地提交
    python tools/push.py                  # 再把 HEAD 的内容推上去
    python tools/push.py --dry-run        # 只看会改哪些文件，不写远端

做的事：
 1. 取远端 main 的 head 与它的 tree；
 2. 把本地 HEAD 里每个文件的内容做成 blob（blob 是内容寻址的，SHA 应与本地一致）；
 3. 以远端 tree 为 base 建一棵新 tree，并断言它的 SHA 与 `HEAD^{tree}` 完全相同——
    不同就停，说明本地和远端有文件差异，需要人看一眼，绝不硬覆盖；
 4. 建一个 parent 指向远端 head 的 commit，message 用本地 HEAD 的 message；
 5. PATCH refs/heads/main。

注意：这样推上去的 commit 与本地同内容但**不同 SHA**（作者/时间戳由 API 重新落）。
想对齐本地，`git fetch` 在这台机器上也走不通，直接忽略即可；判断「有没有推上去」
看两边的 tree SHA 是否一致，而不是 commit SHA。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile

REPO = os.environ.get("PUSH_REPO", "kaltsit077/gcp-vertex-proxy")
BRANCH = os.environ.get("PUSH_BRANCH", "main")


def git(*args: str, input_bytes: bytes | None = None) -> str:
    out = subprocess.run(["git", *args], input=input_bytes,
                         capture_output=True)
    if out.returncode != 0:
        sys.exit("git %s 失败：%s" % (" ".join(args), out.stderr.decode("utf-8", "replace")))
    return out.stdout.decode("utf-8", "replace")


def gh(path: str, payload: dict | None = None, method: str | None = None) -> dict:
    cmd = ["gh", "api", path]
    if method:
        cmd += ["-X", method]
    if payload is None:
        out = subprocess.run(cmd, capture_output=True, text=True)
    else:
        handle, name = tempfile.mkstemp(suffix=".json")
        os.close(handle)
        with open(name, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        try:
            out = subprocess.run(cmd + ["--input", name], capture_output=True, text=True)
        finally:
            os.unlink(name)
    if out.returncode != 0:
        sys.exit("gh api %s 失败：%s %s" % (path, out.stdout, out.stderr))
    return json.loads(out.stdout or "{}")


def main() -> int:
    dry = "--dry-run" in sys.argv
    message = git("log", "-1", "--format=%B").strip()
    author = git("log", "-1", "--format=%an%x00%ae").strip().split("\x00")
    local_tree = git("rev-parse", "HEAD^{tree}").strip()
    print("本地 HEAD  tree=%s  %s" % (local_tree[:12], message.splitlines()[0] if message else ""))

    head = gh("repos/%s/git/ref/heads/%s" % (REPO, BRANCH))
    remote_head = head["object"]["sha"]
    remote_tree = gh("repos/%s/git/commits/%s" % (REPO, remote_head))["tree"]["sha"]
    print("远端 head  %s  tree=%s" % (remote_head[:12], remote_tree[:12]))

    if remote_tree == local_tree:
        print("远端 tree 已经和本地一致，没有要推的东西。")
        return 0

    # 列出本地 HEAD 的每个文件；内容用 git cat-file 取，保证和 tree 里的 blob 一致
    entries = []
    for line in git("ls-tree", "-r", "HEAD").splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind != "blob":
            continue
        data = subprocess.run(["git", "cat-file", "blob", sha],
                              capture_output=True).stdout
        if dry:
            print("  会传 %s  %s  %d 字节" % (mode, path, len(data)))
            entries.append((path, mode, sha))
            continue
        blob = gh("repos/%s/git/blobs" % REPO,
                  {"content": base64.b64encode(data).decode("ascii"),
                   "encoding": "base64"})
        if blob["sha"] != sha:
            sys.exit("blob SHA 不一致（%s）：本地 %s / 远端 %s"
                     % (path, sha[:12], blob["sha"][:12]))
        entries.append((path, mode, blob["sha"]))

    if dry:
        print("dry-run：共 %d 个文件，未写远端。" % len(entries))
        return 0

    tree = gh("repos/%s/git/trees" % REPO, {
        "base_tree": remote_tree,
        "tree": [{"path": p, "mode": m, "type": "blob", "sha": s} for p, m, s in entries],
    })
    if tree["sha"] != local_tree:
        sys.exit("新树 SHA 与本地 HEAD 不一致（%s vs %s）。\n"
                 "说明本地提交里删掉的文件仍留在远端：先确认要删，再用 "
                 "sha=null 的 tree 条目单独处理。" % (tree["sha"][:12], local_tree[:12]))

    commit = gh("repos/%s/git/commits" % REPO, {
        "message": message + "\n",
        "tree": tree["sha"],
        "parents": [remote_head],
        "author": {"name": author[0], "email": author[1]},
        "committer": {"name": author[0], "email": author[1]},
    })
    ref = gh("repos/%s/git/refs/heads/%s" % (REPO, BRANCH),
             {"sha": commit["sha"]}, method="PATCH")
    print("已推送 commit=%s → refs/heads/%s=%s"
          % (commit["sha"][:12], BRANCH, ref["object"]["sha"][:12]))
    print("注意：远端 commit SHA 与本地不同（API 重签），内容一致性看 tree：%s" % tree["sha"][:12])
    return 0


if __name__ == "__main__":
    sys.exit(main())
