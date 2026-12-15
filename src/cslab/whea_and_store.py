"""Read-only Windows WHEA/Kernel-Power scanner + crash-safe atomic JSON session persistence."""

from __future__ import annotations

import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .telemetry import now_iso

EVENT_NS = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}


@dataclass
class StabilityEvent:
    time_created: str
    provider: str
    event_id: int
    apic_id: Optional[int] = None
    physical_core: Optional[int] = None
    summary: str = ""


def parse_windows_stability_xml(xml_blob: str, smt: int = 2) -> List[StabilityEvent]:
    xml_blob = xml_blob.strip()
    if not xml_blob:
        return []
    try:
        root = ET.fromstring(f"<Events>{xml_blob}</Events>")
    except ET.ParseError:
        return []

    out: List[StabilityEvent] = []
    for ev in root.findall("e:Event", EVENT_NS):
        sys_el = ev.find("e:System", EVENT_NS)
        if sys_el is None:
            continue
        prov_el = sys_el.find("e:Provider", EVENT_NS)
        eid_el = sys_el.find("e:EventID", EVENT_NS)
        time_el = sys_el.find("e:TimeCreated", EVENT_NS)
        provider = prov_el.attrib.get("Name", "") if prov_el is not None else ""
        try:
            eid = int(eid_el.text.strip()) if (eid_el is not None and eid_el.text) else -1
        except ValueError:
            eid = -1
        t_str = time_el.attrib.get("SystemTime", "") if time_el is not None else ""

        dmap: Dict[str, str] = {}
        ed_el = ev.find("e:EventData", EVENT_NS)
        if ed_el is not None:
            for d in ed_el.findall("e:Data", EVENT_NS):
                name = d.attrib.get("Name", "")
                if name:
                    dmap[name] = (d.text or "").strip()

        apic: Optional[int] = None
        if dmap.get("ApicId"):
            try:
                apic = int(dmap["ApicId"], 0)
            except ValueError:
                apic = None
        pcore = (apic // max(1, smt)) if apic is not None else None

        if provider == "Microsoft-Windows-Kernel-Power" and eid == 41:
            summary = f"异常断电/硬重启 (Kernel-Power 41, Bugcheck={dmap.get('BugcheckCode', '0')})"
        elif provider == "Microsoft-Windows-WHEA-Logger":
            core_s = f"Core {pcore} (APIC {apic})" if pcore is not None else "未知核心"
            summary = f"WHEA {eid} 硬件错误 - {core_s}"
        else:
            summary = f"{provider} EventID={eid}"

        out.append(
            StabilityEvent(
                time_created=t_str,
                provider=provider,
                event_id=eid,
                apic_id=apic,
                physical_core=pcore,
                summary=summary,
            )
        )
    return out


def query_recent_stability_events(hours_back: int = 168, max_events: int = 20) -> List[StabilityEvent]:
    """Read-only query against Windows System Event Log using built-in `wevtutil`."""
    ms = max(1, int(hours_back * 3600 * 1000))
    xpath = (
        f"*[System["
        f"((Provider[@Name='Microsoft-Windows-WHEA-Logger'] and (EventID=18 or EventID=19)) "
        f"or (Provider[@Name='Microsoft-Windows-Kernel-Power'] and EventID=41)) "
        f"and TimeCreated[timediff(@SystemTime) <= {ms}]"
        f"]]"
    )
    cmd = ["wevtutil", "qe", "System", f"/q:{xpath}", f"/c:{max_events}", "/rd:true", "/f:xml"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False)
    except Exception:
        return []
    if p.returncode != 0 or not p.stdout.strip():
        return []
    cleaned = re.sub(r"<\?xml[^>]*\?>", "", p.stdout)
    return parse_windows_stability_xml(cleaned)


@dataclass
class GridCellStat:
    seconds: float = 0.0
    stretch_hits: int = 0
    error_hits: int = 0
    last_vid: float = 0.0
    error_note: str = ""


@dataclass
class CoverageSession:
    running: bool = False
    last_active_key: Optional[str] = None    # "temp_bin:mult_bin"，用于重启后自动标红崩溃前那一格
    cells: Dict[str, GridCellStat] = field(default_factory=dict)
    crash_recoveries: int = 0
    updated_at: str = ""


class AtomicSessionStore:
    """Crash-safe atomic persistence (`tmp -> flush + fsync -> os.replace`). Zero SQLite, zero registry."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "coverage_session.json"

    def save(self, session: CoverageSession) -> None:
        session.updated_at = now_iso()
        payload = {
            "running": session.running,
            "last_active_key": session.last_active_key,
            "crash_recoveries": session.crash_recoveries,
            "updated_at": session.updated_at,
            "cells": {k: asdict(v) for k, v in session.cells.items()},
        }
        tmp = self.data_dir / "coverage_session.json.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def load(self) -> CoverageSession:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return CoverageSession()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return CoverageSession()
        cells = {k: GridCellStat(**v) for k, v in raw.get("cells", {}).items()}
        return CoverageSession(
            running=bool(raw.get("running", False)),
            last_active_key=raw.get("last_active_key"),
            cells=cells,
            crash_recoveries=int(raw.get("crash_recoveries", 0)),
            updated_at=str(raw.get("updated_at", "")),
        )

    def detect_and_mark_unclean_crash(self, session: CoverageSession) -> Optional[str]:
        """If previous run ended abnormally while `running=True`, mark last active cell RED."""
        if not session.running or not session.last_active_key:
            return None
        key = session.last_active_key
        cell = session.cells.setdefault(key, GridCellStat())
        cell.error_hits += 1
        cell.error_note = "上次监控异常中断（疑似欠压硬重启 Kernel-Power 41）"
        session.crash_recoveries += 1
        session.running = False
        self.save(session)
        return key
