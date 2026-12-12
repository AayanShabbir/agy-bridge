#!/usr/bin/env python3
"""Compare captured ClientHellos; emit normalized hashes + markdown diff table."""
import hashlib, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "output")


def normalize(data):
    """Zero ClientHello random, session_id, and key_share payloads so hashes
    reflect structure (cipher/extension order) not per-connection randomness."""
    b = bytearray(data)
    if len(b) < 44 or b[0] != 22 or b[5] != 1:
        return bytes(b)
    b[11:43] = b"\x00" * 32          # random
    sl = b[43]
    b[44:44 + sl] = b"\x00" * sl      # session_id
    # walk extensions to blank key_share / pre_shared_key key material
    i = 44 + sl
    cl = (b[i] << 8) | b[i + 1]; i += 2 + cl
    i += 1 + b[i]                   # compression methods
    if i + 2 <= len(b):
        el = (b[i] << 8) | b[i + 1]; i += 2
        end = min(i + el, len(b))
        while i + 4 <= end:
            et = (b[i] << 8) | b[i + 1]
            ln = (b[i + 2] << 8) | b[i + 3]
            d = i + 4
            if et == 0x0033 and d + 2 <= len(b):
                shares_len = (b[d] << 8) | b[d + 1]
                j = d + 2; send = min(d + 2 + shares_len, len(b))
                while j + 4 <= send:
                    kl = (b[j + 2] << 8) | b[j + 3]
                    b[j + 4:j + 4 + kl] = b"\x00" * kl
                    j += 4 + kl
            i += 4 + ln
    return bytes(b)


def load(names):
    rows = {}
    for n in names:
        p = os.path.join(OUT, n + ".json")
        if not os.path.exists(p):
            continue
        d = json.load(open(p))
        d["norm_sha256"] = hashlib.sha256(
            normalize(open(os.path.join(OUT, n + ".bin"), "rb").read())).hexdigest()
        rows[n] = d
    return rows


def main():
    names = sys.argv[1:] or ["go-plain", "go-boring", "python-ssl", "curl-cffi-safari"]
    rows = load(names)
    print("name | len | raw_sha256 | normalized_sha256")
    print("---|---|---|---")
    for n, d in rows.items():
        print(f"{n} | {d['length']} | {d['sha256']} | {d['norm_sha256']}")
    print()

    # byte diff between go-plain and go-boring after normalization
    if "go-plain" in rows and "go-boring" in rows:
        a = normalize(open(os.path.join(OUT, "go-plain.bin"), "rb").read())
        b = normalize(open(os.path.join(OUT, "go-boring.bin"), "rb").read())
        diffs = [i for i in range(min(len(a), len(b))) if a[i] != b[i]]
        print(f"go-plain vs go-boring normalized: len {len(a)}/{len(b)}, differing bytes: {len(diffs)} {diffs[:10]}")
        print()

    fields = [
        ("TLS record version", lambda d: d.get("record_version")),
        ("ClientHello legacy version", lambda d: d.get("client_version")),
        ("Cipher suites (n)", lambda d: len(d.get("cipher_suites", []))),
        ("Cipher list", lambda d: ", ".join(d.get("cipher_suites", []))),
        ("Extensions (n)", lambda d: len(d.get("extension_names", []))),
        ("Extension order", lambda d: " > ".join(d.get("extension_names", []))),
        ("ALPN", lambda d: d.get("alpn") or "none"),
        ("Supported versions", lambda d: ", ".join(d.get("supported_versions", []))),
        ("Supported groups", lambda d: ", ".join(d.get("supported_groups", []))),
        ("Signature algorithms", lambda d: ", ".join(d.get("sig_algs", []))),
        ("Key share", lambda d: ", ".join(f"{s['group']}({s['key_len']}B)" for s in d.get("key_share", []))),
        ("GREASE present", lambda d: ("yes" if any(x.startswith("0x") and len(x) == 6 and x[2] == x[4] == x[5] for e in d.get("extension_names", []) for x in [e]) else "no")),
    ]
    print("| field | " + " | ".join(rows) + " |")
    print("|---|" + "---|" * len(rows))
    for label, fn in fields:
        print(f"| {label} | " + " | ".join(str(fn(d)) for d in rows.values()) + " |")


if __name__ == "__main__":
    main()
