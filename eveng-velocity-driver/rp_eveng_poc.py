#!/usr/bin/env python3
import sys
import os
import json
import time
import traceback
import argparse
import requests


# EFC Use Case 1: UNI Direct to Orange ER/VAR PE (Juniper vJunos-router + VPCS UNI Endpoint)
# Interface mapping in EVE-NG vJunos-router:
#   eth0 -> fxp0 (OOB Management attached to pnet0 / Cloud0 on 192.168.122.0/24 for Rubicon SSH Port 22)
#   eth1 -> ge-0/0/0 (Core Backbone link to Orange-ER-PE-02)
#   eth2 -> ge-0/0/1 (Direct UNI / eLynk access port facing Customer-UNI-01)
STARTUP_CONFIGS = {
    "Orange-ER-PE-01": """system {
    host-name Orange-ER-PE-01;
    root-authentication {
        encrypted-password "$6$rounds=656000$SaltForLab$8B9.1zL2fB3d8Q1z9W5x0K7m2N4p6R8t0V2w4Y6a8C0e2G4i6K8m0O2q4S6u8W0y2A4c6E8g0I2k4M6o8Q0s2U4w6/";
    }
    login {
        user admin {
            uid 2000;
            class super-user;
            authentication {
                encrypted-password "$6$rounds=656000$SaltForLab$8B9.1zL2fB3d8Q1z9W5x0K7m2N4p6R8t0V2w4Y6a8C0e2G4i6K8m0O2q4S6u8W0y2A4c6E8g0I2k4M6o8Q0s2U4w6/";
            }
        }
    }
    services {
        ssh {
            root-login allow;
        }
        netconf {
            ssh;
        }
    }
}
interfaces {
    fxp0 {
        unit 0 {
            family inet {
                address 192.168.122.60/24;
            }
        }
    }
    ge-0/0/0 {
        description "Core-Backbone-to-PE02";
        unit 0 {
            family inet {
                address 10.10.1.1/30;
            }
        }
    }
    ge-0/0/1 {
        description "UNI-Access-Port-Direct";
        flexible-vlan-tagging;
        encapsulation flexible-ethernet-services;
        unit 100 {
            description "Dynamic-Connections-EVC-100";
            encapsulation vlan-bridge;
            vlan-id 100;
        }
    }
    lo0 {
        unit 0 {
            family inet {
                address 10.255.0.1/32;
            }
        }
    }
}
routing-options {
    static {
        route 0.0.0.0/0 next-hop 192.168.122.1;
    }
    router-id 10.255.0.1;
}
""",
    "Orange-ER-PE-02": """system {
    host-name Orange-ER-PE-02;
    services {
        ssh;
        netconf {
            ssh;
        }
    }
}
interfaces {
    fxp0 {
        unit 0 {
            family inet {
                address 192.168.122.61/24;
            }
        }
    }
    ge-0/0/0 {
        description "Core-Backbone-to-PE01";
        unit 0 {
            family inet {
                address 10.10.1.2/30;
            }
        }
    }
    lo0 {
        unit 0 {
            family inet {
                address 10.255.0.2/32;
            }
        }
    }
}
routing-options {
    static {
        route 0.0.0.0/0 next-hop 192.168.122.1;
    }
    router-id 10.255.0.2;
}
""",
    "Customer-UNI-01": "ip 192.168.100.2/24 192.168.100.1\nsave\n"
}


def _debug_log(msg):
    try:
        with open("/tmp/vel_driver_debug.log", "a") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


