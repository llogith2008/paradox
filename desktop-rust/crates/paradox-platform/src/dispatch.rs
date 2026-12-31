//! Validated JSON RPC dispatcher routing action names to a [`PlatformBackend`].

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::command::{DEFAULT_CMD_TIMEOUT_MS, MAX_CMD_TIMEOUT_MS, MAX_TERMINAL_TIMEOUT_MS};
use crate::{MouseButton, PlatformBackend, PlatformError, ScrollDir};

const MAX_COORD: i64 = 32_767;
const MAX_STEPS: i64 = 200;
const MAX_BATCH_STEPS: usize = 32;
const MAX_SLEEP_MS: u64 = 5_000;
const MAX_REPEAT: u32 = 25;
const MIN_PATH_POINTS: usize = 2;
const MAX_PATH_POINTS: usize = 500;
const DEFAULT_DRAG_STEPS: u32 = 20;
const DEFAULT_DRAW_STEPS: u32 = 8;
const MAX_QUERY_BYTES: usize = 256;
const MAX_SCROLL_AMOUNT: i64 = 100;
const MAX_TEXT_BYTES: usize = 16_384;
const MAX_KEY_BYTES: usize = 128;
const MAX_APP_TARGET_BYTES: usize = 512;
const MAX_READ_BYTES: usize = 10 * 1024 * 1024;
const DEFAULT_READ_BYTES: usize = 262_144;
const MAX_WRITE_BYTES: usize = 16 * 1024 * 1024;
const MAX_CLIPBOARD_BYTES: usize = 1024 * 1024;

