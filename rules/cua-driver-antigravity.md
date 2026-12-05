# Cua-Driver Performance & Integration Rules (Antigravity / Windows)

When automating native Windows desktop applications with `cua-driver` + `cua-ag-bridge` inside Google Antigravity, follow these rules to minimize LLM turn count and latency:

## 1. Prefer Headless / File / API Routes First
- If the task outcome is a configuration or file edit (e.g., project XML/JSON/ZIP settings, CLI workflows, or app APIs), edit the file or call the API directly and `launch_app` the result instead of clicking through menus.

## 2. Batch Actions & Avoid Single-Step Loops
- **Default to `run_steps`** (`{steps: [...], observe: {}}`) for every decided action or sequence — even 1–2 actions. `observe: {}` defaults to `include_screenshot: false, since: "latest"` (inline text, zero image offload).
- **Use `run_script`** for loops, retries, waiting for dialogs, branching on UI state, or reading multiple windows in one call.
- **Fast cursor motion**: `cua-ag-bridge` automatically configures `start_session` with `{timing: "fixed", glide_duration_ms: 50, dwell_after_click_ms: 0}` (~125 ms/move vs ~750 ms default `steady`).

## 3. Respect Antigravity's 10 KB MCP Inline Cap
- Antigravity offloads any MCP image > 10 KB to `media_0.png`, forcing a second LLM turn (`read_file`).
- **Never request full screenshots on every action.** Pass `include_screenshot: false` on re-reads and rely on `since: "latest"` diffs, `verify_state`, or `inspect_window_hybrid` (UIA + Windows WinRT OCR text table, arriving inline in 1 turn).
- **For visual inspection of small regions/buttons/dialogs**, use `peek_region` (guaranteed <= 9.6 KB inline JPEG with window-local coordinate ticks) or tight `zoom` (`<= 200x120` scaled px → < 10 KB inline JPEG + `from_zoom: true` click). Never shell out to Python/PIL to crop `media_0.png`.
- **High-DPI / Ultrawide displays:** Before heavy visual interaction on a very wide window, normalize its size with `set_window_frame` to `1920x1080` so screenshots stay crisp at 1:1 native scale.

## 4. Element Coordinates & `structuredContent`
- Native Antigravity strips MCP `structuredContent`. With `cua-ag-bridge` active, `structuredContent` fields (`elements[].screenshot_frame`, `capture_id`, `window_bounds`, `hint`, `next_call`) are flattened automatically into the plain-text response.
- If running raw `cua-driver`, extract `screenshot_frame` / `capture_id` inside `run_script` rather than calling `get_window_state({tree_format: "elements"})` directly.

## 5. Custom Toolkits (`wxWindowNR` / Qt / CAD) & Transient Popups
- Custom-drawn controls often appear as unnamed UIA buttons (`Button [id=...]`) and silently no-op on background `PostMessage` clicks; `hotkey` with modifiers returns `background_unavailable`.
- Use `inspect_window_hybrid` to match unnamed UIA buttons with their visible WinRT OCR labels and exact `(cx, cy)` centers in 1 turn.
- Once foreground control is authorized, use `foreground_tx` or `run_steps({delivery_mode: "foreground", foreground_fallback: true, ...})`.
- **Transient dropdowns/menus (`WS_POPUP`):** Never rely on `click({delivery_mode: "foreground"})` followed by `get_window_state` on the main HWND — foreground restoration immediately closes the dropdown via `WM_KILLFOCUS`, and `PrintWindow` on the main HWND omits sibling `WS_POPUP` windows. Use `foreground_tx` with open + arrow-select + commit in ONE atomic batch (or `observe_mode: "desktop_crop"` to inspect the open popup inline).
