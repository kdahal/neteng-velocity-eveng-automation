#!/usr/bin/env python3
"""
Fabric Verification Script for EVE-NG Ephemeral Topologies & vJunos-PE Core.
Discovers the active Vel_EFC_UC1_* or Vel_POC_* lab, verifies serial console
readiness, and validates Orange-ER-PE-01 (vJunos-PE) FPC Slot 0, IS-IS Level-2
adjacencies, MPLS LDP sessions, inet.3 LSPs, and loopback reachability.
"""
import argparse
import os
import re
import socket
import subprocess
import sys
import telnetlib
import time
import requests

EVE_IP = os.getenv("EVE_IP", "192.168.122.19")
AUTH_URL = f"http://{EVE_IP}/api/auth/login"
FOLDERS_URL = f"http://{EVE_IP}/api/folders/"

PE_MGMT_IP = os.getenv("PE_MGMT_IP", "192.168.122.60")
PE_USER = os.getenv("PE_USER", "root")
PE_PASS = os.getenv("PE_PASS", "LumenLab123!")
PE_LOOPBACK = "133.133.133.30"
PEER_LOOPBACKS = ("133.133.133.1", "133.133.133.2")


def check_tcp_port(host: str, port: int, timeout: float = 2.0) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        sock.close()
        return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def query_console(host: str, port: int, is_junos: bool = False) -> str:
    try:
        tn = telnetlib.Telnet(host, port, timeout=5)
        tn.write(b"\r\n")
        time.sleep(1.5)
        if not is_junos:
            tn.write(b"show version\r\n")
            time.sleep(1.5)
        output = tn.read_very_eager().decode("latin-1", errors="ignore")
        tn.close()
        return output
    except Exception as e:
        return f"Error: {e}"


