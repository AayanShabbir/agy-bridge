#!/usr/bin/env python3
"""Loopback TLS ClientHello capture harness.

Binds 127.0.0.1 on an ephemeral port, spawns a client command with {port}
substituted, records the first bytes the client sends, and writes:
  <outdir>/<name>.bin   raw bytes
  <outdir>/<name>.txt   annotated hexdump
  <outdir>/<name>.json  parsed ClientHello fields

Usage:
  capture.py --name go-plain --cmd "/path/client_go {port}"
"""
import argparse, hashlib, json, os, socket, subprocess, sys, time

CIPHERS = {
    0x1301: "TLS_AES_128_GCM_SHA256", 0x1302: "TLS_AES_256_GCM_SHA384",
    0x1303: "TLS_CHACHA20_POLY1305_SHA256", 0x1304: "TLS_AES_128_CCM_SHA256",
    0x1305: "TLS_AES_128_CCM_8_SHA256",
    0xC02B: "ECDHE_ECDSA_AES128_GCM_SHA256", 0xC02C: "ECDHE_ECDSA_AES256_GCM_SHA384",
    0xC02F: "ECDHE_RSA_AES128_GCM_SHA256", 0xC030: "ECDHE_RSA_AES256_GCM_SHA384",
    0xCCA8: "ECDHE_RSA_CHACHA20_POLY1305", 0xCCA9: "ECDHE_ECDSA_CHACHA20_POLY1305",
    0xC009: "ECDHE_ECDSA_AES128_CBC_SHA", 0xC00A: "ECDHE_ECDSA_AES256_CBC_SHA",
    0xC013: "ECDHE_RSA_AES128_CBC_SHA", 0xC014: "ECDHE_RSA_AES256_CBC_SHA",
    0xC023: "ECDHE_ECDSA_AES128_CBC_SHA256", 0xC024: "ECDHE_ECDSA_AES256_CBC_SHA384",
    0xC027: "ECDHE_RSA_AES128_CBC_SHA256", 0xC028: "ECDHE_RSA_AES256_CBC_SHA384",
    0x009C: "RSA_AES128_GCM_SHA256", 0x009D: "RSA_AES256_GCM_SHA384",
    0x002F: "RSA_AES128_CBC_SHA", 0x0035: "RSA_AES256_CBC_SHA",
    0x000A: "RSA_3DES_EDE_CBC_SHA", 0x0005: "RSA_RC4_SHA",
    0x00FF: "EMPTY_RENEGOTIATION_INFO_SCSV",
    0x5600: "TLS_FALLBACK_SCSV",
}
GROUPS = {
    0x001D: "x25519", 0x0017: "secp256r1", 0x0018: "secp384r1",
    0x0019: "secp521r1", 0x001E: "x448", 0x0100: "ffdhe2048",
    0x0101: "ffdhe3072", 0x11EC: "X25519MLKEM768", 0x0011: "secp256k1",
    0x0102: "ffdhe4096", 0x0103: "ffdhe6144", 0x0104: "ffdhe8192",
}
SIGS = {
    0x0403: "ecdsa_secp256r1_sha256", 0x0503: "ecdsa_secp384r1_sha384",
    0x0603: "ecdsa_secp521r1_sha512", 0x0804: "rsa_pss_rsae_sha256",
    0x0805: "rsa_pss_rsae_sha384", 0x0806: "rsa_pss_rsae_sha512",
    0x0807: "ed25519", 0x0808: "ed448", 0x0809: "rsa_pss_pss_sha256",
    0x080A: "rsa_pss_pss_sha384", 0x080B: "rsa_pss_pss_sha512",
    0x0401: "rsa_pkcs1_sha256", 0x0501: "rsa_pkcs1_sha384",
    0x0601: "rsa_pkcs1_sha512", 0x0201: "rsa_pkcs1_sha1",
    0x0203: "ecdsa_sha1", 0x0303: "ecdsa_sha224",
}
VERS = {0x0304: "TLS1.3", 0x0303: "TLS1.2", 0x0302: "TLS1.1", 0x0301: "TLS1.0"}
EXT = {0: "server_name", 5: "status_request", 10: "supported_groups",
       11: "ec_point_formats", 13: "signature_algorithms", 16: "ALPN",
       18: "signed_certificate_timestamp", 21: "padding", 23: "extended_master_secret",
       27: "compress_certificate", 28: "record_size_limit", 35: "session_ticket",
       43: "supported_versions", 45: "psk_key_exchange_modes", 51: "key_share",
       41: "pre_shared_key", 0xFF01: "renegotiation_info", 65281: "renegotiation_info",
       0x001C: "record_size_limit", 0x002A: "early_data", 0x002B: "supported_versions",
       0x002D: "psk_key_exchange_modes", 0x0033: "key_share",
       0xFE0D: "encrypted_client_hello", 0x0A0A: "unknown(0x0a0a)",
       0x4469: "unknown(0x4469)", 0x44CD: "unknown(0x44cd)"}


