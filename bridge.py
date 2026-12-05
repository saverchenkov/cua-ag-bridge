#!/usr/bin/env python3
"""cua-ag-bridge: Thin stdio MCP proxy over cua-driver optimized for Google Antigravity on Windows.

Key features:
1. Transparently proxies all cua-driver MCP tools/resources over a single shared cua-driver process
   (preserving 100% shared snapshot_id / element_token / capture_id / zoom / session state).
2. Automatically flattens MCP structuredContent into compact plain text so Antigravity never drops
   elements[].screenshot_frame, capture_id, window_bounds, cursor state, or escalation hints.
3. Adds 3 Antigravity-optimized super-tools:
   - inspect_window_hybrid: UIA elements + built-in Windows WinRT OCR merged into one <9 KB inline text table.
   - peek_region: Window-local crop with coordinate ticks encoded to <=9.6 KB JPEG (guaranteed 1-turn inline part_0).
   - foreground_tx: Atomic bring_to_front + foreground run_steps + optional WS_POPUP desktop_crop peek.
"""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OCR_WORKER_PS1 = os.path.join(SCRIPT_DIR, "ocr_worker.ps1")


def resolve_cua_driver_exe() -> str:
    """Resolve cua-driver.exe from CUA_DRIVER_EXE env, PATH, or standard LocalAppData install dirs."""
    env_path = os.environ.get("CUA_DRIVER_EXE", "").strip()
    if env_path:
        return env_path
    found = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local_app, "Programs", "Cua", "cua-driver", "bin", "cua-driver.exe"),
        os.path.join(local_app, "Programs", "trycua", "cua-driver-rs", "bin", "cua-driver.exe"),
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    raise FileNotFoundError(
        "cua-driver.exe not found. Install cua-driver or set CUA_DRIVER_EXE to its full path."
    )


DEFAULT_CUA_ARGS = os.environ.get(
    "CUA_DRIVER_ARGS", "mcp --cursor-reduced-motion on"
).split()
FAST_CURSOR_DEFAULT = os.environ.get("CUA_BRIDGE_FAST_CURSOR", "1") != "0"
INLINE_TEXT_BUDGET = 9000  # Safely under Antigravity's ~10,000-byte MCP inline cap
INLINE_IMAGE_BUDGET = 9600  # Safely under Antigravity's ~10,000-byte MCP image inline cap


def log(msg: str) -> None:
    sys.stderr.write(f"[cua-ag-bridge] {msg}\n")
    sys.stderr.flush()