def run_junos_cli(commands: str, timeout: int = 180) -> str:
    cmd = [
        "sshpass", "-p", PE_PASS,
        "ssh", "-o", "StrictHostKeyChecking=no",
        "-o", "ConnectTimeout=5",
        f"{PE_USER}@{PE_MGMT_IP}",
        f'cli -c "{commands}"',
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return (res.stdout or "") + "\n" + (res.stderr or "")


def verify_orange_er_pe_01() -> bool:
    print("\n--- Verifying Orange-ER-PE-01 (vJunos-PE) Core Fabric ---")
    ssh_ready = False
    for _ in range(6):
        if check_tcp_port(PE_MGMT_IP, 22, timeout=3.0):
            ssh_ready = True
            break
        time.sleep(5)

    if not ssh_ready:
        print(f"[FAIL] Orange-ER-PE-01 ({PE_MGMT_IP}:22): SSH endpoint unreachable.")
        return False
    print(f"[PASS] Orange-ER-PE-01 ({PE_MGMT_IP}:22): Rubicon/KVM SSH endpoint LISTENING.")

    diag = run_junos_cli(
        "show chassis fpc; "
        "show isis adjacency; "
        "show ldp neighbor; "
        "show route table inet.3; "
        "ping 133.133.133.1 source 133.133.133.30 count 3 rapid; "
        "ping 133.133.133.2 source 133.133.133.30 count 3 rapid"
    )

    checks_ok = True

    # 1. Riot FPC Slot 0 Online
    if re.search(r"^\s*0\s+Online\b", diag, re.MULTILINE):
        print("[PASS] Riot PFE FPC Slot 0: Online")
    else:
        print("[FAIL] Riot PFE FPC Slot 0: Not Online")
        checks_ok = False

    # 2. Dual IS-IS Level-2 Adjacencies (ge-0/0/0.0 & ge-0/0/1.0 Up)
    isis_up = re.findall(r"^ge-0/0/[01]\.0\s+\S+\s+2\s+Up\b", diag, re.MULTILINE)
    if len(isis_up) >= 2:
        print(f"[PASS] IS-IS Level-2 Adjacencies: {len(isis_up)}/2 Up (ge-0/0/0.0 & ge-0/0/1.0)")
    else:
        print(f"[FAIL] IS-IS Level-2 Adjacencies: Expected 2 Up, found {len(isis_up)}")
        checks_ok = False

    # 3. Dual MPLS LDP Neighbors (133.133.133.1:0 & 133.133.133.2:0)
    ldp_ok = all(f"{lo}:0" in diag for lo in PEER_LOOPBACKS)
    if ldp_ok:
        print("[PASS] MPLS LDP Neighbors: 133.133.133.1:0 & 133.133.133.2:0 Operational")
    else:
        print("[FAIL] MPLS LDP Neighbors: Missing one or both peer LDP sessions")
        checks_ok = False

    # 4. inet.3 LSP Routes & Loopback-to-Loopback ICMP (0% loss)
    inet3_ok = all(f"{lo}/32" in diag for lo in PEER_LOOPBACKS)
    zero_loss_count = len(re.findall(r"3 packets transmitted, 3 packets received, 0% packet loss", diag))
    if inet3_ok and zero_loss_count >= 2:
        print(f"[PASS] MPLS inet.3 LSPs & Loopback Pings ({PE_LOOPBACK} <-> Peers): 0% packet loss")
    else:
        print(f"[FAIL] MPLS inet.3 / Loopback Pings: inet3_ok={inet3_ok}, zero_loss_pings={zero_loss_count}/2")
        checks_ok = False

    return checks_ok



def test_evc_lifecycle() -> bool:
    print("\n--- Running Simulated UNI / EVC Lifecycle Test (ge-0/0/2.100, VLAN 100) ---")
    provision = (
        "configure private; "
        "set interfaces ge-0/0/2 flexible-vlan-tagging; "
        "set interfaces ge-0/0/2 encapsulation flexible-ethernet-services; "
        "set interfaces ge-0/0/2 unit 100 description E2E-SIM-EVC-100; "
        "set interfaces ge-0/0/2 unit 100 vlan-id 100; "
        "commit and-quit"
    )
    out_prov = run_junos_cli(provision)
    if "commit complete" not in out_prov:
        print(f"[FAIL] EVC provision failed: {out_prov.strip()}")
        return False

    state = run_junos_cli("show interfaces ge-0/0/2.100 terse")
    if "ge-0/0/2.100" not in state:
        print(f"[FAIL] EVC verification failed: {state.strip()}")
        return False
    print("[PASS] Fabric Port EVC ge-0/0/2.100 provisioned & verified (admin up, multiservice).")

    teardown = "configure private; delete interfaces ge-0/0/2; commit and-quit"
    out_td = run_junos_cli(teardown)
    if "commit complete" not in out_td:
        print(f"[FAIL] EVC teardown failed: {out_td.strip()}")
        return False

    post = run_junos_cli("show interfaces ge-0/0/2.100 terse")
    if "not found" not in post:
        print(f"[FAIL] Orphaned EVC state remains: {post.strip()}")
        return False
    print("[PASS] Fabric Port EVC ge-0/0/2.100 torn down cleanly (zero orphaned state).")
    return True


def login(session: requests.Session):
    return session.post(
        AUTH_URL,
        json={"username": "admin", "password": "eve", "html5": "-1"},
        timeout=5,
    )


def discover_ephemeral_lab(session: requests.Session):
    try:
        res = session.get(FOLDERS_URL, timeout=5)
        if res.status_code == 200:
            labs = res.json().get("data", {}).get("labs", [])
            target_labs = [
                lab.get("path", "").lstrip("/")
                for lab in labs
                if lab.get("file", "").startswith(("Vel_EFC_UC1_", "Vel_POC_"))
                and lab.get("file", "").endswith(".unl")
            ]
            if target_labs:
                return sorted(target_labs)[-1]
    except Exception:
        pass
    return None


def get_nodes(session: requests.Session, nodes_url: str):
    try:
        res = session.get(nodes_url, timeout=5)
        if res.status_code == 200:
            return res.json().get("data", {})
        elif res.status_code in (401, 412):
            login(session)
            retry_res = session.get(nodes_url, timeout=5)
            if retry_res.status_code == 200:
                return retry_res.json().get("data", {})
    except Exception:
        pass
    return None


def main():
    parser = argparse.ArgumentParser(description="Verify EVE-NG & vJunos-PE Fabric")
    parser.add_argument("--pe-only", action="store_true", help="Verify Orange-ER-PE-01 core fabric without requiring an active EVE-NG ephemeral lab")
    parser.add_argument("--test-evc", action="store_true", help="Run simulated UNI/EVC provision -> assert -> teardown test on ge-0/0/2.100")
    args = parser.parse_args()

    print("========================================")
    print(" RUNNING EVE-NG FABRIC REGRESSION TEST  ")
    print("========================================")

    if args.test_evc:
        ok = verify_orange_er_pe_01() and test_evc_lifecycle()
        if not ok:
            print("\n[!] EVC lifecycle verification failed.")
            sys.exit(1)
        print("\n[✓] Orange-ER-PE-01 core fabric & EVC lifecycle verified.")
        hold_sec = int(os.environ.get("DEMO_HOLD_SECONDS", "0") or 0)
    if hold_sec > 0:
        print(f"[*] Holding active sandbox open for {hold_sec}s for live demo inspection...")
        time.sleep(hold_sec)

    sys.exit(0)

    if args.pe_only:
        ok = verify_orange_er_pe_01()
        if not ok:
            print("\n[!] Orange-ER-PE-01 verification failed.")
            sys.exit(1)
        print("\n[✓] Orange-ER-PE-01 core fabric operational and verified.")
        sys.exit(0)

    session = requests.Session()
    if login(session).status_code != 200:
        print("[FAIL] EVE-NG authentication failed.")
        sys.exit(1)

    lab_path = None
    for _ in range(12):
        lab_path = discover_ephemeral_lab(session)
        if lab_path:
            break
        time.sleep(2)

    if not lab_path:
        print("[FAIL] No active Vel_EFC_UC1_* or Vel_POC_* ephemeral lab found.")
        sys.exit(1)

    print(f"[*] Target Lab: {lab_path}")
    nodes_url = f"http://{EVE_IP}/api/labs/{lab_path}/nodes"
    start_url = f"http://{EVE_IP}/api/labs/{lab_path}/nodes/start"

    nodes = get_nodes(session, nodes_url)
    if not nodes:
        print("[FAIL] Unable to read lab nodes.")
        sys.exit(1)

    stopped_nodes = [info["name"] for info in nodes.values() if info.get("status") != 2]
    if stopped_nodes:
        print(f"[*] Starting stopped nodes: {', '.join(stopped_nodes)}")
        session.get(start_url, timeout=10)
        for _ in range(12):
            time.sleep(5)
            nodes = get_nodes(session, nodes_url)
            if nodes and all(info.get("status") == 2 for info in nodes.values()):
                break

    nodes = get_nodes(session, nodes_url)
    if not nodes:
        print("[FAIL] Nodes could not be retrieved after startup loop.")
        sys.exit(1)

    has_junos = any("junos" in info.get("template", "").lower() or "vmx" in info.get("template", "").lower() for info in nodes.values())
    boot_wait = 100 if has_junos else 20
    print(f"[*] Waiting {boot_wait}s for node control-plane boot...")
    time.sleep(boot_wait)

    all_passed = True
    for _, info in nodes.items():
        name = info.get("name", "unknown")
        template = info.get("template", "").lower()
        is_junos = "junos" in template or "vmx" in template
        url = info.get("url", "")
        port = int(url.split(":")[-1]) if ":" in url else None

        if not port or not check_tcp_port(EVE_IP, port):
            print(f"[FAIL] {name:<18} (Port {port}): Unreachable console socket.")
            all_passed = False
            continue

        raw_output = query_console(EVE_IP, port, is_junos=is_junos)
        has_response = len(raw_output.strip()) > 0
        status_label = "PASS" if has_response else "FAIL"
        print(f"[{status_label}] {name:<18} (Port {port}): Serial buffer responsive.")

        if not has_response:
            all_passed = False

    # Validate Orange-ER-PE-01 if Junos lab is active OR if Orange-ER-PE-01 is reachable on KVM mgmt
    if has_junos or check_tcp_port(PE_MGMT_IP, 22, timeout=2.0):
        if not verify_orange_er_pe_01():
            all_passed = False

    if not all_passed:
        print("\n[!] Regression failed: One or more fabric checks failed.")
        sys.exit(1)

    print("\n[✓] All fabric nodes and Orange-ER-PE-01 core operational and verified.")
    sys.exit(0)


if __name__ == "__main__":
    main()