class EveNgClient:
    """Wrapper around EVE-NG Pro REST API with automatic 412 session-kick recovery."""
    def __init__(self, base_url, username, password):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def login(self):
        login_url = f"{self.base_url}/auth/login"
        payload = json.dumps({"username": self.username, "password": self.password, "html5": -1})
        res = self.session.post(login_url, data=payload, timeout=15)
        if res.status_code not in (200, 201):
            raise RuntimeError(f"EVE-NG login failed ({res.status_code}): {res.text}")

    def _req(self, method, path, **kwargs):
        url = f"{self.base_url}{path}"
        kwargs.setdefault("timeout", 20)
        res = self.session.request(method, url, **kwargs)
        if res.status_code in (401, 412):
            self.login()
            res = self.session.request(method, url, **kwargs)
        return res

    def logout(self):
        try:
            self.session.get(f"{self.base_url}/auth/logout", timeout=5)
        except Exception:
            pass

    def create_lab(self, lab_path, lab_name):
        payload = json.dumps({"path": lab_path, "name": lab_name, "version": "1"})
        res = self._req("POST", "/labs", data=payload)
        if res.status_code not in (200, 201):
            raise RuntimeError(f"Failed to create lab {lab_name}: {res.text}")

    def add_node(self, full_lab_path, node_type, template, node_name, left=200, top=200):
        body = {
            "type": node_type,
            "template": template,
            "name": node_name,
            "left": left,
            "top": top
        }
        if node_type == "qemu":
            # vJunos-router 26.2R1.7 minimum resources: 4 vCPU, 5120MB RAM, 4 NICs
            body["cpu"] = 4
            body["ram"] = 5120
            body["ethernet"] = 4
        elif node_type == "vpcs":
            body["ethernet"] = 1

        res = self._req("POST", f"/labs{full_lab_path}/nodes", data=json.dumps(body))
        data = res.json()
        if res.status_code not in (200, 201) or data.get("status") != "success":
            raise RuntimeError(f"Failed to add node {node_name}: {res.text}")
        return data["data"]["id"]

    def set_startup_config(self, full_lab_path, node_id, config_text):
        try:
            res_cfg = self._req("PUT", f"/labs{full_lab_path}/configs/{node_id}", data=json.dumps({"data": config_text}), timeout=25)
            res_node = self._req("PUT", f"/labs{full_lab_path}/nodes/{node_id}", data=json.dumps({"config": "1"}), timeout=25)
            if res_cfg.status_code not in (200, 201) or res_node.status_code not in (200, 201):
                _debug_log(f"Non-fatal config notice node {node_id}: cfg={res_cfg.status_code}, node={res_node.status_code}")
        except Exception as e:
            _debug_log(f"Non-fatal config exception node {node_id}: {e}")

    def add_network(self, full_lab_path, net_type, net_name, left=400, top=200):
        payload = json.dumps({
            "type": net_type,
            "name": net_name,
            "left": left,
            "top": top,
            "visibility": "1"
        })
        res = self._req("POST", f"/labs{full_lab_path}/networks", data=payload)
        data = res.json()
        if res.status_code not in (200, 201) or data.get("status") != "success":
            raise RuntimeError(f"Failed to add network {net_name} ({net_type}): {res.text}")
        return int(data["data"]["id"])

    def connect_interface(self, full_lab_path, node_id, iface_id, network_id):
        payload = json.dumps({str(iface_id): int(network_id)})
        res = self._req("PUT", f"/labs{full_lab_path}/nodes/{node_id}/interfaces", data=payload)
        if res.status_code not in (200, 201):
            raise RuntimeError(f"Failed to connect node {node_id} iface {iface_id}: {res.text}")

    def start_all_nodes(self, full_lab_path):
        for attempt in range(3):
            res = self._req("GET", f"/labs{full_lab_path}/nodes/start", timeout=30)
            if res.status_code in (200, 201):
                return
            time.sleep(2)
        raise RuntimeError(f"Failed to start lab nodes ({res.status_code}): {res.text}")

    def stop_all_nodes(self, full_lab_path):
        try:
            self._req("GET", f"/labs{full_lab_path}/nodes/stop", timeout=30)
        except Exception:
            pass

    def delete_lab(self, full_lab_path):
        res = self._req("DELETE", f"/labs{full_lab_path}", timeout=20)
        return res.status_code in (200, 204)