/// Dispatch a named desktop RPC action with strict input validation.
pub fn dispatch_action(
    backend: &dyn PlatformBackend,
    action: &str,
    args: &Value,
) -> Result<Value, PlatformError> {
    match action {
        "platform_info" => {
            ensure_obj_or_null(args)?;
            let info = backend.info();
            Ok(serde_json::to_value(info)?)
        }
        "screenshot" => {
            ensure_obj_or_null(args)?;
            let include_base64 = args
                .get("include_base64")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let frame = backend.capture_screen()?;
            let jpeg_b64 = if include_base64 {
                BASE64.encode(&frame.jpeg_bytes)
            } else {
                String::new()
            };
            Ok(json!({
                "width": frame.width,
                "height": frame.height,
                "source": frame.source,
                "jpeg_len": frame.jpeg_bytes.len(),
                "jpeg_b64": jpeg_b64,
            }))
        }
        "click_screen" | "click" => {
            let obj = require_obj(args)?;
            let x = require_coord(obj, "x")?;
            let y = require_coord(obj, "y")?;
            let button = parse_button(obj.get("button"))?;
            let double = optional_bool(obj, "double", false)?;
            let fast = optional_bool(obj, "fast", false)?;
            backend.click_fast(x, y, button, double, fast)?;
            Ok(json!({
                "ok": true,
                "x": x,
                "y": y,
                "button": button,
                "double": double,
                "fast": fast,
            }))
        }
        "move_mouse" => {
            let obj = require_obj(args)?;
            let x = require_coord(obj, "x")?;
            let y = require_coord(obj, "y")?;
            backend.move_mouse(x, y)?;
            Ok(json!({
                "ok": true,
                "x": x,
                "y": y,
            }))
        }
        "scroll" => {
            let obj = require_obj(args)?;
            let dir_val = obj
                .get("direction")
                .or_else(|| obj.get("dir"))
                .ok_or_else(|| PlatformError::InvalidArg("missing 'direction'".into()))?;
            let dir = parse_scroll_dir(dir_val)?;
            let amount = match obj.get("amount") {
                None | Some(Value::Null) => 3,
                Some(v) => {
                    let n = v.as_i64().ok_or_else(|| {
                        PlatformError::InvalidArg("'amount' must be an integer".into())
                    })?;
                    if n <= 0 || n > MAX_SCROLL_AMOUNT {
                        return Err(PlatformError::InvalidArg(format!(
                            "'amount' must be in 1..={MAX_SCROLL_AMOUNT}, got {n}"
                        )));
                    }
                    n as i32
                }
            };
            backend.scroll(dir, amount)?;
            Ok(json!({
                "ok": true,
                "direction": dir,
                "amount": amount,
            }))
        }
        "type_text" => {
            let obj = require_obj(args)?;
            let text = require_str(obj, "text", MAX_TEXT_BYTES, true)?;
            if text.contains('\0') {
                return Err(PlatformError::InvalidArg("text contains null byte".into()));
            }
            let paste_fast = optional_bool(obj, "paste_fast", false)?;
            backend.type_text_opts(text, paste_fast)?;
            Ok(json!({
                "ok": true,
                "chars": text.chars().count(),
                "paste_fast": paste_fast,
            }))
        }
        "press_key" => {
            let obj = require_obj(args)?;
            let chord = obj
                .get("chord")
                .or_else(|| obj.get("key"))
                .or_else(|| obj.get("keys"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'chord' string".into()))?;
            validate_bounded_nonempty(chord, "chord", MAX_KEY_BYTES)?;
            let repeat = match obj.get("repeat") {
                None | Some(Value::Null) => 1u32,
                Some(v) => {
                    let n = v.as_i64().ok_or_else(|| {
                        PlatformError::InvalidArg("'repeat' must be an integer".into())
                    })?;
                    if n <= 0 || n > MAX_REPEAT as i64 {
                        return Err(PlatformError::InvalidArg(format!(
                            "'repeat' must be in 1..={MAX_REPEAT}, got {n}"
                        )));
                    }
                    n as u32
                }
            };
            for _ in 0..repeat {
                backend.press_key(chord)?;
            }
            Ok(json!({
                "ok": true,
                "chord": chord,
                "repeat": repeat,
            }))
        }
        "open_app" => {
            let obj = require_obj(args)?;
            let target = obj
                .get("target")
                .or_else(|| obj.get("app"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'target' string".into()))?;
            validate_bounded_nonempty(target, "target", MAX_APP_TARGET_BYTES)?;
            let message = backend.open_app(target)?;
            Ok(json!({
                "ok": true,
                "message": message,
            }))
        }
        "run_command" => {
            let obj = require_obj(args)?;
            let cmd = obj
                .get("cmd")
                .or_else(|| obj.get("command"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'cmd' string".into()))?;
            validate_bounded_nonempty(cmd, "cmd", MAX_TEXT_BYTES)?;
            let timeout_ms = match obj.get("timeout_ms") {
                None | Some(Value::Null) => DEFAULT_CMD_TIMEOUT_MS,
                Some(v) => {
                    let raw = v.as_i64().ok_or_else(|| {
                        PlatformError::InvalidArg("'timeout_ms' must be an integer".into())
                    })?;
                    if raw < 0 {
                        return Err(PlatformError::InvalidArg(
                            "'timeout_ms' must not be negative".into(),
                        ));
                    }
                    if raw == 0 {
                        DEFAULT_CMD_TIMEOUT_MS
                    } else {
                        (raw as u64).min(MAX_CMD_TIMEOUT_MS)
                    }
                }
            };
            let output = backend.run_command(cmd, timeout_ms)?;
            Ok(serde_json::to_value(output)?)
        }
        "read_file" => {
            let obj = require_obj(args)?;
            let path = require_str(obj, "path", 4096, false)?;
            let max_bytes = match obj.get("max_bytes") {
                None | Some(Value::Null) => DEFAULT_READ_BYTES,
                Some(v) => {
                    let n = v.as_i64().ok_or_else(|| {
                        PlatformError::InvalidArg("'max_bytes' must be an integer".into())
                    })?;
                    if n <= 0 {
                        return Err(PlatformError::InvalidArg(
                            "'max_bytes' must be positive".into(),
                        ));
                    }
                    (n as usize).min(MAX_READ_BYTES)
                }
            };
            let content = backend.read_file(path, max_bytes)?;
            Ok(json!({
                "path": path,
                "content": content,
                "bytes": content.len(),
            }))
        }
        "write_file" => {
            let obj = require_obj(args)?;
            let path = require_str(obj, "path", 4096, false)?;
            let content = require_str(obj, "content", MAX_WRITE_BYTES, true)?;
            backend.write_file(path, content)?;
            Ok(json!({
                "ok": true,
                "path": path,
                "bytes": content.len(),
            }))
        }
        "list_dir" => {
            let obj = require_obj(args)?;
            let path = require_str(obj, "path", 4096, false)?;
            let entries = backend.list_dir(path)?;
            Ok(json!({
                "path": path,
                "entries": entries,
            }))
        }
        "clipboard_get" => {
            ensure_obj_or_null(args)?;
            let text = backend.clipboard_get()?;
            Ok(json!({ "text": text }))
        }
        "clipboard_set" => {
            let obj = require_obj(args)?;
            let text = require_str(obj, "text", MAX_CLIPBOARD_BYTES, true)?;
            if text.contains('\0') {
                return Err(PlatformError::InvalidArg(
                    "clipboard text contains null byte".into(),
                ));
            }
            backend.clipboard_set(text)?;
            Ok(json!({
                "ok": true,
                "bytes": text.len(),
            }))
        }
        "drag_mouse" => {
            let obj = require_obj(args)?;
            let x1 = require_coord(obj, "x1")?;
            let y1 = require_coord(obj, "y1")?;
            let x2 = require_coord(obj, "x2")?;
            let y2 = require_coord(obj, "y2")?;
            let button = parse_button(obj.get("button"))?;
            let steps = parse_steps(obj.get("steps"), "steps", DEFAULT_DRAG_STEPS)?;
            backend.drag_mouse(x1, y1, x2, y2, button, steps)?;
            Ok(json!({
                "ok": true,
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "button": button,
                "steps": steps,
            }))
        }
        "draw_path" => {
            let obj = require_obj(args)?;
            let points = parse_points(obj.get("points"))?;
            let button = parse_button(obj.get("button"))?;
            let steps_per_segment = parse_steps(
                obj.get("steps_per_segment"),
                "steps_per_segment",
                DEFAULT_DRAW_STEPS,
            )?;
            backend.draw_path(&points, button, steps_per_segment)?;
            Ok(json!({
                "ok": true,
                "points": points.len(),
                "button": button,
                "steps_per_segment": steps_per_segment,
            }))
        }
        "list_windows" => {
            ensure_obj_or_null(args)?;
            let windows = backend.list_windows()?;
            Ok(json!({ "windows": windows }))
        }
        "focus_window" => {
            let obj = require_obj(args)?;
            let query = obj
                .get("query")
                .or_else(|| obj.get("title_query"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'query' string".into()))?;
            validate_bounded_nonempty(query, "query", MAX_QUERY_BYTES)?;
            let win = backend.focus_window(query)?;
            Ok(serde_json::to_value(win)?)
        }
        "list_apps" => {
            ensure_obj_or_null(args)?;
            let query = match args.get("query") {
                None | Some(Value::Null) => "",
                Some(v) => {
                    let s = v.as_str().ok_or_else(|| {
                        PlatformError::InvalidArg("'query' must be a string".into())
                    })?;
                    if s.contains('\0') {
                        return Err(PlatformError::InvalidArg(
                            "'query' contains null byte".into(),
                        ));
                    }
                    if s.len() > MAX_QUERY_BYTES {
                        return Err(PlatformError::InvalidArg(format!(
                            "'query' exceeds max length ({MAX_QUERY_BYTES} bytes)"
                        )));
                    }
                    s
                }
            };
            let apps = backend.list_apps(query)?;
            Ok(json!({ "apps": apps }))
        }
        "batch_actions" => {
            let obj = require_obj(args)?;
            let steps = obj
                .get("steps")
                .and_then(Value::as_array)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'steps' array".into()))?;
            if steps.is_empty() || steps.len() > MAX_BATCH_STEPS {
                return Err(PlatformError::InvalidArg(format!(
                    "'steps' must contain 1..={MAX_BATCH_STEPS} entries, got {}",
                    steps.len()
                )));
            }
            let stop_on_error = optional_bool(obj, "stop_on_error", true)?;
            let capture_after = optional_bool(obj, "capture_after", false)?;
            let started = std::time::Instant::now();
            let mut results = Vec::with_capacity(steps.len());
            let mut all_ok = true;

            for (idx, step_val) in steps.iter().enumerate() {
                let step_obj = step_val.as_object().ok_or_else(|| {
                    PlatformError::InvalidArg(format!("batch step {idx} must be a JSON object"))
                })?;
                let sub_action = step_obj
                    .get("action")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        PlatformError::InvalidArg(format!("batch step {idx} missing 'action'"))
                    })?;
                let sub_args = step_obj.get("args").cloned().unwrap_or(Value::Null);
                let step_res = match sub_action {
                    "sleep_ms" | "wait_ms" => {
                        let ms = sub_args
                            .get("ms")
                            .and_then(Value::as_u64)
                            .unwrap_or(50)
                            .min(MAX_SLEEP_MS);
                        std::thread::sleep(std::time::Duration::from_millis(ms));
                        Ok(json!({ "ok": true, "ms": ms }))
                    }
                    "move_mouse" | "click_screen" | "click" | "click_ui" | "drag_mouse" | "draw_path"
                    | "scroll" | "type_text" | "press_key" | "focus_window" | "clipboard_set" => {
                        dispatch_action(backend, sub_action, &sub_args)
                    }
                    other => Err(PlatformError::InvalidArg(format!(
                        "action '{other}' is not allowed inside batch_actions"
                    ))),
                };
                match step_res {
                    Ok(val) => {
                        results.push(json!({
                            "index": idx,
                            "action": sub_action,
                            "ok": true,
                            "result": val,
                        }));
                    }
                    Err(err) => {
                        all_ok = false;
                        results.push(json!({
                            "index": idx,
                            "action": sub_action,
                            "ok": false,
                            "error": err.to_string(),
                        }));
                        if stop_on_error {
                            break;
                        }
                    }
                }
            }

            let mut out = json!({
                "ok": all_ok,
                "executed": results.len(),
                "total": steps.len(),
                "elapsed_ms": started.elapsed().as_millis() as u64,
                "results": results,
            });
            if capture_after {
                if let Ok(frame) = backend.capture_screen() {
                    out["screenshot"] = json!({
                        "width": frame.width,
                        "height": frame.height,
                        "source": frame.source,
                        "jpeg_len": frame.jpeg_bytes.len(),
                        "jpeg_b64": BASE64.encode(&frame.jpeg_bytes),
                    });
                }
            }
            Ok(out)
        }
        "terminal_exec" => {
            let obj = require_obj(args)?;
            let cmd = obj
                .get("cmd")
                .or_else(|| obj.get("command"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'cmd' string".into()))?;
            validate_bounded_nonempty(cmd, "cmd", MAX_TEXT_BYTES)?;
            let session_id = obj.get("session_id").and_then(Value::as_str);
            let cwd = obj.get("cwd").and_then(Value::as_str);
            let shell = obj.get("shell").and_then(Value::as_str);
            let timeout_ms = match obj.get("timeout_ms") {
                None | Some(Value::Null) => DEFAULT_CMD_TIMEOUT_MS,
                Some(v) => {
                    let raw = v.as_i64().ok_or_else(|| {
                        PlatformError::InvalidArg("'timeout_ms' must be an integer".into())
                    })?;
                    if raw < 0 {
                        return Err(PlatformError::InvalidArg(
                            "'timeout_ms' must not be negative".into(),
                        ));
                    }
                    if raw == 0 {
                        DEFAULT_CMD_TIMEOUT_MS
                    } else {
                        (raw as u64).min(MAX_TERMINAL_TIMEOUT_MS)
                    }
                }
            };
            let output = backend.terminal_exec(session_id, cmd, cwd, shell, timeout_ms)?;
            Ok(serde_json::to_value(output)?)
        }
        "terminal_list" => {
            ensure_obj_or_null(args)?;
            let sessions = backend.terminal_list()?;
            Ok(json!({ "sessions": sessions }))
        }
        "terminal_close" => {
            ensure_obj_or_null(args)?;
            let session_id = args.get("session_id").and_then(Value::as_str);
            let closed = backend.terminal_close(session_id)?;
            Ok(json!({ "ok": true, "closed": closed }))
        }
        "inspect_ui" => {
            ensure_obj_or_null(args)?;
            let max_elements = args
                .get("max_elements")
                .and_then(Value::as_u64)
                .unwrap_or(30)
                .clamp(1, 64) as usize;
            let elements = backend.inspect_ui(max_elements)?;
            Ok(json!({ "elements": elements, "count": elements.len() }))
        }
        "click_ui" => {
            let obj = require_obj(args)?;
            let name = obj
                .get("name")
                .or_else(|| obj.get("target"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'name' string".into()))?;
            validate_bounded_nonempty(name, "name", MAX_QUERY_BYTES)?;
            let button = parse_button(obj.get("button"))?;
            let double = optional_bool(obj, "double", false)?;
            let el = backend.click_ui(name, button, double)?;
            Ok(serde_json::to_value(el)?)
        }
        other => Err(PlatformError::UnknownAction(other.to_string())),
    }
}

fn ensure_obj_or_null(args: &Value) -> Result<(), PlatformError> {
    if args.is_object() || args.is_null() {
        Ok(())
    } else {
        Err(PlatformError::InvalidArg(
            "action arguments must be a JSON object or null".into(),
        ))
    }
}

fn require_obj(args: &Value) -> Result<&serde_json::Map<String, Value>, PlatformError> {
    args.as_object()
        .ok_or_else(|| PlatformError::InvalidArg("action arguments must be a JSON object".into()))
}

fn require_coord(obj: &serde_json::Map<String, Value>, key: &str) -> Result<i32, PlatformError> {
    let val = obj
        .get(key)
        .ok_or_else(|| PlatformError::InvalidArg(format!("missing coordinate '{key}'")))?;
    let n = val
        .as_i64()
        .ok_or_else(|| PlatformError::InvalidArg(format!("'{key}' must be an integer")))?;
    if !(0..=MAX_COORD).contains(&n) {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' must be in 0..={MAX_COORD}, got {n}"
        )));
    }
    Ok(n as i32)
}

fn require_str<'a>(
    obj: &'a serde_json::Map<String, Value>,
    key: &str,
    max_len: usize,
    allow_empty: bool,
) -> Result<&'a str, PlatformError> {
    let s = obj
        .get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| PlatformError::InvalidArg(format!("missing string '{key}'")))?;
    if !allow_empty && s.trim().is_empty() {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' must not be empty"
        )));
    }
    if s.len() > max_len {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' exceeds max length ({max_len} bytes)"
        )));
    }
    Ok(s)
}

