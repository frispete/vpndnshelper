VPN DNS Helper
==============
This tool allows local DNS server to coexist with corporate VPN DNS server by
adjusting the dnsmasq configuration dynamically.

Description
-----------
If you want to set up a split DNS corporate VPN on a Linux system that is itself
included in an advanced local network environment with its own DNS server, you
may encounter an **unpleasant issue**: once the VPN connection is established, you
can no longer resolve local systems/services because the VPN **overwrites** the
local nameserver with the **company VPN nameserver**.

A simple solution would be to add the local systems to `/etc/hosts`, but what if
there are many, or if they change frequently?

A better solution to this problem is presented here: on the system, that needs
to access the corporate VPN (*vpn system*), we use `dnsmasq` as a resolver on
localhost, and instruct `dnsmasq` to resolve VPN destinations only with the
VPN nameserver. This should work even if your corporate DNS uses public domains
with private subdomains.

Prerequisites
-------------
Install `dnsmasq` on the *vpn system* in such a way that nameserver changes on VPN
start (e.g. triggered by the NetworkManager) do not end up in /etc/resolv.conf
but in another file (e.g. `/run/dnsmasq-resolvers.conf`). We do not supply this
file directly to `dnsmasq`, but adjust a `dnsmasq` config file dynamically
(e.g. `/etc/dnsmasq.d/vpndnshelper.conf`).

On a SUSE system, the network setup is done with `netconfig`. For our specific
needs, please check/adjust `/etc/sysconfig/network/config`:

```
NETCONFIG_DNS_POLICY="auto"
NETCONFIG_DNS_FORWARDER="dnsmasq"
NETCONFIG_DNS_FORWARDER_FALLBACK="no"
NETCONFIG_DNS_STATIC_SEARCHLIST=""
NETCONFIG_DNS_STATIC_SERVERS=""
```

Installation
------------
Create a config file with the name `/etc/dnsmasq.d/vpndnshelper.conf`:
```
# force primary interface
interface=lo
bind-interfaces
domain-needed

# disable dhcp
no-dhcp-interface=

# VPN DNS server
#server=/vpndomain.tld/othervpn.tld/12.34.56.78
# VPN DNS revres

# local DNS server
server=12.34.56.78
```

In this file, the section between the VPN DNS comments is adjusted dynamically.
The VPN domain names and the local server need to be set up correctly. Before
the VPN is started, it's a good idea to keep the VPN DNS server disabled.

The paths of `/run/dnsmasq-forwarders.conf` and `/etc/dnsmasq.d/vpndnshelper.conf`,
as well as the `dnsmasq` restart command can be changed via the environment.
See `vpndnshelper --help` for further configurability.

After installation checks
-------------------------
After a restart of the *vpn system*, `/etc/resolv.conf` should not contain any
nameserver entries. That forces the resolver to resolve via `localhost`, which is
handled by `dnsmasq`. `/run/dnsmasq-forwarders.conf` should only contain the local
nameserver, which must be manually assigned to the local DNS server in
`/etc/dnsmasq.d/vpndnshelper.conf`.

Operation
---------
When the VPN tunnel is established, netconfig will add the VPN nameserver with
higher priority to `/run/dnsmasq-forwarders.conf`. We monitor any changes to this
file, adjust `/etc/dnsmasq.d/vpndnshelper.conf` and restart `dnsmasq`.

When the VPN is started, we will rewrite VPN DNS `server=` lines. If multiple VPN
nameserver are supplied, the first `server=` line is used as a template for all
entries, and the comments are removed.

When the VPN is shut down, the `server=` entries are simply commented out again.

Issues and Caveats
------------------
We monitor filesystem changes to `/run/dnsmasq-forwarders.conf` with `pyinotify`.
During development, we noticed a race between `IN_CLOSE_WRITE` and file mtime
changes.

Another option to get noticed from VPN state changes is `dbus`, but this would
make us depending harder on `NetworkManager` and comes with its own can of worms.