def _resolve_lab_name(args):
    res_id = (
        args.reservation_id
        or os.environ.get("VELOCITY_PARAM_reservationId")
        or str(int(time.time() * 1000))
    ).strip()
    return f"Vel_EFC_UC1_{res_id}"


def cmd_get_ports(args):
    ports = [
        {"name": "eth1", "status": "online", "properties": {"ipAddress": "192.168.122.19"}},
        {"name": "eth2", "status": "online", "properties": {"ipAddress": "192.168.122.19"}}
    ]
    sys.stdout.write(json.dumps({"ports": ports}))
    sys.exit(0)


def cmd_get_properties(args):
    sys.stdout.write(json.dumps({
        "properties": {
            "manufacturerName": "Juniper-EVE-NG",
            "modelName": "vJunos-EFC-UseCase1"
        }
    }))
    sys.exit(0)


def cmd_init_resource(args, action_name):
    lab_name = _resolve_lab_name(args)
    lab_full_path = f"/{lab_name}.unl"
    try:
        with open("/tmp/vel_active_lab.txt", "w") as sf:
            sf.write(lab_full_path)
    except Exception as e:
        _debug_log(f"Warning writing state file: {e}")

    eve_url = args.eve_url or os.environ.get("VELOCITY_PARAM_property_eve_url", "http://192.168.122.19/api")
    eve_username = args.eve_username or os.environ.get("VELOCITY_PARAM_property_eve_username", "admin")
    eve_password = args.eve_password or os.environ.get("VELOCITY_PARAM_property_eve_password", "eve")
    pe_template = args.node_template or os.environ.get("VELOCITY_PARAM_property_node_template", "vjunosrouter")

    client = EveNgClient(eve_url, eve_username, eve_password)
    try:
        client.login()
        client.create_lab("/", lab_name)

        # 1. Create Management Cloud0 (pnet0) + UNI Access & Core Backbone bridges
        net_mgmt = client.add_network(lab_full_path, "pnet0", "Mgmt_Cloud0", left=520, top=80)
        net_uni = client.add_network(lab_full_path, "bridge", "UNI_Access_Link", left=260, top=220)
        net_core = client.add_network(lab_full_path, "bridge", "Core_Backbone_Link", left=520, top=260)

        # 2. Instantiate Customer UNI endpoint + 2 Orange ER/VAR PEs (vJunos-router)
        uni_id = client.add_node(lab_full_path, "vpcs", "vpcs", "Customer-UNI-01", left=140, top=160)
        pe1_id = client.add_node(lab_full_path, "qemu", pe_template, "Orange-ER-PE-01", left=380, top=220)
        pe2_id = client.add_node(lab_full_path, "qemu", pe_template, "Orange-ER-PE-02", left=660, top=220)
        time.sleep(1)

        # 3. Inject Day-Zero / EVC configs before first boot
        client.set_startup_config(lab_full_path, uni_id, STARTUP_CONFIGS["Customer-UNI-01"])
        client.set_startup_config(lab_full_path, pe1_id, STARTUP_CONFIGS["Orange-ER-PE-01"])
        client.set_startup_config(lab_full_path, pe2_id, STARTUP_CONFIGS["Orange-ER-PE-02"])

        # 4. Wire interfaces:
        #    PE-01 & PE-02 iface 0 (fxp0) <-> Mgmt_Cloud0 (pnet0 -> 192.168.122.60 & .61 for Rubicon SSH)
        #    Customer-UNI-01 (eth0) <-> Orange-ER-PE-01 (iface 2 = ge-0/0/1 UNI port)
        #    Orange-ER-PE-01 (iface 1 = ge-0/0/0) <-> Orange-ER-PE-02 (iface 1 = ge-0/0/0)
        client.connect_interface(lab_full_path, pe1_id, iface_id=0, network_id=net_mgmt)
        client.connect_interface(lab_full_path, pe2_id, iface_id=0, network_id=net_mgmt)
        client.connect_interface(lab_full_path, uni_id, iface_id=0, network_id=net_uni)
        client.connect_interface(lab_full_path, pe1_id, iface_id=2, network_id=net_uni)
        client.connect_interface(lab_full_path, pe1_id, iface_id=1, network_id=net_core)
        client.connect_interface(lab_full_path, pe2_id, iface_id=1, network_id=net_core)

        time.sleep(1)
        client.start_all_nodes(lab_full_path)

        props = {
            "eve_lab_path": lab_full_path,
            "use_case": "EFC_UseCase1_UNI_Direct_PE",
            "pe_template": pe_template,
            "pe1_mgmt_ip": "192.168.122.60",
            "pe2_mgmt_ip": "192.168.122.61",
            "node_count": "3"
        }
        if action_name == "initVelocitySelected":
            response = {"reservationProperties": props}
        else:
            response = {
                "properties": props,
                "ports": [],
                "switchPorts": [],
                "connections": [],
                "reservationProperties": {"eve_lab_path": lab_full_path}
            }

        _debug_log(f"SUCCESS init EFC Use Case 1 {lab_full_path}")
        sys.stdout.write(json.dumps(response))
        sys.exit(0)

    except Exception as exc:
        _debug_log(f"ERROR init {lab_full_path}: {exc}\n{traceback.format_exc()}")
        sys.stderr.write(str(exc))
        sys.exit(1)
    finally:
        client.logout()