fn validate_bounded_nonempty(s: &str, key: &str, max_len: usize) -> Result<(), PlatformError> {
    if s.trim().is_empty() {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' must not be empty"
        )));
    }
    if s.contains('\0') {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' contains null byte"
        )));
    }
    if s.len() > max_len {
        return Err(PlatformError::InvalidArg(format!(
            "'{key}' exceeds max length ({max_len} bytes)"
        )));
    }
    Ok(())
}

fn optional_bool(
    obj: &serde_json::Map<String, Value>,
    key: &str,
    default: bool,
) -> Result<bool, PlatformError> {
    match obj.get(key) {
        None | Some(Value::Null) => Ok(default),
        Some(v) => v
            .as_bool()
            .ok_or_else(|| PlatformError::InvalidArg(format!("'{key}' must be a boolean"))),
    }
}

fn parse_button(value: Option<&Value>) -> Result<MouseButton, PlatformError> {
    match value {
        None | Some(Value::Null) => Ok(MouseButton::Left),
        Some(v) => {
            let s = v
                .as_str()
                .ok_or_else(|| PlatformError::InvalidArg("'button' must be a string".into()))?;
            match s.to_ascii_lowercase().as_str() {
                "left" => Ok(MouseButton::Left),
                "right" => Ok(MouseButton::Right),
                "middle" => Ok(MouseButton::Middle),
                other => Err(PlatformError::InvalidArg(format!(
                    "invalid mouse button '{other}'"
                ))),
            }
        }
    }
}