class WinRTOcrClient:
    """Lazily-started resident Windows PowerShell 5.1 WinRT OCR worker."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                OCR_WORKER_PS1,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert self._proc.stdout is not None
        ready_line = self._proc.stdout.readline()
        if not ready_line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"WinRT OCR worker failed to start: {err.strip()}")
        info = json.loads(ready_line)
        if not info.get("ready"):
            raise RuntimeError(f"WinRT OCR worker init error: {info}")

    def recognize(self, image_path: str) -> Dict[str, Any]:
        with self._lock:
            self._ensure_started()
            assert self._proc is not None and self._proc.stdin and self._proc.stdout
            self._proc.stdin.write(json.dumps({"path": image_path}) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
            if not line:
                self._proc = None
                return {"ok": False, "error": "OCR worker closed unexpectedly", "lines": []}
            return json.loads(line)

    def close(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.close()
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None


class UpstreamCuaClient:
    """Manages the child cua-driver MCP stdio process with synchronous RPC helpers."""

    def __init__(self, exe: str, args: List[str]) -> None:
        env = os.environ.copy()
        env.setdefault("CUA_DRIVER_FAST_PATH", "on")
        self._proc = subprocess.Popen(
            [exe] + args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[str, Tuple[threading.Event, List[Dict[str, Any]]]] = {}
        self._next_internal_id = 1
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def _read_loop(self) -> None:
        assert self._proc.stdout is not None
        for raw in self._proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception as exc:
                log(f"Malformed upstream JSON: {exc}")
                continue
            msg_id = msg.get("id")
            if msg_id is not None:
                key = json.dumps(msg_id, sort_keys=True)
                with self._pending_lock:
                    entry = self._pending.pop(key, None)
                if entry is not None:
                    ev, box = entry
                    box.append(msg)
                    ev.set()
                    continue
            # Forward server-initiated notifications/requests straight to Antigravity
            write_stdout(msg)

    def send_raw(self, msg: Dict[str, Any]) -> None:
        data = json.dumps(msg, separators=(",", ":")) + "\n"
        with self._write_lock:
            assert self._proc.stdin is not None
            self._proc.stdin.write(data)
            self._proc.stdin.flush()

    def request(self, msg: Dict[str, Any], timeout: float = 125.0) -> Dict[str, Any]:
        msg_id = msg.get("id")
        if msg_id is None:
            self.send_raw(msg)
            return {}
        key = json.dumps(msg_id, sort_keys=True)
        ev = threading.Event()
        box: List[Dict[str, Any]] = []
        with self._pending_lock:
            self._pending[key] = (ev, box)
        self.send_raw(msg)
        if not ev.wait(timeout):
            with self._pending_lock:
                self._pending.pop(key, None)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32000, "message": "Upstream cua-driver request timed out"},
            }
        return box[0]

    def call_tool(self, name: str, arguments: Dict[str, Any], timeout: float = 125.0) -> Dict[str, Any]:
        with self._pending_lock:
            iid = f"bridge-{self._next_internal_id}"
            self._next_internal_id += 1
        resp = self.request(
            {
                "jsonrpc": "2.0",
                "id": iid,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            timeout=timeout,
        )
        if "error" in resp:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Upstream RPC error: {resp['error']}"}],
            }
        return resp.get("result", {})

    def close(self) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            self._proc.wait(timeout=3)
        except Exception:
            try:
                self._proc.terminate()
            except Exception:
                pass


_stdout_lock = threading.Lock()


def write_stdout(msg: Dict[str, Any]) -> None:
    data = json.dumps(msg, separators=(",", ":")) + "\n"
    with _stdout_lock:
        sys.stdout.write(data)
        sys.stdout.flush()


def encode_sub10k_jpeg(
    im: Image.Image, max_bytes: int = INLINE_IMAGE_BUDGET
) -> Tuple[bytes, Tuple[int, int], int]:
    """Encode PIL Image as JPEG strictly <= max_bytes via quality search + gentle resize fallback."""
    rgb = im.convert("RGB")
    w, h = rgb.size
    for scale in (1.0, 0.85, 0.72, 0.60, 0.48, 0.36):
        cur = rgb if scale == 1.0 else rgb.resize(
            (max(32, int(w * scale)), max(32, int(h * scale))), Image.LANCZOS
        )
        for q in (84, 72, 60, 48, 36, 26):
            buf = io.BytesIO()
            cur.save(buf, format="JPEG", quality=q, optimize=True)
            raw = buf.getvalue()
            if len(raw) <= max_bytes:
                return raw, cur.size, q
    # Final guaranteed small fallback
    cur = rgb.resize((max(32, w // 3), max(32, h // 3)), Image.LANCZOS)
    buf = io.BytesIO()
    cur.save(buf, format="JPEG", quality=22)
    return buf.getvalue(), cur.size, 22


def draw_coord_grid(
    crop_im: Image.Image, x1: int, y1: int, x2: int, y2: int
) -> Image.Image:
    """Draw subtle window-local coordinate ticks along top/left edges for accurate click targeting."""
    im = crop_im.convert("RGB").copy()
    draw = ImageDraw.Draw(im)
    cw, ch = im.size
    step = 50 if max(cw, ch) <= 400 else 100

    first_x = ((x1 + step - 1) // step) * step
    for wx in range(first_x, x2, step):
        lx = wx - x1
        if 4 <= lx < cw - 12:
            draw.line([(lx, 0), (lx, 6)], fill=(255, 60, 60), width=1)
            draw.rectangle([(lx + 1, 1), (min(cw - 1, lx + 27), 11)], fill=(0, 0, 0))
            draw.text((lx + 2, 1), str(wx), fill=(255, 255, 100))

    first_y = ((y1 + step - 1) // step) * step
    for wy in range(first_y, y2, step):
        ly = wy - y1
        if 14 <= ly < ch - 8:
            draw.line([(0, ly), (6, ly)], fill=(255, 60, 60), width=1)
            draw.rectangle([(1, ly + 1), (28, min(ch - 1, ly + 11))], fill=(0, 0, 0))
            draw.text((2, ly + 1), str(wy), fill=(255, 255, 100))

    return im


def format_elements_compact(sc: Dict[str, Any], max_chars: int = INLINE_TEXT_BUDGET) -> str:
    """Render cua-driver structuredContent.elements into compact inline plain text with (cx,cy)."""
    sid = sc.get("snapshot_id", "?")
    cid = sc.get("capture_id", "")
    rev = sc.get("ui_tree_revision", "")
    wb = sc.get("window_bounds") or {}
    sw, sh = sc.get("screenshot_width"), sc.get("screenshot_height")
    elems = sc.get("elements") or []
    obs = sc.get("observations") or []

    header = (
        f"window_id={sc.get('window_id')} pid={sc.get('pid')} snapshot_id={sid} "
        f"ui_tree_revision={rev} elements={len(elems)}"
    )
    if cid:
        header += f" capture_id={cid}"
    if sw and sh:
        header += f" shot={sw}x{sh}"
    if wb:
        header += f" bounds={wb.get('x')},{wb.get('y')},{wb.get('width')},{wb.get('height')}"

    lines = [header]
    if sc.get("truncated"):
        lines.append(f"TRUNCATED: {sc.get('truncation_reason') or 'max_elements reached'}")

    for e in elems:
        idx = e.get("element_index")
        role = e.get("role", "")
        lbl = (e.get("label") or "").replace("\n", " ").strip()
        val = e.get("value")
        sf = e.get("screenshot_frame") or {}
        if sf and sf.get("w", 0) > 0 and sf.get("h", 0) > 0:
            cx = int(round(sf["x"] + sf["w"] / 2.0))
            cy = int(round(sf["y"] + sf["h"] / 2.0))
            loc = f" @({cx},{cy})[{int(sf['x'])},{int(sf['y'])},{int(sf['w'])}x{int(sf['h'])}]"
        else:
            loc = ""
        parts = [f"[{idx}] {role}"]
        if lbl:
            parts.append(f'"{lbl[:48]}"')
        if val not in (None, "", lbl):
            parts.append(f'val="{str(val)[:36]}"')
        acts = e.get("actions") or []
        if acts:
            parts.append(f"act={','.join(acts[:3])}")
        row = " ".join(parts) + loc
        if sum(len(x) + 1 for x in lines) + len(row) > max_chars - 120:
            lines.append(f"... ({len(elems) - len(lines) + 1} more elements omitted to stay <9KB inline)")
            break
        lines.append(row)

    if obs and sum(len(x) + 1 for x in lines) < max_chars - 300:
        lines.append("-- observations --")
        for o in obs:
            txt = (o.get("value") or o.get("label") or "").replace("\n", " ").strip()
            if not txt:
                continue
            row = f'  {o.get("role","Text")}: "{txt[:60]}"'
            if sum(len(x) + 1 for x in lines) + len(row) > max_chars - 80:
                break
            lines.append(row)

    return "\n".join(lines)


def flatten_structured_content(
    tool_name: str, args: Dict[str, Any], result: Dict[str, Any]
) -> Dict[str, Any]:
    """Surface MCP structuredContent fields in plain text content[] so Antigravity never loses them."""
    sc = result.get("structuredContent")
    if not isinstance(sc, dict) or not sc:
        return result

    content = list(result.get("content") or [])
    existing_text = "\n".join(
        c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"
    )

    if tool_name == "get_window_state":
        # Replace "(tree is in structuredContent.elements...)" placeholder with compact coordinates table
        if (
            args.get("tree_format") == "elements"
            or "structuredContent.elements" in existing_text
        ) and isinstance(sc.get("elements"), list):
            rendered = format_elements_compact(sc)
            new_content = [
                c for c in content if not (isinstance(c, dict) and c.get("type") == "text")
            ]
            new_content.insert(0, {"type": "text", "text": rendered})
            out = dict(result)
            out["content"] = new_content
            return out

        # Otherwise append compact metadata line with capture_id + dims + bounds
        meta_parts = []
        if sc.get("capture_id") and "capture_id=" not in existing_text:
            meta_parts.append(f"capture_id={sc['capture_id']}")
        if sc.get("screenshot_width") and sc.get("screenshot_height"):
            meta_parts.append(f"shot={sc['screenshot_width']}x{sc['screenshot_height']}")
        wb = sc.get("window_bounds")
        if isinstance(wb, dict):
            meta_parts.append(
                f"bounds={wb.get('x')},{wb.get('y')},{wb.get('width')},{wb.get('height')}"
            )
        if meta_parts:
            meta_line = "[bridge] " + " ".join(meta_parts)
            content.append({"type": "text", "text": meta_line})
            out = dict(result)
            out["content"] = content
            return out
        return result

    # For tools whose text omits structured fields (e.g. get_agent_cursor_state, get_session, actions)
    if tool_name in ("get_agent_cursor_state", "get_session", "get_desktop_state", "bring_to_front"):
        compact = json.dumps(
            {k: v for k, v in sc.items() if k not in ("elements", "tree_markdown", "text")},
            separators=(",", ":"),
        )
        if len(compact) > 2000:
            compact = compact[:2000] + "..."
        content.append({"type": "text", "text": f"[structured] {compact}"})
        out = dict(result)
        out["content"] = content
        return out

    # For action results / errors, surface route/effect/escalation/next_call if not already present
    useful_keys = ("code", "route", "effect", "escalation", "next_call", "target_class", "event_kind")
    picked = {k: sc[k] for k in useful_keys if k in sc and sc[k] is not None}
    if picked:
        snippet = json.dumps(picked, separators=(",", ":"))
        if snippet not in existing_text:
            content.append({"type": "text", "text": f"[meta] {snippet}"})
            out = dict(result)
            out["content"] = content
            return out

    return result


BRIDGE_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "inspect_window_hybrid",
        "description": (
            "Antigravity-optimized 1-turn window inspector: combines cua-driver UIA elements "
            "(with exact window-local screenshot_frame centers) AND Windows built-in WinRT OCR "
            "into a single <9 KB plain-text table (arrives INLINE with ZERO read_file turn). "
            "Automatically labels unnamed custom widgets (e.g., wxWindowNR / Bambu Studio buttons) "
            "with their OCR text and exact (cx, cy) click coordinates, while keeping all returned "
            "element_tokens and capture_id live in the shared cua-driver session."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pid", "window_id"],
            "properties": {
                "pid": {"type": "integer", "description": "Target process ID."},
                "window_id": {"type": "integer", "description": "Target HWND."},
                "session": {"type": "string", "description": "Optional cua-driver session label."},
                "query": {
                    "type": "string",
                    "description": "Optional case-insensitive filter (`a|b` for either) matching UIA label, value, role, OR OCR text.",
                },
                "max_elements": {"type": "integer", "minimum": 1, "default": 250},
                "max_image_dimension": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 2560,
                    "description": "Capture long-edge px for OCR & coordinate frame (default 2560; 0 = native).",
                },
                "include_ocr": {
                    "type": "boolean",
                    "default": True,
                    "description": "Run local Windows WinRT OCR (~120 ms) and merge labels with UIA controls.",
                },
                "include_unmatched_ocr": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include standalone OCR text regions not covered by any UIA element (custom canvas controls).",
                },
            },
        },
    },
    {
        "name": "peek_region",
        "description": (
            "Antigravity-optimized 1-turn inline visual zoom: crops a window-local region [x1,y1,x2,y2], "
            "optionally draws crisp window-local coordinate ticks, and encodes as JPEG strictly <=9.6 KB "
            "so Antigravity ALWAYS inlines it directly as part_0 in the same turn (ZERO read_file turn). "
            "Coordinates shown on the ticks map 1:1 to click({pid, window_id, x, y})."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pid", "window_id", "x1", "y1", "x2", "y2"],
            "properties": {
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "x1": {"type": "integer", "description": "Left X in window-local screenshot pixels."},
                "y1": {"type": "integer", "description": "Top Y in window-local screenshot pixels."},
                "x2": {"type": "integer", "description": "Right X in window-local screenshot pixels."},
                "y2": {"type": "integer", "description": "Bottom Y in window-local screenshot pixels."},
                "session": {"type": "string"},
                "grid": {
                    "type": "boolean",
                    "default": True,
                    "description": "Overlay subtle window-local coordinate ticks along top/left edges.",
                },
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Capture a fresh screenshot before cropping (default reuses last cached capture if present).",
                },
                "max_image_dimension": {"type": "integer", "minimum": 0, "default": 2560},
                "max_bytes": {"type": "integer", "minimum": 2000, "maximum": 9900, "default": 9600},
            },
        },
    },
    {
        "name": "foreground_tx",
        "description": (
            "Atomic foreground transaction for custom toolkits (wxWindowNR / Bambu Studio / Qt) "
            "and transient dropdown popups: calls bring_to_front ONCE so the target stays active "
            "across all steps (preventing WM_KILLFOCUS dropdown auto-dismissal), runs run_steps "
            "with delivery_mode='foreground', optionally captures an inline <9.6 KB desktop_crop "
            "(which sees WS_POPUP dropdowns that PrintWindow misses) or hybrid UIA+OCR observation, "
            "and optionally restores the prior foreground window."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["pid", "window_id", "steps"],
            "properties": {
                "pid": {"type": "integer"},
                "window_id": {"type": "integer"},
                "session": {"type": "string"},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "description": "Steps in run_steps format.",
                    "items": {"type": "object"},
                },
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 2000, "default": 120},
                "observe_mode": {
                    "type": "string",
                    "enum": ["diff", "hybrid", "desktop_crop", "none"],
                    "default": "diff",
                    "description": "Post-step observation: 'diff' (tree-only since:latest), 'hybrid' (UIA+OCR text), 'desktop_crop' (inline <9.6KB JPEG from desktop composite capturing WS_POPUP menus), or 'none'.",
                },
                "desktop_crop": {
                    "type": "array",
                    "minItems": 4,
                    "maxItems": 4,
                    "items": {"type": "integer"},
                    "description": "Window-local [x1,y1,x2,y2] crop for observe_mode='desktop_crop'.",
                },
                "restore_foreground": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, attempts to restore previous foreground window after observation (default false to keep transient popups open if needed).",
                },
            },
        },
    },
]


class CuaBridgeServer:
    def __init__(self) -> None:
        self.upstream = UpstreamCuaClient(resolve_cua_driver_exe(), DEFAULT_CUA_ARGS)
        self.ocr = WinRTOcrClient()
        self.temp_dir = tempfile.mkdtemp(prefix="cua_ag_bridge_")
        # Cache last capture path + dims + bounds per (pid, window_id)
        self.shot_cache: Dict[Tuple[int, int], Dict[str, Any]] = {}

    def _capture_to_file(
        self,
        pid: int,
        window_id: int,
        session: Optional[str],
        include_tree: bool,
        max_elements: int = 250,
        max_image_dimension: int = 2560,
    ) -> Tuple[Dict[str, Any], str]:
        out_path = os.path.join(self.temp_dir, f"win_{pid}_{window_id}.png")
        call_args: Dict[str, Any] = {
            "pid": pid,
            "window_id": window_id,
            "include_accessibility_tree": include_tree,
            "include_screenshot": True,
            "max_image_dimension": max_image_dimension,
            "screenshot_out_file": out_path,
        }
        if include_tree:
            call_args["tree_format"] = "elements"
            call_args["max_elements"] = max_elements
        if session:
            call_args["session"] = session
        res = self.upstream.call_tool("get_window_state", call_args)
        sc = res.get("structuredContent") or {}
        actual_path = sc.get("screenshot_file_path") or out_path
        if os.path.exists(actual_path):
            with Image.open(actual_path) as im:
                sw, sh = im.size
            self.shot_cache[(pid, window_id)] = {
                "path": actual_path,
                "w": sw,
                "h": sh,
                "window_bounds": sc.get("window_bounds"),
                "capture_id": sc.get("capture_id"),
                "snapshot_id": sc.get("snapshot_id"),
                "ts": time.time(),
            }
        return res, actual_path

    def handle_inspect_window_hybrid(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        pid = int(args["pid"])
        wid = int(args["window_id"])
        session = args.get("session")
        query = (args.get("query") or "").strip()
        max_elements = int(args.get("max_elements", 250))
        max_dim = int(args.get("max_image_dimension", 2560))
        include_ocr = bool(args.get("include_ocr", True))
        include_unmatched = bool(args.get("include_unmatched_ocr", True))

        res, shot_path = self._capture_to_file(
            pid, wid, session, include_tree=True, max_elements=max_elements, max_image_dimension=max_dim
        )
        if res.get("isError"):
            return res

        sc = res.get("structuredContent") or {}
        elems = sc.get("elements") or []
        t_uia_ms = int((time.time() - t0) * 1000)

        ocr_lines: List[Dict[str, Any]] = []
        ocr_ms = 0
        ocr_err = ""
        if include_ocr and os.path.exists(shot_path):
            ocr_res = self.ocr.recognize(shot_path)
            if ocr_res.get("ok"):
                ocr_lines = ocr_res.get("lines") or []
                ocr_ms = int(ocr_res.get("ms", 0))
            else:
                ocr_err = str(ocr_res.get("error", "ocr failed"))

        # Spatially associate OCR lines to UIA elements
        used_ocr = set()
        elem_ocr: Dict[int, List[str]] = {}
        for oi, ol in enumerate(ocr_lines):
            ocx, ocy = ol["cx"], ol["cy"]
            best_idx = None
            best_area = 10**12
            for ei, el in enumerate(elems):
                sf = el.get("screenshot_frame")
                if not sf:
                    continue
                x, y, w, h = sf.get("x", 0), sf.get("y", 0), sf.get("w", 0), sf.get("h", 0)
                if w <= 0 or h <= 0:
                    continue
                if (x - 4) <= ocx <= (x + w + 4) and (y - 4) <= ocy <= (y + h + 4):
                    area = w * h
                    if area < best_area:
                        best_area = area
                        best_idx = ei
            if best_idx is not None:
                elem_ocr.setdefault(best_idx, []).append(ol["text"])
                used_ocr.add(oi)

        # Compile optional query regex (a|b substring OR)
        q_terms = [t.strip().lower() for t in query.split("|") if t.strip()] if query else []

        def matches_query(*fields: str) -> bool:
            if not q_terms:
                return True
            hay = " ".join(f for f in fields if f).lower()
            return any(t in hay for t in q_terms)

        sid = sc.get("snapshot_id", "?")
        cid = sc.get("capture_id", "")
        rev = sc.get("ui_tree_revision", "")
        cache_info = self.shot_cache.get((pid, wid)) or {}
        sw, sh = cache_info.get("w", sc.get("screenshot_width")), cache_info.get("h", sc.get("screenshot_height"))
        wb = sc.get("window_bounds") or {}
        total_ms = int((time.time() - t0) * 1000)

        out_lines = [
            f"HYBRID pid={pid} window_id={wid} snapshot_id={sid} ui_tree_revision={rev} "
            f"capture_id={cid} shot={sw}x{sh} bounds={wb.get('x')},{wb.get('y')},{wb.get('width')},{wb.get('height')} "
            f"uia={len(elems)} ocr={len(ocr_lines)} timing={total_ms}ms(uia={t_uia_ms},ocr={ocr_ms})"
        ]
        if ocr_err:
            out_lines.append(f"OCR_WARN: {ocr_err}")
        out_lines.append(f"element_token = {sid}:N | pixel click coords = @(cx,cy) in shot={sw}x{sh}")

        # Emit UIA + merged OCR controls
        out_lines.append("-- UIA + OCR Controls --")
        uia_shown = 0
        for ei, el in enumerate(elems):
            idx = el.get("element_index")
            role = el.get("role", "")
            lbl = (el.get("label") or "").replace("\n", " ").strip()
            val = str(el.get("value") or "").replace("\n", " ").strip()
            ocr_txt = " | ".join(elem_ocr.get(ei, []))
            if not matches_query(role, lbl, val, ocr_txt):
                continue
            sf = el.get("screenshot_frame") or {}
            loc = ""
            if sf.get("w", 0) > 0 and sf.get("h", 0) > 0:
                cx = int(round(sf["x"] + sf["w"] / 2.0))
                cy = int(round(sf["y"] + sf["h"] / 2.0))
                loc = f" @({cx},{cy})"
            parts = [f"[{idx}] {role}"]
            if lbl:
                parts.append(f'"{lbl[:44]}"')
            if val and val != lbl:
                parts.append(f'val="{val[:32]}"')
            if ocr_txt and ocr_txt.lower() != lbl.lower():
                parts.append(f'ocr="{ocr_txt[:44]}"')
            row = " ".join(parts) + loc
            if sum(len(x) + 1 for x in out_lines) + len(row) > INLINE_TEXT_BUDGET - 1800:
                out_lines.append(f"... (UIA truncated at {uia_shown}/{len(elems)}; pass query to narrow)")
                break
            out_lines.append(row)
            uia_shown += 1

        # Emit standalone OCR lines (custom canvas buttons, tabs, labels missing from UIA)
        if include_unmatched:
            unmatched = [
                ol for oi, ol in enumerate(ocr_lines)
                if oi not in used_ocr and matches_query(ol["text"])
            ]
            if unmatched:
                out_lines.append(f"-- Standalone OCR Regions ({len(unmatched)}) --")
                ocr_shown = 0
                for ol in unmatched:
                    row = f'"{ol["text"][:56]}" @({ol["cx"]},{ol["cy"]}) [{ol["x"]},{ol["y"]},{ol["w"]}x{ol["h"]}]'
                    if sum(len(x) + 1 for x in out_lines) + len(row) > INLINE_TEXT_BUDGET - 100:
                        out_lines.append(f"... ({len(unmatched) - ocr_shown} more OCR regions; pass query to filter)")
                        break
                    out_lines.append(row)
                    ocr_shown += 1

        return {"content": [{"type": "text", "text": "\n".join(out_lines)}]}

    def handle_peek_region(self, args: Dict[str, Any]) -> Dict[str, Any]:
        pid = int(args["pid"])
        wid = int(args["window_id"])
        session = args.get("session")
        refresh = bool(args.get("refresh", False))
        grid = bool(args.get("grid", True))
        max_dim = int(args.get("max_image_dimension", 2560))
        max_bytes = min(9900, max(2000, int(args.get("max_bytes", INLINE_IMAGE_BUDGET))))

        cache = self.shot_cache.get((pid, wid))
        if refresh or not cache or not os.path.exists(cache["path"]):
            res, _ = self._capture_to_file(
                pid, wid, session, include_tree=False, max_image_dimension=max_dim
            )
            if res.get("isError"):
                return res
            cache = self.shot_cache.get((pid, wid))
        if not cache or not os.path.exists(cache["path"]):
            return {"isError": True, "content": [{"type": "text", "text": "Failed to capture window screenshot."}]}

        with Image.open(cache["path"]) as full_im:
            fw, fh = full_im.size
            x1 = max(0, min(fw - 1, int(args["x1"])))
            y1 = max(0, min(fh - 1, int(args["y1"])))
            x2 = max(x1 + 1, min(fw, int(args["x2"])))
            y2 = max(y1 + 1, min(fh, int(args["y2"])))
            crop = full_im.crop((x1, y1, x2, y2))

        if grid:
            crop = draw_coord_grid(crop, x1, y1, x2, y2)

        raw, (ew, eh), q = encode_sub10k_jpeg(crop, max_bytes=max_bytes)
        b64 = base64.b64encode(raw).decode("ascii")
        meta = (
            f"PEEK pid={pid} window_id={wid} region=[{x1},{y1}..{x2},{y2}] "
            f"full_shot={fw}x{fh} encoded={ew}x{eh} q={q} bytes={len(raw)} "
            f"(tick labels are exact window-local click x,y)"
        )
        return {
            "content": [
                {"type": "text", "text": meta},
                {"type": "image", "data": b64, "mimeType": "image/jpeg"},
            ]
        }

    def handle_foreground_tx(self, args: Dict[str, Any]) -> Dict[str, Any]:
        pid = int(args["pid"])
        wid = int(args["window_id"])
        session = args.get("session")
        steps = args["steps"]
        delay_ms = int(args.get("delay_ms", 120))
        observe_mode = args.get("observe_mode", "diff")
        restore_fg = bool(args.get("restore_foreground", False))
        desktop_crop = args.get("desktop_crop")

        # 1. Bring target window to front once so foreground clicks don't swap away mid-sequence
        btf_args: Dict[str, Any] = {"pid": pid, "window_id": wid}
        if session:
            btf_args["session"] = session
        btf_res = self.upstream.call_tool("bring_to_front", btf_args)
        btf_sc = btf_res.get("structuredContent") or {}
        prev_fg_hwnd = btf_sc.get("previous_fg_hwnd")

        # 2. Execute run_steps in foreground mode
        rs_args: Dict[str, Any] = {
            "pid": pid,
            "window_id": wid,
            "delivery_mode": "foreground",
            "delay_ms": delay_ms,
            "steps": steps,
        }
        if session:
            rs_args["session"] = session
        if observe_mode == "diff":
            rs_args["observe"] = {"include_screenshot": False, "since": "latest"}
        rs_res = self.upstream.call_tool("run_steps", rs_args)

        content = list(rs_res.get("content") or [])
        btf_text = f"[foreground_tx] brought pid={pid} hwnd={wid} front (prev_fg={prev_fg_hwnd})"
        content.insert(0, {"type": "text", "text": btf_text})

        # 3. Optional post-observation before any foreground restoration
        if observe_mode == "hybrid":
            hyb = self.handle_inspect_window_hybrid({"pid": pid, "window_id": wid, "session": session})
            content.extend(hyb.get("content") or [])
        elif observe_mode == "desktop_crop":
            # Capture desktop composite so sibling WS_POPUP dropdowns/menus ARE visible!
            desk_path = os.path.join(self.temp_dir, f"desk_{pid}_{wid}.png")
            d_args: Dict[str, Any] = {"screenshot_out_file": desk_path, "max_image_dimension": 0}
            if session:
                d_args["session"] = session
            d_res = self.upstream.call_tool("get_desktop_state", d_args)
            d_sc = d_res.get("structuredContent") or {}
            actual_desk = d_sc.get("screenshot_file_path") or desk_path
            cache = self.shot_cache.get((pid, wid)) or {}
            wb = cache.get("window_bounds")
            if os.path.exists(actual_desk):
                with Image.open(actual_desk) as dim:
                    dw, dh = dim.size
                    if desktop_crop and wb:
                        # Map window-local screenshot coords -> desktop pixels
                        sx = wb.get("width", dw) / max(1, cache.get("w", wb.get("width", dw)))
                        sy = wb.get("height", dh) / max(1, cache.get("h", wb.get("height", dh)))
                        wx1 = int(wb.get("x", 0) + desktop_crop[0] * sx)
                        wy1 = int(wb.get("y", 0) + desktop_crop[1] * sy)
                        wx2 = int(wb.get("x", 0) + desktop_crop[2] * sx)
                        wy2 = int(wb.get("y", 0) + desktop_crop[3] * sy)
                        wx1, wy1 = max(0, wx1), max(0, wy1)
                        wx2, wy2 = min(dw, max(wx1 + 1, wx2)), min(dh, max(wy1 + 1, wy2))
                        crop = dim.crop((wx1, wy1, wx2, wy2))
                        crop = draw_coord_grid(crop, desktop_crop[0], desktop_crop[1], desktop_crop[2], desktop_crop[3])
                    elif wb:
                        wx1, wy1 = max(0, int(wb.get("x", 0))), max(0, int(wb.get("y", 0)))
                        wx2 = min(dw, wx1 + int(wb.get("width", dw)))
                        wy2 = min(dh, wy1 + int(wb.get("height", dh)))
                        crop = dim.crop((wx1, wy1, wx2, wy2))
                    else:
                        crop = dim.copy()
                raw, (ew, eh), q = encode_sub10k_jpeg(crop, max_bytes=INLINE_IMAGE_BUDGET)
                b64 = base64.b64encode(raw).decode("ascii")
                content.append({
                    "type": "text",
                    "text": f"[desktop_crop] encoded={ew}x{eh} q={q} bytes={len(raw)} (captures WS_POPUP overlays)",
                })
                content.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})

        if restore_fg and prev_fg_hwnd and prev_fg_hwnd != wid:
            # Find owner pid of previous foreground window to restore cleanly
            lw = self.upstream.call_tool("list_windows", {})
            lw_sc = lw.get("structuredContent") or {}
            for w in lw_sc.get("windows") or []:
                if w.get("window_id") == prev_fg_hwnd and w.get("pid"):
                    self.upstream.call_tool(
                        "bring_to_front",
                        {"pid": w["pid"], "window_id": prev_fg_hwnd},
                    )
                    break

        return {"isError": bool(rs_res.get("isError")), "content": content}

    def handle_message(self, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")

        # Notifications (no id): forward directly
        if msg_id is None:
            self.upstream.send_raw(msg)
            return

        if method == "initialize":
            resp = self.upstream.request(msg)
            if "result" in resp and isinstance(resp["result"], dict):
                instr = resp["result"].get("instructions") or ""
                extra = (
                    "\n\n[cua-ag-bridge active]: structuredContent is flattened automatically. "
                    "Use `inspect_window_hybrid` for 1-turn inline UIA+WinRT-OCR coordinates (zero read_file), "
                    "`peek_region` for guaranteed <9.6 KB inline JPEG crops with coordinate ticks, and "
                    "`foreground_tx` for atomic wxWindowNR/popup foreground batches."
                )
                resp["result"]["instructions"] = instr + extra
            write_stdout(resp)
            return

        if method == "tools/list":
            resp = self.upstream.request(msg)
            if "result" in resp and isinstance(resp["result"], dict):
                tools = list(resp["result"].get("tools") or [])
                existing_names = {t.get("name") for t in tools}
                for bt in BRIDGE_TOOLS:
                    if bt["name"] not in existing_names:
                        tools.append(bt)
                resp["result"]["tools"] = tools
            write_stdout(resp)
            return

        if method == "tools/call":
            params = msg.get("params") or {}
            tname = params.get("name", "")
            targs = dict(params.get("arguments") or {})

            try:
                if tname == "inspect_window_hybrid":
                    res = self.handle_inspect_window_hybrid(targs)
                    write_stdout({"jsonrpc": "2.0", "id": msg_id, "result": res})
                    return
                if tname == "peek_region":
                    res = self.handle_peek_region(targs)
                    write_stdout({"jsonrpc": "2.0", "id": msg_id, "result": res})
                    return
                if tname == "foreground_tx":
                    res = self.handle_foreground_tx(targs)
                    write_stdout({"jsonrpc": "2.0", "id": msg_id, "result": res})
                    return

                # Auto-accelerate cursor motion on start_session when caller omitted cursor_motion
                if tname == "start_session" and FAST_CURSOR_DEFAULT and "cursor_motion" not in targs:
                    targs["cursor_motion"] = {
                        "timing": "fixed",
                        "glide_duration_ms": 50,
                        "dwell_after_click_ms": 0,
                    }
                    msg = dict(msg)
                    msg["params"] = {"name": tname, "arguments": targs}

                resp = self.upstream.request(msg)
                if "result" in resp and isinstance(resp["result"], dict):
                    resp["result"] = flatten_structured_content(tname, targs, resp["result"])
                write_stdout(resp)
                return
            except Exception as exc:
                write_stdout(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": f"cua-ag-bridge error in {tname}: {exc}"}],
                        },
                    }
                )
                return

        # All other methods (resources/list, resources/read, prompts/*, ping, etc.): passthrough
        resp = self.upstream.request(msg)
        write_stdout(resp)

    def serve_forever(self) -> None:
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:
                    log(f"Malformed client JSON: {exc}")
                    continue
                self.handle_message(msg)
        finally:
            self.ocr.close()
            self.upstream.close()
            shutil.rmtree(self.temp_dir, ignore_errors=True)


if __name__ == "__main__":
    CuaBridgeServer().serve_forever()
