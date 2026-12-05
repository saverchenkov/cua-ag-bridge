import json
import os
import subprocess
import sys
import tempfile
import time
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge


def make_synthetic_ui_image(path: str) -> None:
    """Generate a synthetic desktop app screenshot for deterministic OCR and tile tests."""
    im = Image.new("RGB", (1280, 720), color=(34, 36, 40))
    draw = ImageDraw.Draw(im)

    # Load a crisp Windows TrueType font if available; fall back to Pillow default
    font = None
    for candidate in (
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\consola.ttf",
    ):
        if os.path.exists(candidate):
            font = ImageFont.truetype(candidate, 24)
            break
    if font is None:
        font = ImageFont.load_default()

    # Top toolbar
    draw.rectangle([(0, 0), (1280, 64)], fill=(48, 50, 56))
    buttons = [
        (30, 14, 190, 50, "Prepare"),
        (210, 14, 370, 50, "Preview"),
        (880, 14, 1060, 50, "Slice plate"),
        (1080, 14, 1250, 50, "Print plate"),
    ]
    for x1, y1, x2, y2, label in buttons:
        draw.rectangle([(x1, y1), (x2, y2)], fill=(70, 130, 90), outline=(180, 220, 190))
        draw.text((x1 + 16, y1 + 5), label, fill=(255, 255, 255), font=font)

    # Left settings panel
    draw.rectangle([(0, 64), (380, 720)], fill=(42, 44, 50))
    rows = [
        (24, 110, "PLA Basic"),
        (24, 180, "Layer height"),
        (24, 250, "Initial layer height"),
        (24, 320, "Sparse infill"),
        (24, 390, "Support enabled"),
    ]
    for rx, ry, txt in rows:
        draw.text((rx, ry), txt, fill=(235, 235, 240), font=font)

    im.save(path, format="PNG")


def test_ocr_worker(img_path: str) -> None:
    print("=== 1. WinRT OCR Worker Test ===")
    ocr = bridge.WinRTOcrClient()
    try:
        t0 = time.time()
        r1 = ocr.recognize(img_path)
        cold_ms = int((time.time() - t0) * 1000)
        assert r1["ok"], f"OCR failed: {r1}"
        t1 = time.time()
        r2 = ocr.recognize(img_path)
        warm_ms = int((time.time() - t1) * 1000)
        assert r2["ok"], f"Warm OCR failed: {r2}"
        texts = [l["text"] for l in r2["lines"]]
        joined = " ".join(texts).lower()
        print(
            f"  OK: cold={cold_ms}ms (engine={r1['ms']}ms), warm={warm_ms}ms "
            f"(engine={r2['ms']}ms), lang={r2['lang']}, lines={len(r2['lines'])}"
        )
        assert "preview" in joined or "layer" in joined or "slice" in joined, (
            f"Expected UI labels in OCR output, got: {texts}"
        )
        for line in r2["lines"][:8]:
            print(f'    "{line["text"]}" @({line["cx"]},{line["cy"]}) [{line["x"]},{line["y"]},{line["w"]}x{line["h"]}]')
    finally:
        ocr.close()


def test_sub10k_tiles(img_path: str) -> None:
    print("\n=== 2. Sub-10KB JPEG Peek Tile Test ===")
    with Image.open(img_path) as im:
        for region in [(0, 0, 260, 140), (0, 80, 420, 380), (860, 0, 1280, 120), (0, 0, 800, 500)]:
            x1, y1, x2, y2 = region
            crop = bridge.draw_coord_grid(im.crop(region), x1, y1, x2, y2)
            raw, dims, q = bridge.encode_sub10k_jpeg(crop, max_bytes=9600)
            assert len(raw) <= 9600, f"Exceeded 9600B: {len(raw)}"
            print(f"  Region {region} ({x2-x1}x{y2-y1}) -> encoded {dims[0]}x{dims[1]} q={q} bytes={len(raw)} (<=9600 OK)")


