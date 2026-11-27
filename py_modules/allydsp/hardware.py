"""Read-only probes: codec, DMI, PipeWire graph, TAS2781 controls, LV2 plugins."""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

from . import devices, paths
from .constants import CALF_SATURATOR_URI, INPUT_NODE, LSP_URIS
from .util import run, which

REALTEK = "10ec"


def parse_codec_header(head: str) -> Optional[Dict[str, str]]:
    codec = re.search(r"^Codec:\s*(.+)$", head, re.M)
    vendor = re.search(r"^Vendor Id:\s*0x([0-9a-fA-F]{8})", head, re.M)
    subsys = re.search(r"^Subsystem Id:\s*0x([0-9a-fA-F]{8})", head, re.M)
    if not (codec and vendor and subsys):
        return None
    return {"codec": codec.group(1).strip(), "vendor_id": vendor.group(1).lower(), "ssid": subsys.group(1).lower()}


def _codec_files() -> List[str]:
    out: List[str] = []
    base = "/proc/asound"
    try:
        cards = [c for c in os.listdir(base) if re.fullmatch(r"card\d+", c)]
    except OSError:
        return out
    for c in sorted(cards, key=lambda x: int(x[4:])):
        d = os.path.join(base, c)
        try:
            out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.startswith("codec#")]
        except OSError:
            continue
    return out


def codec_info() -> Optional[Dict[str, Any]]:
    """Return the Realtek HDA codec (vendor 0x10ec) with its subsystem id."""
    for path in _codec_files():
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(4096)
        except OSError:
            continue
        parsed = parse_codec_header(head)
        if not parsed or not parsed["vendor_id"].startswith(REALTEK):
            continue
        vid = parsed["vendor_id"]
        codec_name = parsed["codec"]
        card_dir = os.path.dirname(path)
        card = int(re.search(r"card(\d+)", card_dir).group(1))
        try:
            with open(os.path.join(card_dir, "id"), "r", encoding="utf-8") as f:
                card_id = f.read().strip()
        except OSError:
            card_id = str(card)
        ssid = devices.normalize_ssid(parsed["ssid"])
        dev = devices.lookup(ssid)
        return {
            "card": card,
            "card_id": card_id,
            "codec": codec_name,
            "vendor_id": vid,
            "dev": vid[4:],
            "ssid": ssid,
            "supported": dev is not None,
            "model": dev.get("name") if dev else None,
        }
    return None


def dmi() -> Dict[str, str]:
    out = {}
    for key in ("sys_vendor", "product_name", "board_name", "bios_version"):
        try:
            with open(f"/sys/devices/virtual/dmi/id/{key}", "r", encoding="utf-8") as f:
                out[key] = f.read().strip()
        except OSError:
            out[key] = ""
    return out


def kernel() -> str:
    try:
        return os.uname().release
    except Exception:
        return ""


def pw_dump() -> List[Dict[str, Any]]:
    r = run(["pw-dump"], timeout=15)
    if not r.ok:
        return []
    try:
        data = json.loads(r.out)
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def _props(obj: Dict[str, Any]) -> Dict[str, Any]:
    return obj.get("info", {}).get("props", {}) or {}


