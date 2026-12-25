#!/usr/bin/env python3
"""Print an argon2id hash for ORAL_HUB_PASSWORD_HASH. The password is read from the terminal
(no echo) and never written anywhere; paste the printed hash into /etc/oral-hub/oral-hub.env:

    hub/.venv/bin/python hub/scripts/hash_password.py
"""

import getpass
import sys

from argon2 import PasswordHasher


def main() -> int:
    pw = getpass.getpass("口令（至少 12 位）：")
    if len(pw) < 12:
        print("口令太短，至少 12 位", file=sys.stderr)
        return 1
    if getpass.getpass("再输一次：") != pw:
        print("两次不一致", file=sys.stderr)
        return 1
    h = PasswordHasher().hash(pw)
    print("\n把下面这一行写进 /etc/oral-hub/oral-hub.env（单引号原样保留）：\n")
    print(f"ORAL_HUB_PASSWORD_HASH='{h}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
