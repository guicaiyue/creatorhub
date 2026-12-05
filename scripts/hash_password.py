#!/usr/bin/env python3
"""生成服务器模式的密码哈希（``auth_password_hash``）。

用法：

    .venv/bin/python scripts/hash_password.py            # 交互输入（不回显）
    .venv/bin/python scripts/hash_password.py --password 'xxx'   # 明文（会进 shell 历史）

输出一行 ``salt$pbkdf2_sha256``，粘进 ``config.yaml`` 的
``server.auth_password_hash`` 即可（不要同时配 ``auth_password``，哈希优先）。
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import secrets
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 CreatorHub 服务器模式密码哈希")
    parser.add_argument("--password", default="", help="明文密码（不推荐，会进 shell 历史）")
    parser.add_argument("--iterations", type=int, default=200_000, help="PBKDF2 迭代次数")
    args = parser.parse_args()

    password = args.password
    if not password:
        if not sys.stdin.isatty():
            print("错误：非交互环境请用 --password 传入密码", file=sys.stderr)
            return 2
        password = getpass.getpass("密码: ")
        confirm = getpass.getpass("再输一次: ")
        if password != confirm:
            print("两次输入不一致", file=sys.stderr)
            return 2
    if len(password) < 8:
        print("错误：密码至少 8 位", file=sys.stderr)
        return 2

    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"),
        max(10_000, int(args.iterations)),
    ).hex()
    print(f"{salt}${digest}")
    print(
        "\n把上面这一行填进 config.yaml 的 server.auth_password_hash。\n"
        "注意：会话密钥（server.session_secret）留空即可，服务启动时自动生成并持久化；\n"
        "轮换 session_secret 会作废所有已登录会话。",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
