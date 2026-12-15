"""Low-latency, non-blocking Curve Shaper SMU bridge powered by local `ZenStates-Core.dll`.

Architecture:
- Spawns ONE persistent hidden PowerShell worker that loads `ZenStates-Core.dll` ONCE into memory.
- Subsequent `read_cs` / `apply_cs` commands communicate over stdin/stdout JSON lines in ~20-50ms
  instead of spawning a new PowerShell process every click (which froze the UI for 2.5s).
- Hard-clamps all margins to [-30, +30]. Volatile SMU only — reboots cleanly to BIOS defaults.
"""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

MAX_SAFE_ABS_MARGIN = 30


def _to_sbyte(byte_val: int) -> int:
    b = byte_val & 0xFF
    return b - 256 if b >= 128 else b


def decode_cs_words(raw_words: List[int]) -> Dict[str, List[int]]:
    """Decode GetAllCurveShaperMargins() uint32 array into {'LOW': [5], 'MED': [5], 'HIGH': [5]}."""
    lows, meds, highs = [], [], []
    for tier in range(5):
        w = int(raw_words[tier]) if tier < len(raw_words) else 0
        highs.append(_to_sbyte((w >> 24) & 0xFF))
        meds.append(_to_sbyte((w >> 16) & 0xFF))
        lows.append(_to_sbyte((w >> 8) & 0xFF))
    return {"LOW": lows, "MED": meds, "HIGH": highs}


def clamp_margin(val: int) -> int:
    return max(-MAX_SAFE_ABS_MARGIN, min(MAX_SAFE_ABS_MARGIN, int(val)))


@dataclass
class SmuReadResult:
    ok: bool
    message: str
    cpu_name: str = ""
    smu_type: str = ""
    fmax_mhz: int = 0
    cs_matrix: Optional[Dict[str, List[int]]] = None
    cs_readable: bool = True


