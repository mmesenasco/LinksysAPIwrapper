"""Build a single state snapshot from JNAP, used by GUI, API and MQTT."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any

from .jnap import JNAPClient

# 5GHz DFS channels (EU/FCC): a backhaul here can drop on radar detection.
DFS_CHANNELS = set(range(52, 65)) | set(range(100, 145))


@dataclass
class Node:
    name: str
    device_id: str
    model: str
    location: str
    ip: str
    serial: str
    firmware: str
    role: str  # Master / Slave
    online: bool = True


@dataclass
class Backhaul:
    node: str          # friendly location of the child node
    node_ip: str
    parent_ip: str
    connection_type: str  # Wired / Wireless
    band: str | None = None
    channel: int | None = None
    rssi_station: int | None = None
    rssi_ap: int | None = None
    speed_mbps: float | None = None
    is_dfs: bool = False


@dataclass
class State:
    ok: bool = False
    error: str | None = None
    updated: float = field(default_factory=time.time)
    poll_seconds: float = 0.0
    router: dict[str, Any] = field(default_factory=dict)
    wan: dict[str, Any] = field(default_factory=dict)
    nodes: list[Node] = field(default_factory=list)
    backhaul: list[Backhaul] = field(default_factory=list)
    clients_total: int = 0
    clients_per_node: dict[str, int] = field(default_factory=dict)
    clients: list[dict] = field(default_factory=list)
    leases: list[dict] = field(default_factory=list)
    security: dict[str, Any] = field(default_factory=dict)
    radio: list[dict] = field(default_factory=list)
    firmware: list[dict] = field(default_factory=list)
    speedtest: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["updated_iso"] = time.strftime(
            "%Y-%m-%dT%H:%M:%S%z", time.localtime(self.updated)
        )
        return d


def _props(dev: dict) -> dict:
    return {p["name"]: p.get("value") for p in dev.get("properties", []) or []}


def _device_mac(dev: dict) -> str:
    """MAC of a device even when GetDevices3 returns an empty "connections".
    Falls back to knownMACAddresses / knownInterfaces, which the record keeps
    even while the mesh is not reporting the device as connected."""
    conns = dev.get("connections") or []
    if conns and conns[0].get("macAddress"):
        return conns[0]["macAddress"].upper()
    for m in dev.get("knownMACAddresses") or []:
        if m:
            return m.upper()
    for itf in dev.get("knownInterfaces") or []:
        if itf.get("macAddress"):
            return itf["macAddress"].upper()
    return ""


def _safe_radio(r: dict) -> dict:
    """Extract a radio's config WITHOUT any secret (passphrases are dropped)."""
    s = r.get("settings") or {}
    return {
        "radio_id": r.get("radioID"),
        "band": r.get("band") or s.get("band"),
        "ssid": s.get("ssid"),
        "channel": s.get("channel"),
        "width": s.get("channelWidth"),
        "security": s.get("security"),
        "mode": s.get("mode"),
        "enabled": s.get("isEnabled"),
        # NB: s.get("wpaPersonalSettings"/"passphrase") deliberately omitted.
    }


async def _collect_radio(client: JNAPClient, nodes: list[Node]) -> list[dict]:
    """Per-node radio config. GetRadioInfo on the master gives the master's
    radios; each node is queried on its own IP for its ACTUAL channels. Never
    returns passphrases.
    """
    out: list[dict] = []

    async def one(name: str, ip: str, getter) -> None:
        info = await getter("wirelessap/GetRadioInfo3")
        if info is None:
            info = await getter("wirelessap/GetRadioInfo")
        if info:
            out.append({
                "node": name, "ip": ip,
                "radios": [_safe_radio(r) for r in info.get("radios", []) or []],
            })

    master_ip = next((n.ip for n in nodes if n.role == "Master"), "")
    master_name = next((n.name for n in nodes if n.role == "Master"), "Router")
    await one(master_name, master_ip,
              lambda a: client.try_call(a))
    for node in nodes:
        if node.role == "Master" or not node.ip:
            continue
        await one(node.name, node.ip,
                  lambda a, ip=node.ip: client.try_call_host(f"http://{ip}", a))
    return out


async def _collect_firmware(client: JNAPClient, nodes: list[Node]) -> list[dict]:
    """Per-node last successful firmware-update check (UUID → node name)."""
    uuid_to_name = {n.device_id: n.name for n in nodes}
    fw = await client.try_call("nodes/firmwareupdate/GetFirmwareUpdateStatus")
    out: list[dict] = []
    if fw:
        for e in fw.get("firmwareUpdateStatus", []) or []:
            uuid = e.get("deviceUUID", "")
            out.append({"node": uuid_to_name.get(uuid, uuid),
                        "last_check": e.get("lastSuccessfulCheckTime")})
    return out