def cmd_term_resource(args):
    if os.path.exists("/tmp/vel_active_lab.txt"):
        with open("/tmp/vel_active_lab.txt") as sf:
            lab_full_path = sf.read().strip()
    else:
        lab_full_path = f"/{_resolve_lab_name(args)}.unl"

    eve_url = args.eve_url or os.environ.get("VELOCITY_PARAM_property_eve_url", "http://192.168.122.19/api")
    eve_username = args.eve_username or os.environ.get("VELOCITY_PARAM_property_eve_username", "admin")
    eve_password = args.eve_password or os.environ.get("VELOCITY_PARAM_property_eve_password", "eve")

    client = EveNgClient(eve_url, eve_username, eve_password)
    try:
        client.login()
        client.stop_all_nodes(lab_full_path)
        time.sleep(1)
        client.delete_lab(lab_full_path)
        _debug_log(f"SUCCESS term {lab_full_path}")
        sys.stdout.write(json.dumps({}))
        sys.exit(0)
    except Exception as exc:
        _debug_log(f"ERROR term {lab_full_path}: {exc}\n{traceback.format_exc()}")
        sys.stderr.write(str(exc))
        sys.exit(1)
    finally:
        client.logout()


def main():
    parser = argparse.ArgumentParser(description="Velocity EVE-NG Pro EFC Use Case 1 Driver")
    parser.add_argument("action", nargs="?", default=None)
    parser.add_argument("--eve_url", "-eve_url", default=None)
    parser.add_argument("--eve_username", "-eve_username", default=None)
    parser.add_argument("--eve_password", "-eve_password", default=None)
    parser.add_argument("--node_template", "-node_template", default=None)
    parser.add_argument("--reservation_id", "-reservation_id", default=None)

    parsed_args, _ = parser.parse_known_args()

    env_call = os.environ.get("VELOCITY_PARAM_call_0", "").strip()
    env_action = env_call.split()[0] if env_call else ""
    action = (parsed_args.action or env_action or "initVelocitySelected").strip()

    if action == "getPorts":
        cmd_get_ports(parsed_args)
    elif action == "getProperties":
        cmd_get_properties(parsed_args)
    elif action in ("initOrchestratedResource", "initVelocitySelected"):
        cmd_init_resource(parsed_args, action)
    elif action in ("termOrchestratedResource", "termVelocitySelected"):
        cmd_term_resource(parsed_args)
    else:
        sys.stdout.write(json.dumps({}))
        sys.exit(0)


if __name__ == "__main__":
    main()