class ZenStatesSmuBridge:
    """Thread-safe persistent SMU worker wrapper (Curve Shaper & FMax only)."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root)
        self.dll_path = self._find_dll()
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._orig_fmax_mhz: Optional[int] = None

    def _find_dll(self) -> Optional[Path]:
        for cand in sorted(self.project_root.glob("SMUDebugTool*/ZenStates-Core.dll"), reverse=True):
            if cand.is_file():
                return cand
        direct = self.project_root / "ZenStates-Core.dll"
        return direct if direct.is_file() else None

    @property
    def is_available(self) -> bool:
        return self.dll_path is not None and self.dll_path.is_file()

    def _ensure_worker(self) -> Tuple[bool, str]:
        if not self.is_available:
            return False, "未在项目目录找到 SMUDebugTool*/ZenStates-Core.dll"
        if self._proc is not None and self._proc.poll() is None:
            return True, "ok"

        dll_str = str(self.dll_path).replace("'", "''")
        ps_loop = (
            "$ErrorActionPreference = 'Stop'; "
            "try { "
            f"  $bytes = [System.IO.File]::ReadAllBytes('{dll_str}'); "
            "  [void][System.Reflection.Assembly]::Load($bytes); "
            "  $opt = New-Object ZenStates.Core.CoreOptions; "
            "  $cpu = New-Object ZenStates.Core.Cpu($opt); "
            "  [Console]::Out.WriteLine((@{ready=$true; cpu=$cpu.info.cpuName; smu=$cpu.smu.SMU_TYPE.ToString(); fmax=[int]$cpu.GetFMax()} | ConvertTo-Json -Compress)); "
            "  [Console]::Out.Flush(); "
            "} catch { "
            "  [Console]::Out.WriteLine((@{ready=$false; err=$_.Exception.Message} | ConvertTo-Json -Compress)); "
            "  [Console]::Out.Flush(); exit 1; "
            "} "
            "try { "
            "  while (($line = [Console]::In.ReadLine()) -ne $null) { "
            "    if ($line -eq 'QUIT') { break } "
            "    try { "
            "      $req = $line | ConvertFrom-Json; "
            "      if ($req.cmd -eq 'read') { "
            "        $csOk = $false; $csSt = 'UNSUPPORTED'; $arr = @(); "
            "        try { "
            "          $tCmd = $cpu.GetType().Assembly.GetType('ZenStates.Core.Hardware.Smu.Commands.GetAllCurveShaperMargins'); "
            "          if ($tCmd -ne $null) { "
            "            $ctor = $tCmd.GetConstructors([Reflection.BindingFlags]'Public,NonPublic,Instance')[0]; "
            "            $cmdObj = $ctor.Invoke(@($cpu.smu)); "
            "            $rObj = $cmdObj.Execute(); "
            "            $csOk = [bool]$rObj.Success; $csSt = \"$($rObj.status)\"; "
            "            if ($csOk) { foreach ($x in $rObj.args) { $arr += [uint32]$x } } "
            "          } "
            "        } catch { $csOk = $false; $csSt = $_.Exception.Message } "
            "        $resp = @{ok=$true; cpu=$cpu.info.cpuName; smu=$cpu.smu.SMU_TYPE.ToString(); fmax=[int]$cpu.GetFMax(); cs_readable=$csOk; cs_status=$csSt; words=$arr}; "
            "      } elseif ($req.cmd -eq 'apply') { "
            "        $sts = @(); "
            "        for ($t=0; $t -lt 5; $t++) { "
            "          $st = $cpu.SetCurveShaperMargin([int]$req.high[$t], [int]$req.med[$t], [int]$req.low[$t], $t); "
            "          $sts += \"$st\"; "
            "        } "
            "        $resp = @{ok=$true; statuses=$sts}; "
            "      } elseif ($req.cmd -eq 'set_fmax') { "
            "        $okf = $cpu.SetFMax([uint32]$req.freq); "
            "        $cur = [int]$cpu.GetFMax(); "
            "        $resp = @{ok=[bool]$okf; fmax=$cur}; "
            "      } elseif ($req.cmd -eq 'get_fmax') { "
            "        $resp = @{ok=$true; fmax=[int]$cpu.GetFMax()}; "
            "      } else { $resp = @{ok=$false; err='unknown cmd'}; } "
            "    } catch { $resp = @{ok=$false; err=$_.Exception.Message}; } "
            "    [Console]::Out.WriteLine(($resp | ConvertTo-Json -Compress)); "
            "    [Console]::Out.Flush(); "
            "  } "
            "} finally { $cpu.Dispose() }"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_loop],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            assert self._proc.stdout is not None
            ready_line = self._proc.stdout.readline().strip()
            if not ready_line:
                err_txt = (self._proc.stderr.read() if self._proc.stderr else "").strip()
                self.close()
                return False, f"SMU 后台进程初始化失败：{err_txt or '无响应'}"
            info = json.loads(ready_line)
            if not info.get("ready"):
                self.close()
                return False, f"SMU 初始化失败（请确认已装 PawnIO 或以管理员运行）：{info.get('err')}"
            return True, "ok"
        except Exception as exc:
            self.close()
            return False, f"启动 SMU 后台失败: {exc}"

    def _request(self, payload: dict) -> Tuple[bool, dict, str]:
        with self._lock:
            ok, msg = self._ensure_worker()
            if not ok or self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
                return False, {}, msg
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline().strip()
                if not line:
                    self.close()
                    return False, {}, "SMU 后台连接已断开"
                data = json.loads(line)
                if not data.get("ok"):
                    return False, data, str(data.get("err", "SMU 返回错误"))
                return True, data, "ok"
            except Exception as exc:
                self.close()
                return False, {}, f"SMU 通信异常: {exc}"

    def read_cs(self) -> SmuReadResult:
        ok, data, msg = self._request({"cmd": "read"})
        if not ok:
            return SmuReadResult(False, msg)
        cs_readable = bool(data.get("cs_readable", False))
        cs_status = str(data.get("cs_status", ""))
        mat = decode_cs_words(data.get("words", [])) if cs_readable else None
        note = (
            f"SMU 已直连 ({data.get('smu')}, FMax {data.get('fmax')} MHz)"
            if cs_readable
            else f"SMU 已直连 ({data.get('smu')}, FMax {data.get('fmax')} MHz · 固件不支持 CS 回读: {cs_status})"
        )
        return SmuReadResult(
            ok=True,
            message=note,
            cpu_name=str(data.get("cpu", "")),
            smu_type=str(data.get("smu", "")),
            fmax_mhz=int(data.get("fmax", 0)),
            cs_matrix=mat,
            cs_readable=cs_readable,
        )

    def apply_cs(self, cs_matrix: Dict[str, List[int]]) -> Tuple[bool, str]:
        payload = {
            "cmd": "apply",
            "high": [clamp_margin(cs_matrix["HIGH"][t]) for t in range(5)],
            "med": [clamp_margin(cs_matrix["MED"][t]) for t in range(5)],
            "low": [clamp_margin(cs_matrix["LOW"][t]) for t in range(5)],
        }
        ok, data, msg = self._request(payload)
        if not ok:
            return False, f"下发 CS 失败：{msg}"
        sts = data.get("statuses", [])
        bad = [f"Tier{i}={s}" for i, s in enumerate(sts) if str(s).upper() != "OK"]
        if bad:
            return False, f"部分频段 SMU 返回异常：{', '.join(bad)}"
        return True, "15 格 Curve Shaper 已实时生效（临时生效，重启自动还原 BIOS 默认）"

    def get_fmax(self) -> Tuple[bool, int, str]:
        ok, data, msg = self._request({"cmd": "get_fmax"})
        if not ok:
            return False, 0, msg
        fmax = int(data.get("fmax", 0))
        if self._orig_fmax_mhz is None and fmax > 0:
            self._orig_fmax_mhz = fmax
        return True, fmax, "ok"

    def set_fmax(self, freq_mhz: int) -> Tuple[bool, int, str]:
        """Temporarily cap PBO FMax via SMU (safe PBO Boost Limit, never enters OC mode)."""
        if self._orig_fmax_mhz is None:
            self.get_fmax()
        safe_freq = max(3000, min(6500, int(freq_mhz)))
        ok, data, msg = self._request({"cmd": "set_fmax", "freq": safe_freq})
        if not ok:
            return False, 0, msg
        return True, int(data.get("fmax", safe_freq)), "ok"

    def restore_fmax(self) -> None:
        if self._orig_fmax_mhz is not None and self._proc is not None and self._proc.poll() is None:
            try:
                self._request({"cmd": "set_fmax", "freq": self._orig_fmax_mhz})
            except Exception:
                pass

    def close(self) -> None:
        self.restore_fmax()
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
                proc.stdin.close()
                proc.wait(timeout=1.0)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