def find_speaker_sink(dump: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Internal analog sink shared by speakers and the 3.5 mm jack."""
    for obj in dump:
        p = _props(obj)
        name = str(p.get("node.name", ""))
        if p.get("media.class") == "Audio/Sink" and name.startswith("alsa_output.pci-") \
                and name.endswith("analog-stereo"):
            return {"id": obj.get("id"), "name": name, "description": p.get("node.description", ""),
                    "card_name": p.get("alsa.card_name", "")}
    return None


def output_route(dump: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Active output route of the internal analog card: speaker or headphones."""
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Device":
            continue
        p = _props(obj)
        if p.get("device.api") != "alsa" or not str(p.get("device.name", "")).startswith("alsa_card.pci-"):
            continue
        params = obj.get("info", {}).get("params", {}) or {}
        enum_names = [r.get("name", "") for r in params.get("EnumRoute", []) or []]
        if not any("analog-output" in n for n in enum_names):
            continue
        for r in params.get("Route", []) or []:
            if r.get("direction") == "Output":
                return {"name": r.get("name", ""), "description": r.get("description", ""),
                        "available": r.get("available", "unknown"), "device": p.get("device.name", "")}
    return None


def headphones_active(route: Optional[Dict[str, Any]]) -> bool:
    return bool(route) and "headphone" in str(route.get("name", "")).lower()


def filter_node_present(dump: List[Dict[str, Any]], node_name: str = INPUT_NODE) -> bool:
    return any(_props(o).get("node.name") == node_name for o in dump)


def filter_links(dump: List[Dict[str, Any]]) -> Dict[str, int]:
    """Link counts on the chain's input and output nodes."""
    ids = {o.get("id"): _props(o).get("node.name") for o in dump if _props(o).get("node.name", "").startswith("effect_")}
    counts = {"input": 0, "output": 0}
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Link":
            continue
        info = obj.get("info", {})
        if ids.get(info.get("input-node-id")) == INPUT_NODE:
            counts["input"] += 1
        if ids.get(info.get("output-node-id")) == INPUT_NODE.replace("effect_input", "effect_output"):
            counts["output"] += 1
    return counts


def tas_controls(card: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {"bound": False, "controls": {}}
    r = run(["amixer", "-c", str(card), "controls"], timeout=10)
    if not r.ok:
        return out
    names = re.findall(r"name='(Speaker [^']+)'", r.out)
    out["bound"] = any(n in ("Speaker Program Id", "Speaker Config Id") for n in names)
    for n in ("Speaker Program Id", "Speaker Config Id", "Speaker Profile Id", "Speaker Analog Gain",
              "Speaker Force Firmware Load"):
        if n in names:
            c = run(["amixer", "-c", str(card), "cget", f"iface=CARD,name={n}"], timeout=10)
            m = re.search(r": values=([^\n]+)", c.out)
            out["controls"][n] = m.group(1).strip() if m else "?"
    return out


I2C_DEVICES = "/sys/bus/i2c/devices"


def i2c_amps(driver: str, base: str = I2C_DEVICES) -> List[Dict[str, Any]]:
    """I2C amplifier clients for an HDA component driver, with whether a driver is bound to each."""
    try:
        names = sorted(n for n in os.listdir(base) if driver in n)
    except OSError:
        return []
    return [{"name": n, "bound": os.path.exists(os.path.join(base, n, "driver"))} for n in names]


def amp_status(codec: Optional[Dict[str, Any]], base: str = I2C_DEVICES) -> Dict[str, Any]:
    """Amplifier family for the codec's device and, for CS35L41, whether its amps are bound."""
    kind = devices.amp_type(codec.get("ssid")) if codec else devices.DEFAULT_AMP
    if kind != "cs35l41":
        return {"type": kind}
    amps = i2c_amps("cs35l41-hda", base)
    return {"type": kind, "devices": amps, "bound": bool(amps) and all(a["bound"] for a in amps)}


LV2LS_NOT_FOUND = 127


def _manifest_uris(lv2_dir: str) -> Dict[str, Any]:
    """Plugin URIs listed in the bundled LSP manifest, and whether its binary (.so) is present.
    Used when lv2ls is unavailable; PipeWire loads LV2 through the lilv library, not that tool."""
    bundle = os.path.join(lv2_dir, "lsp-plugins.lv2")
    try:
        with open(os.path.join(bundle, "manifest.ttl"), "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        has_binary = any(n.endswith(".so") for n in os.listdir(bundle))
    except OSError:
        return {"uris": set(), "has_binary": False}
    return {"uris": set(re.findall(r"<(http[^>\s]+)>", text)), "has_binary": has_binary}


def lv2_check(lv2_dir: str = paths.LV2_DIR) -> Dict[str, Any]:
    env_extra = {"LV2_PATH": f"{lv2_dir}:/usr/lib/lv2"}
    r = run(["lv2ls"], timeout=30, env=_with(env_extra))
    bundle_present = os.path.isdir(os.path.join(lv2_dir, "lsp-plugins.lv2"))
    if r.rc == LV2LS_NOT_FOUND:
        found = _manifest_uris(lv2_dir)
        missing = [u for u in LSP_URIS if u not in found["uris"]]
        return {"ok": not missing and found["has_binary"], "missing": missing, "lv2ls_rc": r.rc,
                "lv2_dir": lv2_dir, "bundle_present": bundle_present, "calf": False, "method": "manifest"}
    present = set(r.out.split()) if r.ok else set()
    missing = [u for u in LSP_URIS if u not in present]
    return {"ok": not missing and r.ok, "missing": missing, "lv2ls_rc": r.rc, "lv2_dir": lv2_dir,
            "bundle_present": bundle_present, "calf": CALF_SATURATOR_URI in present, "method": "lv2ls"}


def _with(extra: Dict[str, str]) -> Dict[str, str]:
    from .util import user_env
    return user_env(extra)


def tools() -> Dict[str, Optional[str]]:
    return {t: which(t) for t in ("pw-dump", "pw-cli", "wpctl", "systemctl", "journalctl", "7z", "curl",
                                  "lv2ls", "lv2info", "amixer", "pipewire")}


def summary() -> Dict[str, Any]:
    dump = pw_dump()
    codec = codec_info()
    sink = find_speaker_sink(dump)
    route = output_route(dump)
    return {
        "codec": codec,
        "dmi": dmi(),
        "kernel": kernel(),
        "sink": sink,
        "route": route,
        "headphones": headphones_active(route),
        "filter_present": filter_node_present(dump),
        "tools": tools(),
        "system_python": paths.SYSTEM_PYTHON if os.path.exists(paths.SYSTEM_PYTHON) else None,
    }