fn parse_scroll_dir(value: &Value) -> Result<ScrollDir, PlatformError> {
    let s = value
        .as_str()
        .ok_or_else(|| PlatformError::InvalidArg("'direction' must be a string".into()))?;
    match s.to_ascii_lowercase().as_str() {
        "up" => Ok(ScrollDir::Up),
        "down" => Ok(ScrollDir::Down),
        "left" => Ok(ScrollDir::Left),
        "right" => Ok(ScrollDir::Right),
        other => Err(PlatformError::InvalidArg(format!(
            "invalid scroll direction '{other}'"
        ))),
    }
}

fn parse_steps(value: Option<&Value>, key: &str, default: u32) -> Result<u32, PlatformError> {
    match value {
        None | Some(Value::Null) => Ok(default),
        Some(v) => {
            let n = v
                .as_i64()
                .ok_or_else(|| PlatformError::InvalidArg(format!("'{key}' must be an integer")))?;
            if !(1..=MAX_STEPS).contains(&n) {
                return Err(PlatformError::InvalidArg(format!(
                    "'{key}' must be in 1..={MAX_STEPS}, got {n}"
                )));
            }
            Ok(n as u32)
        }
    }
}

fn parse_points(value: Option<&Value>) -> Result<Vec<[i32; 2]>, PlatformError> {
    let arr = value
        .and_then(Value::as_array)
        .ok_or_else(|| PlatformError::InvalidArg("missing 'points' array".into()))?;
    if !(MIN_PATH_POINTS..=MAX_PATH_POINTS).contains(&arr.len()) {
        return Err(PlatformError::InvalidArg(format!(
            "'points' length must be in {MIN_PATH_POINTS}..={MAX_PATH_POINTS}, got {}",
            arr.len()
        )));
    }
    let mut out = Vec::with_capacity(arr.len());
    for (idx, item) in arr.iter().enumerate() {
        let pair = item.as_array().ok_or_else(|| {
            PlatformError::InvalidArg(format!("'points[{idx}]' must be a [x, y] array"))
        })?;
        if pair.len() != 2 {
            return Err(PlatformError::InvalidArg(format!(
                "'points[{idx}]' must have exactly 2 elements"
            )));
        }
        let x = pair[0].as_i64().ok_or_else(|| {
            PlatformError::InvalidArg(format!("'points[{idx}][0]' must be an integer"))
        })?;
        let y = pair[1].as_i64().ok_or_else(|| {
            PlatformError::InvalidArg(format!("'points[{idx}][1]' must be an integer"))
        })?;
        if !(0..=MAX_COORD).contains(&x) || !(0..=MAX_COORD).contains(&y) {
            return Err(PlatformError::InvalidArg(format!(
                "'points[{idx}]' coordinates must be in 0..={MAX_COORD}, got [{x}, {y}]"
            )));
        }
        out.push([x as i32, y as i32]);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mock::{MockPlatform, RecordedAction};

    #[test]
    fn dispatches_all_actions_on_mock() {
        let mock = MockPlatform::new(640, 480);

        let info = dispatch_action(&mock, "platform_info", &json!({})).unwrap();
        assert_eq!(info["screen_width"], 640);

        let shot = dispatch_action(&mock, "screenshot", &json!({})).unwrap();
        assert_eq!(shot["width"], 640);
        assert!(shot["jpeg_b64"].as_str().unwrap().len() > 16);

        let shot_no_b64 =
            dispatch_action(&mock, "screenshot", &json!({"include_base64": false})).unwrap();
        assert_eq!(shot_no_b64["jpeg_b64"], "");

        dispatch_action(
            &mock,
            "click_screen",
            &json!({"x": 120, "y": 240, "button": "right", "double": true}),
        )
        .unwrap();
        dispatch_action(&mock, "move_mouse", &json!({"x": 10, "y": 20})).unwrap();
        dispatch_action(&mock, "scroll", &json!({"direction": "down", "amount": 5})).unwrap();
        dispatch_action(&mock, "type_text", &json!({"text": "hello world"})).unwrap();
        dispatch_action(&mock, "press_key", &json!({"chord": "ctrl+c"})).unwrap();
        let app = dispatch_action(&mock, "open_app", &json!({"target": "firefox"})).unwrap();
        assert_eq!(app["ok"], true);

        let cmd = dispatch_action(
            &mock,
            "run_command",
            &json!({"cmd": "echo hi", "timeout_ms": 999_999}),
        )
        .unwrap();
        assert_eq!(cmd["exit_code"], 0);

        dispatch_action(
            &mock,
            "write_file",
            &json!({"path": "/virtual/notes.txt", "content": "saved"}),
        )
        .unwrap();
        let read = dispatch_action(
            &mock,
            "read_file",
            &json!({"path": "/virtual/notes.txt", "max_bytes": 100}),
        )
        .unwrap();
        assert_eq!(read["content"], "saved");

        let list = dispatch_action(&mock, "list_dir", &json!({"path": "/virtual"})).unwrap();
        assert_eq!(list["entries"][0]["name"], "notes.txt");

        dispatch_action(&mock, "clipboard_set", &json!({"text": "clip-data"})).unwrap();
        let clip = dispatch_action(&mock, "clipboard_get", &json!({})).unwrap();
        assert_eq!(clip["text"], "clip-data");

        let recorded = mock.recorded_actions();
        assert!(recorded.contains(&RecordedAction::Click {
            x: 120,
            y: 240,
            button: MouseButton::Right,
            double: true,
        }));
        // timeout_ms must be capped to 60_000 before reaching the backend.
        assert!(recorded.contains(&RecordedAction::RunCommand {
            cmd: "echo hi".into(),
            timeout_ms: 60_000,
        }));
    }

    #[test]
    fn rejects_unknown_action_and_invalid_args() {
        let mock = MockPlatform::new(640, 480);

        assert!(matches!(
            dispatch_action(&mock, "explode", &json!({})),
            Err(PlatformError::UnknownAction(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "click_screen", &json!({"x": -1, "y": 10})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "click_screen", &json!({"x": 100_000, "y": 10})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "scroll", &json!({"direction": "up", "amount": 0})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "scroll", &json!({"direction": "diagonal", "amount": 2})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "click_screen", &json!({"x": 10, "y": 10, "button": "turbo"})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "run_command", &json!({"cmd": "ls", "timeout_ms": -5})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "read_file", &json!({"path": "/virtual/.env"})),
            Err(PlatformError::SensitivePathBlocked(_))
        ));
    }

    #[test]
    fn dispatches_drag_draw_windows_and_apps_on_mock() {
        use crate::{AppEntry, WindowInfo};

        let mock = MockPlatform::new(800, 600);
        mock.set_windows(vec![
            WindowInfo {
                id: "101".into(),
                title: "Untitled - Notepad".into(),
                app: "notepad.exe".into(),
                is_foreground: true,
            },
            WindowInfo {
                id: "202".into(),
                title: "Canvas - Paint".into(),
                app: "mspaint.exe".into(),
                is_foreground: false,
            },
        ]);
        mock.set_apps(vec![
            AppEntry {
                name: "Paint".into(),
                target: "mspaint".into(),
                source: "builtin".into(),
            },
            AppEntry {
                name: "Painter Pro".into(),
                target: "C:\\Apps\\Painter.lnk".into(),
                source: "start_menu".into(),
            },
        ]);

        let drag = dispatch_action(
            &mock,
            "drag_mouse",
            &json!({"x1": 10, "y1": 20, "x2": 300, "y2": 400, "button": "left", "steps": 15}),
        )
        .unwrap();
        assert_eq!(drag["steps"], 15);

        let draw = dispatch_action(
            &mock,
            "draw_path",
            &json!({"points": [[0, 0], [100, 50], [200, 100]], "steps_per_segment": 6}),
        )
        .unwrap();
        assert_eq!(draw["points"], 3);

        let listed = dispatch_action(&mock, "list_windows", &json!({})).unwrap();
        assert_eq!(listed["windows"].as_array().unwrap().len(), 2);

        let focused =
            dispatch_action(&mock, "focus_window", &json!({"title_query": "paint"})).unwrap();
        assert_eq!(focused["id"], "202");
        assert_eq!(focused["is_foreground"], true);

        let apps = dispatch_action(&mock, "list_apps", &json!({"query": "paint"})).unwrap();
        assert_eq!(apps["apps"][0]["name"], "Paint");
        assert_eq!(apps["apps"][1]["name"], "Painter Pro");

        let all_apps = dispatch_action(&mock, "list_apps", &json!({})).unwrap();
        assert_eq!(all_apps["apps"].as_array().unwrap().len(), 2);

        let recorded = mock.recorded_actions();
        assert!(recorded.contains(&RecordedAction::DragMouse {
            x1: 10,
            y1: 20,
            x2: 300,
            y2: 400,
            button: MouseButton::Left,
            steps: 15,
        }));
        assert!(recorded.contains(&RecordedAction::DrawPath {
            points: vec![[0, 0], [100, 50], [200, 100]],
            button: MouseButton::Left,
            steps_per_segment: 6,
        }));
    }

    #[test]
    fn rejects_invalid_drag_draw_window_and_app_args() {
        let mock = MockPlatform::new(800, 600);

        // Coords out of range
        assert!(matches!(
            dispatch_action(
                &mock,
                "drag_mouse",
                &json!({"x1": -1, "y1": 0, "x2": 10, "y2": 10})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(
                &mock,
                "drag_mouse",
                &json!({"x1": 0, "y1": 0, "x2": 32_768, "y2": 10})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        // Steps out of range
        assert!(matches!(
            dispatch_action(
                &mock,
                "drag_mouse",
                &json!({"x1": 0, "y1": 0, "x2": 10, "y2": 10, "steps": 0})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(
                &mock,
                "drag_mouse",
                &json!({"x1": 0, "y1": 0, "x2": 10, "y2": 10, "steps": 201})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        // Too few / too many points
        assert!(matches!(
            dispatch_action(&mock, "draw_path", &json!({"points": [[10, 10]]})),
            Err(PlatformError::InvalidArg(_))
        ));
        let too_many: Vec<[i32; 2]> = (0..501).map(|i| [i, i]).collect();
        assert!(matches!(
            dispatch_action(&mock, "draw_path", &json!({"points": too_many})),
            Err(PlatformError::InvalidArg(_))
        ));
        // Bad point coord & steps
        assert!(matches!(
            dispatch_action(
                &mock,
                "draw_path",
                &json!({"points": [[0, 0], [40_000, 10]]})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(
                &mock,
                "draw_path",
                &json!({"points": [[0, 0], [10, 10]], "steps_per_segment": 250})
            ),
            Err(PlatformError::InvalidArg(_))
        ));
        // Empty / missing focus_window query
        assert!(matches!(
            dispatch_action(&mock, "focus_window", &json!({"query": "   "})),
            Err(PlatformError::InvalidArg(_))
        ));
        assert!(matches!(
            dispatch_action(&mock, "focus_window", &json!({"query": "missing"})),
            Err(PlatformError::InvalidArg(_))
        ));
        // Null byte in list_apps query
        assert!(matches!(
            dispatch_action(&mock, "list_apps", &json!({"query": "a\0b"})),
            Err(PlatformError::InvalidArg(_))
        ));
    }
}
