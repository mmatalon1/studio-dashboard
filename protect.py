"""Wraps an HTML page in a password lock, for publishing on a public host (GitHub Pages).

The page is encrypted with AES-256-GCM using a key derived from the password (PBKDF2-SHA256).
The published file holds only ciphertext; the browser decrypts it with the Web Crypto API after
the right password is typed. Without the password the content can't be read.

Usage:  DASHBOARD_PASSWORD=... python protect.py <input.html> <output.html>
"""
from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 10


def encrypt(plaintext: str, password: str) -> dict:
    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=ITERATIONS).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"salt": b64(salt), "iv": b64(iv), "ct": b64(ct), "iter": ITERATIONS}


def decrypt(payload: dict, password: str) -> str:
    """Raises cryptography.exceptions.InvalidTag if the password is wrong."""
    raw = {k: base64.b64decode(payload[k]) for k in ("salt", "iv", "ct")}
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=raw["salt"],
                     iterations=payload["iter"]).derive(password.encode())
    return AESGCM(key).decrypt(raw["iv"], raw["ct"], None).decode("utf-8")


def lock_page(payload: dict) -> str:
    return LOCK_TEMPLATE.replace("__PAYLOAD__", json.dumps(payload))


LOCK_TEMPLATE = """<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>דשבורד הסטודיו</title>
<style>
  :root { --bg: #f6f4f1; --surface: #fff; --ink: #1d1b19; --ink-2: #6b6560; --line: #e7e2dc; --accent: #1d1b19; --err: #b91c1c; }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #151412; --surface: #1f1d1b; --ink: #f2efeb; --ink-2: #a8a19a; --line: #2f2c29; --accent: #f2efeb; --err: #f87171; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--ink);
    font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Arial, sans-serif; padding: 16px; }
  form { width: 100%; max-width: 340px; background: var(--surface); border: 1px solid var(--line); border-radius: 14px; padding: 24px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  p { margin: 0 0 16px; color: var(--ink-2); font-size: 13.5px; }
  input[type=password] { width: 100%; font: inherit; font-size: 16px; color: var(--ink); background: var(--bg);
    border: 1px solid var(--line); border-radius: 9px; padding: 10px 12px; }
  label { display: flex; gap: 8px; align-items: center; font-size: 13.5px; color: var(--ink-2); margin: 12px 0 16px; }
  button { width: 100%; font: inherit; font-weight: 600; border: 0; border-radius: 9px; padding: 11px; cursor: pointer;
    background: var(--accent); color: var(--bg); }
  button[disabled] { opacity: .6; cursor: wait; }
  .err { color: var(--err); font-size: 13.5px; margin: 10px 0 0; min-height: 1.2em; }
</style>
</head>
<body>
<form id="f" autocomplete="on">
  <h1>דשבורד הסטודיו</h1>
  <p>הדף מוגן. יש להזין סיסמה כדי לראות את הנתונים.</p>
  <input type="password" id="pw" name="password" autocomplete="current-password" placeholder="סיסמה" required autofocus>
  <label><input type="checkbox" id="remember" checked> לזכור אותי במכשיר הזה</label>
  <button id="go" type="submit">כניסה</button>
  <div class="err" id="err" role="alert"></div>
</form>
<script>
(function () {
  var P = __PAYLOAD__, KEY = "studio-dashboard-pw";
  function bytes(b64) { return Uint8Array.from(atob(b64), function (c) { return c.charCodeAt(0); }); }
  async function open(pw) {
    var base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveKey"]);
    var key = await crypto.subtle.deriveKey({ name: "PBKDF2", salt: bytes(P.salt), iterations: P.iter, hash: "SHA-256" },
      base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
    var plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: bytes(P.iv) }, key, bytes(P.ct));
    return new TextDecoder().decode(plain);
  }
  function show(html) { document.open(); document.write(html); document.close(); }
  var f = document.getElementById("f"), pw = document.getElementById("pw"), go = document.getElementById("go"),
      err = document.getElementById("err"), remember = document.getElementById("remember");

  if (!window.crypto || !crypto.subtle) { err.textContent = "הדפדפן לא תומך בפתיחת הדף. נסי לפתוח בכרום או בספארי."; go.disabled = true; return; }

  var saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) {}
  if (saved) {
    open(saved).then(show).catch(function () { try { localStorage.removeItem(KEY); } catch (e) {} });
  }

  f.addEventListener("submit", function (ev) {
    ev.preventDefault();
    go.disabled = true; err.textContent = ""; go.textContent = "פותח…";
    open(pw.value).then(function (html) {
      try { if (remember.checked) localStorage.setItem(KEY, pw.value); else localStorage.removeItem(KEY); } catch (e) {}
      show(html);
    }).catch(function () {
      err.textContent = "הסיסמה לא נכונה";
      go.disabled = false; go.textContent = "כניסה"; pw.select();
    });
  });
})();
</script>
</body>
</html>
"""


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("usage: python protect.py <input.html> <output.html>")
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"DASHBOARD_PASSWORD must be set and at least {MIN_PASSWORD_LENGTH} characters")
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(lock_page(encrypt(src.read_text(encoding="utf-8"), password)), encoding="utf-8")
    print(f"Encrypted {src} -> {dst}")


if __name__ == "__main__":
    main()