def test_flatten_structured() -> None:
    print("\n=== 3. structuredContent Flattening Test ===")
    fake_res = {
        "content": [
            {
                "type": "text",
                "text": 'window_id=1311540\n(tree is in structuredContent.elements; pass tree_format "markdown")',
            }
        ],
        "structuredContent": {
            "pid": 53128,
            "window_id": 1311540,
            "snapshot_id": "s00000005",
            "capture_id": "cap_test_123",
            "ui_tree_revision": 42,
            "screenshot_width": 1280,
            "screenshot_height": 720,
            "window_bounds": {"x": 0, "y": 0, "width": 1280, "height": 720},
            "elements": [
                {
                    "element_index": 14,
                    "role": "Button",
                    "label": "",
                    "actions": ["invoke"],
                    "screenshot_frame": {"x": 880, "y": 14, "w": 180, "h": 36},
                },
                {
                    "element_index": 15,
                    "role": "Edit",
                    "label": "Layer height",
                    "value": "0.2",
                    "actions": ["set_value"],
                    "screenshot_frame": {"x": 120, "y": 180, "w": 80, "h": 24},
                },
            ],
        },
    }
    out = bridge.flatten_structured_content("get_window_state", {"tree_format": "elements"}, fake_res)
    txt = out["content"][0]["text"]
    assert "capture_id=cap_test_123" in txt
    assert "@(970,32)" in txt
    assert "[15] Edit" in txt
    print("  Flattened output:\n    " + txt.replace("\n", "\n    "))


def test_mcp_stdio_proxy() -> None:
    print("\n=== 4. Full MCP Stdio Proxy Handshake & Tool Call Test ===")
    try:
        exe = bridge.resolve_cua_driver_exe()
    except FileNotFoundError:
        print("  [SKIP] cua-driver.exe not installed in this environment")
        return

    print(f"  Using cua-driver binary: {exe}")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdin and proc.stdout

    def rpc(req):
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        if "id" not in req:
            return None
        line = proc.stdout.readline()
        assert line, f"EOF waiting for response to {req['method']}; stderr={proc.stderr.read()}"
        return json.loads(line)

    try:
        t0 = time.time()
        init = rpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        })
        init_ms = int((time.time() - t0) * 1000)
        assert "result" in init, f"Initialize failed: {init}"
        assert "[cua-ag-bridge active]" in init["result"].get("instructions", "")
        print(f"  initialize OK in {init_ms}ms")

        rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})

        tl = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = [t["name"] for t in tl["result"]["tools"]]
        for req_tool in (
            "get_window_state",
            "run_steps",
            "run_script",
            "inspect_window_hybrid",
            "peek_region",
            "foreground_tx",
        ):
            assert req_tool in tools, f"Missing tool: {req_tool}"
        print(f"  tools/list OK: {len(tools)} total tools (includes all 3 bridge super-tools)")

        cfg = rpc({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_config", "arguments": {}},
        })
        cfg_txt = cfg["result"]["content"][0]["text"]
        assert '"fast_path": "on"' in cfg_txt, f"Expected fast_path on: {cfg_txt}"
        print("  get_config OK: fast_path=on")

        ss = rpc({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "start_session", "arguments": {"session": "bridge-smoke"}},
        })
        assert not ss["result"].get("isError"), f"start_session failed: {ss}"
        es = rpc({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "end_session", "arguments": {"session": "bridge-smoke"}},
        })
        assert not es["result"].get("isError"), f"end_session failed: {es}"
        print("  start_session (auto-fast cursor) + end_session OK")
    finally:
        proc.stdin.close()
        rc = proc.wait(timeout=10)
        print(f"  clean shutdown exit code: {rc}")
        assert rc == 0, f"Non-zero exit code: {rc}"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cua_ag_bridge_test_") as tmp:
        sample = os.path.join(tmp, "synthetic_ui.png")
        make_synthetic_ui_image(sample)
        test_ocr_worker(sample)
        test_sub10k_tiles(sample)
        test_flatten_structured()
        test_mcp_stdio_proxy()
    print("\nALL TESTS PASSED!")