On startup, `vpndnshelper` reconciles the state of the `dnsmasq` config with the
forwarders: `/etc/dnsmasq.d/vpndnshelper.conf` survives a crash or power loss,
while `/run/dnsmasq-forwarders.conf` doesn't. If VPN nameserver are enabled in
the config, but absent from the forwarders, the VPN is down, the config is
stale, and gets reset (dnsmasq is restarted). If they are still listed, the VPN
is up, and the helper picks up the current state without touching the config.
This makes it safe to restart `vpndnshelper` (or let systemd do it via
`Restart=on-failure`) at any time.

The local nameserver are the ones in the forwarders at startup (without the
active VPN nameserver). Nameserver, that show up later, are considered VPN
nameserver. If the DHCP supplied local nameserver change during operation,
restart `vpndnshelper` (with the VPN torn down) to learn the new set.

Only the lines between the `# VPN DNS server` and `# VPN DNS revres` tags are
touched. Other lines, including further `server=/domain/ip` lines, stay as is.
The config file is replaced atomically, the previous version is kept as
`vpndnshelper.conf~`.

Hooks
-----
`vpndnshelper` notices, when the VPN comes up or goes down. This is the right
moment for other local adjustments, so it runs the executables in
`/etc/vpndnshelper.d/up.d/` and `/etc/vpndnshelper.d/down.d/` (set `HOOKDIR` to
use another directory), sorted by name, like `run-parts`. The environment holds:

```
VPN_STATE=up|down
VPN_NAMESERVER=10.0.0.1 10.0.0.2    # the VPN nameserver, empty for down
LOCAL_NAMESERVER=192.168.1.1        # the local nameserver
```

- The `up` hooks run when VPN nameserver show up (and again, if they change),
  after dnsmasq was reconfigured. The `down` hooks run when they disappear.
- On startup, the `up` hooks run, if the VPN is already up, and the `down`
  hooks run, if a stale config was reset (see above). Hooks must be idempotent.
- The VPN client installs its routes after it called its up script, which
  triggers us. So a hook can add routes, but can't test the tunnel.
- A hook must be owned by the user running `vpndnshelper` (root) and must not
  be writable by others, otherwise it is skipped. Hidden files and backups
  (`~`, `.rpmsave`, ...) are ignored.
- A hook has 30 seconds. Then its process group is killed. Errors are logged,
  and never fatal. Don't leave background processes behind.

See `examples/10-local-routes` in the documentation directory.

Split-tunnel VPN next to a LAN: checklist
-----------------------------------------
Besides DNS, a split-tunnel VPN affects the host in more ways:

1. **Routes.** A pushed route like `10.0.0.0/8` hides local networks inside of
   it, and the replies to them are sent into the tunnel. Check each local
   network with `ip route get ADDRESS` while the VPN is up. Fix: more specific
   routes via the local gateway. OpenVPN does this in the client profile with
   `route NETWORK NETMASK net_gateway`, anything else with a hook (see above).
2. **Firewall.** The tunnel interface lands in the default zone of `firewalld`
   with all its services open to the VPN's network. Put it into a zone, that
   drops incoming connections: `firewall-cmd --permanent --zone=drop
   --add-interface=tun0`, and the same without `--permanent`. Replies to our
   own connections still pass.
3. **Search domains.** `netconfig` ranks the settings of a VPN above all others,
   `NETCONFIG_DNS_STATIC_SEARCHLIST` cannot change that. A short name is then
   tried with the VPN domains first: the VPN's DNS sees your local host names,
   and a name that exists on both sides resolves to the wrong host. For
   OpenVPN, prepend the local domain in `/etc/openvpn/client.up`, where the
   search list is passed to `netconfig`:
   `echo "DNSSEARCH='LOCALDOMAIN ${dns_domain[*]}'"`
4. **Second local nameserver.** Add another `server=` line below the local
   server, so that resolving works, while one of them is down.
5. **Verify** after the next VPN start: `ip route get ADDRESS` for the local
   networks, `grep ^search /etc/resolv.conf`, and
   `firewall-cmd --get-zone-of-interface=tun0`.

Run the tests with `python3 -m pytest tests`.