def u16(b, i): return (b[i] << 8) | b[i + 1]
def u24(b, i): return (b[i] << 16) | (b[i+1] << 8) | b[i+2]


def parse(data):
    out = {"length": len(data)}
    try:
        if data[0] != 22:
            out["error"] = "not a TLS handshake record"
            return out
        out["record_version"] = VERS.get(u16(data, 1), hex(u16(data, 1)))
        hs = data[5:]
        if hs[0] != 1:
            out["error"] = "not ClientHello"
            return out
        b = hs[4:]
        i = 0
        out["client_version"] = VERS.get(u16(b, i), hex(u16(b, i))); i += 2
        out["random"] = b[i:i+32].hex(); i += 32
        sl = b[i]; i += 1
        out["session_id_len"] = sl; out["session_id"] = b[i:i+sl].hex(); i += sl
        cl = u16(b, i); i += 2
        cs = [u16(b, i + 2*k) for k in range(cl // 2)]
        out["cipher_suites"] = [CIPHERS.get(c, hex(c)) for c in cs]
        out["cipher_suite_ids"] = [hex(c) for c in cs]
        i += cl
        comp_len = b[i]; i += 1
        out["compression"] = list(b[i:i+comp_len]); i += comp_len
        exts = []
        if i < len(b):
            el = u16(b, i); i += 2
            end = i + el
            while i + 4 <= end:
                et = u16(b, i); ln = u16(b, i + 2); d = b[i+4:i+4+ln]
                name = EXT.get(et, hex(et))
                e = {"type": hex(et), "name": name, "len": ln}
                try:
                    if et == 10:
                        n = u16(d, 0); e["groups"] = [GROUPS.get(u16(d, 2+2*k), hex(u16(d, 2+2*k))) for k in range(n//2)]
                    elif et == 13:
                        n = u16(d, 0); e["sig_algs"] = [SIGS.get(u16(d, 2+2*k), hex(u16(d, 2+2*k))) for k in range(n//2)]
                    elif et == 16:
                        n = u16(d, 0); j = 2; alpn = []
                        while j < 2 + n:
                            L = d[j]; alpn.append(d[j+1:j+1+L].decode("latin1")); j += 1 + L
                        e["alpn"] = alpn
                    elif et == 43:
                        n = d[0]; e["versions"] = [VERS.get(u16(d, 1+2*k), hex(u16(d, 1+2*k))) for k in range(n//2)]
                    elif et == 51:
                        n = u16(d, 0); j = 2; shares = []
                        while j < 2 + n:
                            g = u16(d, j); kl = u16(d, j+2)
                            shares.append({"group": GROUPS.get(g, hex(g)), "key_len": kl})
                            j += 4 + kl
                        e["shares"] = shares
                    elif et == 45:
                        n = d[0]; e["psk_modes"] = list(d[1:1+n])
                    elif et == 0:
                        n = u16(d, 0); j = 2; names = []
                        while j < 2 + n:
                            t = d[j]; L = u16(d, j+1)
                            names.append(d[j+3:j+3+L].decode("latin1")); j += 3 + L
                        e["server_name"] = names
                except Exception as ex:
                    e["parse_error"] = str(ex)
                exts.append(e)
                i += 4 + ln
        out["extensions"] = exts
        out["extension_names"] = [e["name"] for e in exts]
        out["extension_order"] = [e["type"] for e in exts]
        for e in exts:
            if e["type"] == "0x10": out["alpn"] = e.get("alpn", [])
            if e["type"] == "0x2b": out["supported_versions"] = e.get("versions", [])
            if e["type"] == "0xa": out["supported_groups"] = e.get("groups", [])
            if e["type"] == "0xd": out["sig_algs"] = e.get("sig_algs", [])
            if e["type"] == "0x33": out["key_share"] = e.get("shares", [])
        out["alpn"] = out.get("alpn", [])
    except Exception as ex:
        out["error"] = f"parse failed: {ex}"
    return out


def hexdump(data, width=16):
    lines = []
    for off in range(0, len(data), width):
        chunk = data[off:off+width]
        hx = " ".join(f"{c:02x}" for c in chunk)
        asc = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        lines.append(f"{off:08x}  {hx:<{width*3}}  |{asc}|")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--cmd", required=True, help="client command; {port} is substituted")
    ap.add_argument("--outdir", default=os.path.dirname(os.path.abspath(__file__)) + "/output")
    ap.add_argument("--idle", type=float, default=2.0)
    args = ap.parse_args()
    os.makedirs(args.outdir, exist_ok=True)

    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(("127.0.0.1", 0))
    ls.listen(1)
    ls.settimeout(15)
    port = ls.getsockname()[1]
    cmd = args.cmd.format(port=port)
    proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        conn, _ = ls.accept()
    except socket.timeout:
        print("ERROR: no client connected", file=sys.stderr)
        proc.kill(); sys.exit(1)
    conn.settimeout(args.idle)
    chunks = []
    while sum(len(c) for c in chunks) < 65536:
        try:
            b = conn.recv(65536)
        except socket.timeout:
            break
        if not b:
            break
        chunks.append(b)
        # one TLS record's worth is enough for a ClientHello
        if len(chunks) == 1 and len(chunks[0]) >= 5:
            rec_len = u16(chunks[0], 3) + 5
            if len(chunks[0]) >= rec_len:
                break
    data = b"".join(chunks)
    try: conn.close()
    except Exception: pass
    ls.close()
    try: proc.wait(timeout=3)
    except subprocess.TimeoutExpired: proc.kill()
    client_log = proc.stdout.read() if proc.stdout else ""

    base = os.path.join(args.outdir, args.name)
    open(base + ".bin", "wb").write(data)
    with open(base + ".txt", "w") as f:
        f.write(f"# {args.name}  len={len(data)}  sha256={hashlib.sha256(data).hexdigest()}\n")
        f.write(f"# cmd: {cmd}\n")
        if client_log.strip(): f.write(f"# client log: {client_log.strip()[:500]}\n")
        f.write(hexdump(data) + "\n")
    parsed = parse(data)
    parsed["name"] = args.name
    parsed["sha256"] = hashlib.sha256(data).hexdigest()
    parsed["client_cmd"] = cmd
    parsed["client_log"] = client_log.strip()[:500]
    json.dump(parsed, open(base + ".json", "w"), indent=2)
    print(json.dumps({"name": args.name, "len": len(data),
                      "sha256": parsed["sha256"], "alpn": parsed.get("alpn"),
                      "exts": len(parsed.get("extensions", [])),
                      "cipher_count": len(parsed.get("cipher_suites", []))}))


if __name__ == "__main__":
    main()
