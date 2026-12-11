# Managed outbounds: FIREFOX and WARP

Lumen supervises two optional external cores and exposes each as a loopback
SOCKS5 outbound. Lumen never bundles their binaries and never claims they work
without one: an unconfigured or unhealthy outbound fails closed (the connection
errors; it never falls back to the server's own IP).

Configure them in **Settings → Managed outbounds** (or
`POST /api/outbounds/{FIREFOX|WARP}`). The command template supports
`$port`, `$data_dir` and `$config`; it is split with `shlex` and run without a
shell. The proxy always binds `127.0.0.1`.

## WARP (Aether)

Upstream: https://github.com/CluvexStudio/Aether (AGPL-3.0).

1. Download the Aether release for your platform and place the binary on the
   server (for example `/opt/aether/aether`).
2. Command template:

   ```
   /opt/aether/aether --wg --scan turbo -4 --bind 127.0.0.1:$port
   ```

   For MASQUE use `--masque` instead of `--wg` (HTTP/3), or add `--h2` for
   MASQUE over HTTP/2. Other useful flags: `--upstream socks5://host:port`,
   `--dual`/`-6`, `--exit-loc DE,SE`, `--noize firewall`.
3. Port: Aether's default is `1819`.
4. `$data_dir` is persistent (`DATA_DIR/outbounds/warp`); Aether stores its WARP
   identity there. Keep it, or every restart registers a new device and
   Cloudflare rate-limits you.
5. Enable and save. Health is a real SOCKS5 handshake; the outbound is only
   routable while the process is running and healthy.

Aether's SOCKS5 proxy has no authentication. Lumen only ever uses the loopback
address; never publish port 1819.

## FIREFOX (Arman VPN core)

Upstream: https://github.com/armanlife/arman-vpn-client (GPL-3.0). Unofficial
project; not affiliated with or endorsed by Mozilla.

The Arman core runs on Linux and needs a Firefox Account (the free quota is set
by Mozilla). On a Linux host:

1. Install the Arman VPN core/server package from its releases and start it.
2. It exposes a SOCKS5/HTTP proxy on port `10810` (and a web panel on `10820`).
3. Command template: run the core's service/CLI, or leave the command empty and
   point the outbound at an already-running core:

   ```
   /usr/local/bin/arman-vpn-core --socks5 127.0.0.1:$port --data $data_dir
   ```

   The exact flags come from the installed release (`arman-vpn --help`); Lumen
   does not invent them.
4. Port `10810`, then Enable and Save.

Adding the Firefox Account itself is an upstream, interactive step
(`arman-vpn add-account`). Without an account the core cannot connect, and
Lumen reports the outbound unhealthy instead of pretending it works.