async def _collect_speedtest(client: JNAPClient, limit: int = 20) -> list[dict]:
    """Stored WAN speedtest history (newest first). Bandwidth kbps → Mbps."""
    r = await client.try_call("healthcheck/GetHealthCheckResults",
                              {"includeModuleResults": True})
    out: list[dict] = []
    if r:
        for e in r.get("healthCheckResults", []) or []:
            st = e.get("speedTestResult") or {}
            out.append({
                "timestamp": e.get("timestamp"),
                "exit": st.get("exitCode"),
                "latency": st.get("latency"),
                "down_mbps": round((st.get("downloadBandwidth") or 0) / 1000, 1),
                "up_mbps": round((st.get("uploadBandwidth") or 0) / 1000, 1),
            })
        out.sort(key=lambda x: x["timestamp"] or "", reverse=True)
        out = out[:limit]
    return out


async def _collect_security(client: JNAPClient) -> dict:
    """Read-only security posture + exposure. All best-effort.

    Never reads or stores secrets (e.g. guest password); only on/off state.
    """
    sec: dict[str, Any] = {}

    fw = await client.try_call("firewall/GetFirewallSettings")
    if fw:
        sec["firewall_ipv4"] = fw.get("isIPv4FirewallEnabled")
        sec["firewall_ipv6"] = fw.get("isIPv6FirewallEnabled")
        sec["block_anonymous"] = fw.get("blockAnonymousRequests")

    mg = await client.try_call("routermanagement/GetManagementSettings")
    if mg:
        sec["manage_remote"] = mg.get("canManageRemotely")
        sec["manage_http"] = mg.get("canManageUsingHTTP")
        sec["manage_https"] = mg.get("canManageUsingHTTPS")

    dmz = await client.try_call("firewall/GetDMZSettings")
    if dmz:
        sec["dmz"] = dmz.get("isDMZEnabled")

    upnp = await client.try_call("routerupnp/GetUPnPSettings")
    if upnp:
        sec["upnp"] = upnp.get("isUPnPEnabled")

    wps = await client.try_call("wirelessap/GetWPSServerSettings")
    if wps:
        sec["wps"] = wps.get("enabled")

    ap = await client.try_call("core/IsAdminPasswordDefault")
    if ap:
        sec["admin_default"] = ap.get("isAdminPasswordDefault")

    gn = await client.try_call("guestnetwork/GetGuestNetworkSettings")
    if gn:
        sec["guest_enabled"] = gn.get("isGuestNetworkEnabled")
        sec["guest_ssid"] = gn.get("guestSSID")   # SSID only, never the password

    mf = await client.try_call("macfilter/GetMACFilterSettings")
    if mf:
        sec["mac_filter_mode"] = mf.get("macFilterMode")
        sec["mac_filter_count"] = len(mf.get("macAddresses") or [])

    fwu = await client.try_call("firmwareupdate/GetFirmwareUpdateSettings")
    if fwu:
        sec["fw_update_policy"] = fwu.get("updatePolicy")
    fws = await client.try_call("firmwareupdate/GetFirmwareUpdateStatus")
    if fws:
        sec["fw_last_check"] = fws.get("lastSuccessfulCheckTime")

    pf = await client.try_call("firewall/GetSinglePortForwardingRules")
    if pf:
        sec["port_forwards"] = [
            {
                "description": r.get("description", ""),
                "external_port": r.get("externalPort"),
                "internal_ip": r.get("internalServerIPAddress", ""),
                "protocol": r.get("protocol", ""),
                "enabled": r.get("isEnabled", True),
            }
            for r in (pf.get("rules") or [])
        ]

    return sec


