# MyDesk — Self-Hosted Browser Remote Desktop (Windows)

Access and control your Windows home PC directly from any modern web browser using your real physical keyboard and mouse.

## Features
- **Real physical keyboard support**: Maps browser `KeyboardEvent.code` directly to native Windows hardware scan codes & virtual keys via Win32 `SendInput` (`ctypes` — zero extra input libraries). Supports typing, shortcuts (`Ctrl+C/V/Z`, `Alt+Tab`, `Win`, `F1–F12`, arrows, numpad), and **Fullscreen Keyboard Lock** (`navigator.keyboard.lock()` in Chrome/Edge) so browser shortcuts like `Ctrl+W`, `Ctrl+T`, and `Alt+Tab` go to your home PC instead of the browser.
- **Pixel-accurate multi-monitor mouse**: Per-Monitor DPI Aware v2 + virtual desktop coordinate mapping (including multi-monitor layouts with negative offsets), scroll wheel (vertical & horizontal), back/forward mouse buttons, and optional Pointer Lock (relative mouse mode).
- **Low-latency binary WebSocket streaming**: Fast `mss` + `Pillow` capture with dirty-frame skipping (idle screen uses ~0 bandwidth) and ACK-based flow control (no lag buildup).
- **Live controls**: Monitor switcher, quality slider, FPS cap, resolution scaling, JPEG/WebP toggle, Fit vs 1:1 viewport, clipboard sync, special key combos, and instant **Lock Windows PC**.
- **Built-in security**: PBKDF2-HMAC-SHA256 hashed password, per-IP brute-force lockout, `HttpOnly; SameSite=Strict` signed session cookies, same-origin WebSocket check, localhost-only binding by default, and automatic release of held keys on disconnect.

---

## 1. Setup on Your Home Windows PC

1. Install **Python 3.10+** from [python.org](https://www.python.org/downloads/) (check **"Add Python to PATH"**).
2. Copy the `remote-desktop/` folder to your Windows PC.
3. Double-click **`start_windows.bat`** (or run manually in PowerShell):

```powershell
cd remote-desktop
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python server.py set-password
python server.py
```

4. Test locally first by opening **`http://127.0.0.1:8765`** in your browser on the home PC.

---

## 2. Accessing From Another Computer's Browser

Because your home PC sits behind a home router, you need a standard HTTPS endpoint that forwards to `http://127.0.0.1:8765`. Two easy, secure options (no router port-forwarding required):

### Option A: Cloudflare Tunnel (HTTPS URL in any browser)
1. Install `cloudflared` on your home Windows PC:
   ```powershell
   winget install --id Cloudflare.cloudflared
   ```
2. Keep `server.py` running on `127.0.0.1:8765`, and in a second terminal start a tunnel:
   - **Quick temporary HTTPS URL**:
     ```powershell
     cloudflared tunnel --url http://127.0.0.1:8765
     ```
   - **Permanent custom domain** (recommended for daily use): create a named tunnel in the Cloudflare Zero Trust dashboard and optionally place **Cloudflare Access (email OTP / Google login)** in front of it for 2FA!
3. Open the generated `https://...` URL in your browser and sign in with your MyDesk password.

### Option B: Tailscale (Private Mesh / Tailscale Funnel)
1. Install [Tailscale](https://tailscale.com/) on your home Windows PC.
2. Either connect to your private Tailscale IP from your own devices, or enable **Tailscale Funnel** on port 8765 (`tailscale funnel 8765`) for an automatic `https://<machine>.<tailnet>.ts.net` URL that works from any browser.

### Option C: Same Home Wi-Fi / LAN Only
Run with `--host 0.0.0.0` (ideally with TLS certificates via `--cert` and `--key`):
```powershell
python server.py --host 0.0.0.0 --port 8765
```
Then open `http://<home-pc-lan-ip>:8765` from another device on the same Wi-Fi.

> **Note on school / work networks:** Whether external domains or tunnel services are accessible from a school or workplace computer depends on that network's own acceptable-use and firewall policies. Always follow your school or organization's IT policies.

---

## 3. Useful CLI Flags

```text
python server.py set-password                # Set/change hashed password in config.json
python server.py --host 127.0.0.1 --port 8765
python server.py --fps 30 --quality 75       # Higher default smoothness
python server.py --auto-lock-on-disconnect   # Lock Windows whenever viewer disconnects
python server.py --demo                      # Synthetic test screen (works on Linux/macOS too)
```

## 4. Security Tips
- Use a strong, unique password (`python server.py set-password`) — `config.json` stores only a salted PBKDF2 hash.
- Always connect over **HTTPS / WSS** (Cloudflare Tunnel and Tailscale Funnel provide TLS automatically).
- Keep `--host 127.0.0.1` when using a tunnel so nothing is exposed unnecessarily on your LAN.
- Use the **Lock PC** button (or `--auto-lock-on-disconnect`) when you're done so your home PC doesn't stay unlocked.
- Note: On Windows, standard non-elevated user processes cannot inject input into elevated (Administrator) UAC prompts or `Ctrl+Alt+Del` secure desktop screens by Windows security design.
