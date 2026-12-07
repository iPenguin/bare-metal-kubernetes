# Proton VPN egress

LAN and router-originated IPv4 traffic leaves through a Proton WireGuard
client on the router. Inbound WireGuard (`vpn`, UDP 51820) stays on the WAN.
Off by default. Templates: `roles/openwrt/templates/network.j2` and `firewall.j2`.
Defaults: `roles/openwrt/defaults/main.yaml` (`proton_vpn_*`).

## Enable

1. In the Proton account, generate a WireGuard config (Downloads > WireGuard).
   Pick the server and country.
2. Add these to `vaults/group_vars/all/network.yaml` with
   `ansible-vault encrypt_string`, never in plain text:
   `vault_proton_private_key` (`PrivateKey`), `vault_proton_endpoint`
   (server IP from `Endpoint`), `vault_proton_server_public_key` (`PublicKey`).
   Keep `diff: false` on any task that renders the key (already set on the
   network template task).
3. Set `proton_vpn_enabled: true` in `hosts/group_vars/router.yaml`.
4. `ansible-playbook run.yaml --tags openwrt --check --diff`, then without
   `--check`. The network config hides `--diff` (private keys).

## How it works

- `proton` has `ip4table 100`, so its default route is in table 100, not main.
- netifd `config rule` entries in `network.j2`, by priority:
  - 900: packets marked `proton_vpn_wan_mark` use main (WAN). Both WireGuard
    sockets carry the mark: the Proton endpoint and inbound `vpn` replies.
  - 910: traffic bound to the WAN device (DHCP, DDNS) uses main.
  - 920/930: `proton_vpn_bypass_sources` / `_destinations` use main.
  - 1000: main with `suppress_prefixlength 0`, so connected and WG routes
    win and only the WAN default is skipped.
  - 1100/1110: `proton_vpn_sources` (LAN) and router-originated traffic use
    table 100.
  - 1200 (kill switch on only): `proton_vpn_sources` are `unreachable`. If
    the tunnel is down, table 100 is empty and these stop LAN traffic from
    falling through to the WAN default. Router-originated traffic is not
    matched, so the router still falls back to the WAN (DDNS, ACME, `apk`).
- Firewall: zone `proton` (masq, MSS clamp), `lan` to `proton` forwarding.
  `proton_vpn_kill_switch: true` also drops `lan` to `wan` forwarding.
  `false` re-adds that forwarding: a full IPv4 leak if the tunnel is down.
- IPv6 is not tunneled. `Proton-block-v6-egress` always rejects `lan` to
  `wan` IPv6 when Proton is enabled, including with the kill switch off.
  The LAN /64, RA and PD are unchanged. The wan6 upstream DNS is dropped so
  the router resolves over the tunnel (v4). DDNS AAAA still uses the WAN.
- DNS: router upstreams (1.1.1.3, 1.0.0.3) are router-originated, so they use
  the tunnel. Proton DNS is not used. If the tunnel is down, those queries
  fall back to the WAN in plaintext. An output REJECT would also break ACME
  and DDNS, so this is left as-is.
- Replies to unsolicited WAN traffic (Allow-Ping and the like) match
  `in loopback` at 1110 and go into the tunnel, so WAN ping stops working.
- MTU 1420. Proton port forwarding (NAT-PMP) is not set up; it does not
  replace WAN inbound.

## Bypass

A new WAN port forward, or a host or destination that must not use Proton
(AT&T gateway admin, for example), needs
`proton_vpn_bypass_sources` / `proton_vpn_bypass_destinations` (CIDR lists).
They get a main-table rule and a `lan` to `wan` firewall rule.

## Verify

- `wg show proton` has a handshake. `ip rule` and `ip route show table 100`
  match the list above.
- `curl ifconfig.me` from a LAN host and a pod shows the Proton IP. A DNS
  leak test shows only Proton.
- A WireGuard handshake from outside to the Dynu name still works. The DDNS
  record is the WAN IP.
- Kill switch: `ifdown proton`; LAN loses internet, router keeps the WAN.
  `ifup proton` restores it.
- MTU: `ping -M do -s 1392 1.1.1.1` from a LAN host.

## Rollback

`proton_vpn_enabled: false`, then `--tags openwrt`. This restores the
previous config. If the router is unreachable, `ifdown proton` on the router
console and re-run.

## Notes

- The shared exit IP hits anonymous registry pull limits (Docker Hub) and API
  rate limits sooner. Use authenticated pulls or the Harbor proxy cache.
- Plex has no WAN forward, so remote clients use the plex.tv relay.