async def poll(client: JNAPClient, include_slow: bool = True) -> State:
    """One poll. Fast tier (nodes, clients, backhaul, WAN) always runs; the slow
    tier (leases, security, radio, firmware, speedtest) runs only when
    include_slow is set — the caller caches it between fast polls.
    """
    start = time.time()
    st = State()
    try:
        info = await client.call("core/GetDeviceInfo", auth=False)
        st.router = {
            "model": info.get("modelNumber"),
            "firmware": info.get("firmwareVersion"),
            "firmware_date": info.get("firmwareDate"),
            "serial": info.get("serialNumber"),
        }

        devices = (
            await client.call("devicelist/GetDevices3", {"sinceRevision": 0})
        ).get("devices", [])

        # Pass 1: nodes, so clients can resolve their parent node name.
        id_to_name: dict[str, str] = {}
        ip_to_name: dict[str, str] = {}
        for dev in devices:
            if dev.get("nodeType") is None:
                continue
            conns = dev.get("connections") or [{}]
            ip = conns[0].get("ipAddress", "")
            props = _props(dev)
            name = props.get("userDeviceLocation") or dev.get("friendlyName", "?")
            node = Node(
                name=name,
                device_id=dev.get("deviceID", ""),
                model=dev.get("model", {}).get("modelNumber", "?"),
                location=name,
                ip=ip,
                serial=dev.get("unit", {}).get("serialNumber", ""),
                firmware=dev.get("unit", {}).get("firmwareVersion", ""),
                role=dev.get("nodeType", ""),
            )
            st.nodes.append(node)
            id_to_name[node.device_id] = name
            if ip:
                ip_to_name[ip] = name

        # Live wireless metrics keyed by MAC (best effort). The master only
        # knows the clients associated to ITSELF, so we also query each slave
        # node on its own IP and merge — otherwise clients on the nodes have no
        # signal/band/rate. Each client associates to one node, so no conflict.
        netmap: dict[str, dict] = {}

        def _merge(nc: dict | None) -> None:
            if not nc:
                return
            for c in nc.get("connections", []) or []:
                m = (c.get("macAddress") or "").upper()
                if m:
                    netmap[m] = c

        _merge(await client.try_call("networkconnections/GetNetworkConnections"))
        for node in st.nodes:
            if node.role == "Master" or not node.ip:
                continue
            _merge(await client.try_call_host(
                f"http://{node.ip}", "networkconnections/GetNetworkConnections"))

        # Pass 2: clients (everything that is not a node).
        # IMPORTANT: on this firmware GetDevices3 returns an empty "connections"
        # for many clients that are in fact online (confirmed with a wired/Wi-Fi
        # PC that showed connections=[]), so connection presence is NOT a
        # reliable online signal. We therefore show every *named* device and
        # derive a best-effort status from live associations
        # (GetNetworkConnections) and, on the slow tier, DHCP leases — we never
        # declare a named device "offline" just because the mesh stopped
        # reporting it. Records with no name and no live trace (the hundreds of
        # stale randomized-MAC phone entries the Velop keeps for years) are
        # dropped from the list.
        per_node: dict[str, int] = {}
        for dev in devices:
            if dev.get("nodeType") is not None:
                continue
            conns = dev.get("connections") or []
            conn = conns[0] if conns else {}
            props = _props(dev)
            model = dev.get("model") or {}
            unit = dev.get("unit") or {}
            mac = _device_mac(dev)
            nd = netmap.get(mac)
            named = bool((props.get("userDeviceName") or "").strip())
            live = nd is not None or bool(conns)   # positive live evidence
            if not named and not live:
                continue   # stale junk record — not shown, not deleted
            # Honest status: "online" only with live evidence; otherwise "idle"
            # (named but currently unreported — NOT offline). The slow-tier
            # lease pass below may upgrade an idle client to "lease".
            status = "online" if live else "idle"
            online = live
            # GetNetworkConnections nests wireless info under "wireless";
            # its absence (for an entry that exists) means a wired client.
            wl = (nd or {}).get("wireless") or {}
            is_wireless = bool(wl)
            band = wl.get("band") or ""
            signal = wl.get("signalDecibels")   # SNR-like, higher is better
            guest = bool(wl.get("isGuest")) if is_wireless else False
            rate = (nd or {}).get("negotiatedMbps", conn.get("negotiatedMbps"))
            if is_wireless:
                connection = "Wireless"
            elif nd is not None:
                connection = "Wired"
            else:
                connection = ""   # unknown -> show "—", never guess
            parent = conn.get("parentDeviceID") or (nd or {}).get("parentDeviceID")
            node_name = id_to_name.get(parent, "") if parent else ""
            st.clients.append({
                "name": props.get("userDeviceName") or dev.get("friendlyName") or "?",
                "mac": mac,
                "ip": conn.get("ipAddress") or (nd or {}).get("ipAddress", ""),
                "ipv6": conn.get("ipv6Address", ""),
                "node": node_name,
                "type": props.get("userDeviceType") or model.get("deviceType", ""),
                "manufacturer": props.get("userDeviceManufacturer")
                or model.get("manufacturer", ""),
                "model": props.get("userDeviceModelNumber")
                or model.get("modelNumber", ""),
                "os": props.get("userDeviceOS") or unit.get("operatingSystem", ""),
                "connection": connection,
                "band": band,
                "signal": signal,
                "guest": guest,
                "rate_mbps": rate,
                "online": online,
                "status": status,
                "named": named,
            })
            if online:
                key = node_name or "?"
                per_node[key] = per_node.get(key, 0) + 1

        st.clients_total = sum(1 for c in st.clients if c["online"])
        st.clients_per_node = per_node

        # DHCP leases (ARP-like view): merge leases + reservations + live status.
        # Slow tier — leases change slowly.
        if include_slow:
            reserved: set[str] = set()
            lan = await client.try_call("router/GetLANSettings")
            if lan:
                for r in (lan.get("dhcpSettings") or {}).get("reservations", []) or []:
                    reserved.add((r.get("macAddress") or "").upper())
            by_mac = {c["mac"]: c for c in st.clients}
            ld = await client.try_call("router/GetDHCPClientLeases")
            if ld:
                for lease in ld.get("leases", []) or []:
                    mac = (lease.get("macAddress") or "").upper()
                    c = by_mac.get(mac)
                    # A current DHCP lease is ARP-like evidence the device is on
                    # the network: upgrade an "idle" (named, unreported) client
                    # to "lease" so the UI stops implying it is gone.
                    if c is not None and c.get("status") == "idle":
                        c["status"] = "lease"
                        # fill in what the mesh didn't report, from the lease
                        if not c.get("ip"):
                            c["ip"] = lease.get("ipAddress") or ""
                    st.leases.append({
                        "host": lease.get("hostName") or "",
                        "ip": lease.get("ipAddress") or "",
                        "mac": mac,
                        "expiration": lease.get("expiration") or "",
                        "type": "Reserved" if mac in reserved else "Dynamic",
                        "online": bool(c and c.get("online")),
                        "node": (c or {}).get("node", ""),
                    })

        # Backhaul (parent + per-link radio metrics)
        bh = await client.try_call("nodes/diagnostics/GetBackhaulInfo")
        backhaul_ok = bh is not None   # distinguish "failed read" from "node absent"
        if bh:
            for b in bh.get("backhaulDevices", []):
                wc = b.get("wirelessConnectionInfo") or {}
                ch = wc.get("channel")
                st.backhaul.append(
                    Backhaul(
                        node=ip_to_name.get(b.get("ipAddress", ""), b.get("ipAddress", "")),
                        node_ip=b.get("ipAddress", ""),
                        parent_ip=b.get("parentIPAddress", ""),
                        connection_type=b.get("connectionType", ""),
                        band=wc.get("radioID"),
                        channel=ch,
                        rssi_station=wc.get("stationRSSI"),
                        rssi_ap=wc.get("apRSSI"),
                        speed_mbps=(
                            float(b["speedMbps"]) if b.get("speedMbps") else None
                        ),
                        is_dfs=ch in DFS_CHANNELS if isinstance(ch, int) else False,
                    )
                )

        # Mark online nodes: master + any child seen in backhaul. If the
        # backhaul read FAILED (not merely empty), we can't tell — keep nodes
        # online rather than falsely flapping every slave down for one cycle.
        seen_ips = {b.node_ip for b in st.backhaul}
        for node in st.nodes:
            if node.role == "Master":
                node.online = True
            elif backhaul_ok:
                node.online = node.ip in seen_ips
            else:
                node.online = True   # unknown read → don't declare down

        # WAN status (best effort; action name varies by firmware)
        wan = await client.try_call("router/GetWANStatus")
        if wan:
            st.wan = {
                "status": wan.get("wanStatus"),
                "type": (wan.get("wanConnection") or {}).get("wanType"),
                "ip": (wan.get("wanConnection") or {}).get("ipAddress"),
            }

        # Slow tier — config/diagnostics that change rarely.
        if include_slow:
            st.security = await _collect_security(client)
            st.radio = await _collect_radio(client, st.nodes)
            st.firmware = await _collect_firmware(client, st.nodes)
            st.speedtest = await _collect_speedtest(client)

        st.ok = True
    except Exception as exc:  # noqa: BLE001 - surface any failure to the GUI
        st.ok = False
        st.error = f"{type(exc).__name__}: {exc}"

    st.poll_seconds = round(time.time() - start, 3)
    st.updated = time.time()
    return st
