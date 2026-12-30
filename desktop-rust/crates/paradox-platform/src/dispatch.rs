//! Validated JSON RPC dispatcher routing action names to a [`PlatformBackend`].

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::command::{DEFAULT_CMD_TIMEOUT_MS, MAX_CMD_TIMEOUT_MS};
use crate::{MouseButton, PlatformBackend, PlatformError, ScrollDir};

const MAX_COORD: i64 = 32_767;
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
        "click_screen" => {
            let obj = require_obj(args)?;
            let x = require_coord(obj, "x")?;
            let y = require_coord(obj, "y")?;
            let button = parse_button(obj.get("button"))?;
            let double = optional_bool(obj, "double", false)?;
            backend.click(x, y, button, double)?;
            Ok(json!({
                "ok": true,
                "x": x,
                "y": y,
                "button": button,
                "double": double,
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
            backend.type_text(text)?;
            Ok(json!({
                "ok": true,
                "chars": text.chars().count(),
            }))
        }
        "press_key" => {
            let obj = require_obj(args)?;
            let chord = obj
                .get("chord")
                .or_else(|| obj.get("key"))
                .and_then(Value::as_str)
                .ok_or_else(|| PlatformError::InvalidArg("missing 'chord' string".into()))?;
            validate_bounded_nonempty(chord, "chord", MAX_KEY_BYTES)?;
            backend.press_key(chord)?;
            Ok(json!({
                "ok": true,
                "chord": chord,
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
}
