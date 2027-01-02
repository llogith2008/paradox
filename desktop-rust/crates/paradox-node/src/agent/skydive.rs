//! Role 2+3: Native Rust Two-Brain SkydiveCursorAgent running directly against `PlatformBackend`.
//!
//! Transaction loop: `Observe -> Single Act -> Verify Outcome (ROI/window/UIA) -> Decide`.
//! Enforces an idempotency lock over committed sends (`type!`, `Enter`, `Send` clicks) so
//! WhatsApp/chat apps never receive duplicate messages, and logs every step to `TraceLogger`.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use paradox_platform::{
    compute_action_diff_rgb, prepare_vlm_frame_with_diff_rgb, MouseButton, PlatformBackend,
    ScrollDir, UiElementInfo,
};
use paradox_proto::ril::parse_ril_command;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::agent::action_guard::{
    is_committing_action, verify_action_outcome, IdempotencyLedger,
};
use crate::agent::host_router::extract_app_from_goal;
use crate::agent::router::TwoBrainRouter;
use crate::agent::trace_log::TraceLogger;
use crate::agent::verifier::{
    build_coordinator_prompt, check_goal_satisfied_by_probes, collect_goal_probes,
    parse_coordinator_json, should_run_coordinator_vlm,
};
use crate::agent::vlm_client::VisionTier;

const VLM_MAX_W: u32 = 1280;
const VLM_MAX_H: u32 = 720;
const VLM_JPEG_QUALITY: u8 = 72;
const CLICK_ROI_RADIUS_NORM: i64 = 80;
const REPEAT_CLICK_RADIUS_NORM: i64 = 28;
const REPEAT_CLICK_MAX_TOTAL: usize = 3;

/// Real-time local cursor overlay event emitted straight to `CursorOverlayHandle`.
#[derive(Debug, Clone)]
pub enum OverlayEvent {
    Move { x: i32, y: i32, label: String },
    Click { x: i32, y: i32, label: String },
    Trail { points: Vec<[i32; 2]>, label: String },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StepRecord {
    pub step: usize,
    pub tier: String,
    pub detail: String,
    pub changed: bool,
    pub verdict: String,
    pub roi_pct: Option<u32>,
    pub latency_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SkydiveReport {
    pub ok: bool,
    pub done: bool,
    pub cancelled: bool,
    pub summary: String,
    pub fast_steps: u32,
    pub expert_steps: u32,
    pub audit_passed: Option<bool>,
    pub steps: Vec<StepRecord>,
}

/// Closed-loop local desktop cursor controller with single-act verification, ROI diff boxes,
/// pinned idempotency ledger, post-commit Expert verification, and rotating trace logs.
pub struct SkydiveCursorAgent {
    platform: Arc<dyn PlatformBackend>,
    router: Arc<TwoBrainRouter>,
    logger: Option<Arc<TraceLogger>>,
}

impl SkydiveCursorAgent {
    pub fn new(platform: Arc<dyn PlatformBackend>, router: Arc<TwoBrainRouter>) -> Self {
        Self {
            platform,
            router,
            logger: None,
        }
    }

    pub fn with_logger(mut self, logger: Arc<TraceLogger>) -> Self {
        self.logger = Some(logger);
        self
    }

    fn log(&self, event: &str, data: Value) {
        if let Some(logger) = &self.logger {
            logger.record(event, data);
        }
    }

    fn norm_to_px(norm: i64, size: u32) -> i32 {
        let s = size.max(1) as i64;
        ((norm.clamp(0, 1000) * s) / 1000).clamp(0, s - 1) as i32
    }

    fn active_window_label(&self) -> String {
        self.platform
            .list_windows()
            .ok()
            .and_then(|wins| wins.into_iter().find(|w| w.is_foreground))
            .map(|w| format!("{} ({})", w.title, w.app))
            .unwrap_or_default()
    }

    fn active_window_matches(active_win: &str, app_name: &str) -> bool {
        let aw = active_win.to_ascii_lowercase();
        let q = app_name.to_ascii_lowercase();
        if q == "mspaint" {
            aw.contains("paint")
        } else if q == "ms-settings:" {
            aw.contains("settings")
        } else {
            aw.contains(&q)
        }
    }

    fn ui_hint(elems: &[UiElementInfo]) -> String {
        elems
            .iter()
            .enumerate()
            .take(60)
            .map(|(i, e)| {
                let cx = (e.norm_rect[0] + e.norm_rect[2]) / 2;
                let cy = (e.norm_rect[1] + e.norm_rect[3]) / 2;
                format!("[{}]{}@({cx},{cy})", i + 1, e.name.trim())
            })
            .collect::<Vec<_>>()
            .join(", ")
    }

    fn click_target_label(tool: &str, args: &Value, elems: &[UiElementInfo]) -> Option<String> {
        match tool {
            "CLICK_ID" => {
                let cid = args["id"].as_u64().unwrap_or(0) as usize;
                elems
                    .get(cid.saturating_sub(1))
                    .map(|e| e.name.trim().to_string())
            }
            "CLICK_UI" => args["name"].as_str().map(|s| s.trim().to_string()),
            _ => None,
        }
    }

    fn count_nearby_clicks(clicks: &[(i64, i64)], pt: (i64, i64), radius: i64) -> usize {
        let r2 = radius * radius;
        clicks
            .iter()
            .filter(|(cx, cy)| {
                let dx = cx - pt.0;
                let dy = cy - pt.1;
                dx * dx + dy * dy <= r2
            })
            .count()
    }

    fn extract_ril_bodies(text: &str) -> Vec<&str> {
        let mut out = Vec::new();
        let mut rest = text;
        while let Some(o) = rest.find('«') {
            let after = &rest[o + '«'.len_utf8()..];
            if let Some(c) = after.find('»') {
                let body = after[..c].trim();
                if !body.is_empty() {
                    out.push(body);
                }
                rest = &after[c + '»'.len_utf8()..];
            } else {
                break;
            }
        }
        out
    }

    fn extract_action_bodies(text: &str) -> Vec<String> {
        let guillemet = Self::extract_ril_bodies(text);
        if !guillemet.is_empty() {
            return guillemet.into_iter().map(String::from).collect();
        }
        // Fallback: accept bare RIL lines when a model drops `«»` guillemets.
        let mut out = Vec::new();
        for raw in text.lines() {
            let line = raw
                .trim()
                .trim_start_matches(['-', '*', '•', '`'])
                .trim_end_matches('`')
                .trim();
            if line.is_empty() {
                continue;
            }
            if parse_ril_command(line).is_some() {
                out.push(line.to_string());
                if out.len() >= 2 {
                    break;
                }
            }
        }
        out
    }

    fn app_shortcut_hint(active_win: &str, goal: &str) -> &'static str {
        let aw = active_win.to_ascii_lowercase();
        let g = goal.to_ascii_lowercase();
        if aw.contains("apple music") || aw.contains("spotify") || g.contains("song") || g.contains("music") {
            "\nApp shortcut hint: in Apple Music/Spotify, press «key ctrl+f» to focus search, «type! \"song\"», or «key space» to play/pause."
        } else if aw.contains("whatsapp") || g.contains("whatsapp") {
            "\nApp shortcut hint: in WhatsApp, press «key ctrl+f» to search chats, click the contact, then «type! \"message\"» to send ONCE."
        } else if aw.contains("settings") {
            "\nApp shortcut hint: in Windows Settings, press «key ctrl+f» to search settings directly."
        } else if aw.contains("calculator") || g.contains("calculat") {
            "\nApp shortcut hint: in Calculator, DO NOT click 'Keep on top' or 'Maximize' — prefer «type! \"25+17\"» directly (or «click_id N» on keypad buttons)."
        } else if aw.contains("powerpoint") || g.contains("slide") || g.contains("presentation") {
            "\nApp shortcut hint: in PowerPoint, use «key ctrl+m» for a new slide, «key f5» for slideshow, «key ctrl+s» to save, or «key ctrl+a» then «type ...»."
        } else if g.contains("alt+space") || g.contains("alt +space") || g.contains("alt space") || g.contains("launcher") {
            "\nApp shortcut hint: when using Alt+Space launcher (PowerToys Run/Search), type the app name and press «key enter» immediately — do NOT repeatedly click the result row."
        } else if aw.contains("chrome") || aw.contains("edge") || aw.contains("firefox") {
            "\nApp shortcut hint: in browsers, press «key ctrl+l» for the address bar, «key ctrl+t» for a new tab, «key ctrl+w» to close a tab, or «key ctrl+r» to refresh."
        } else if aw.contains("notepad") || aw.contains("word") {
            "\nApp shortcut hint: in editors, use «key ctrl+a» to select all, «key ctrl+c»/«key ctrl+v» to copy/paste, «key ctrl+z» to undo, and «key ctrl+s» to save."
        } else if aw.contains("paint") || g.contains("paint") || g.contains("draw") {
            "\nApp shortcut hint: in MS Paint, select a shape/color via «click_id N» first (e.g. Rectangle/Triangle/Red), then «draw x1,y1 x2,y2 ...» on the white canvas."
        } else {
            ""
        }
    }

    fn parse_audit_json(text: &str) -> Option<(bool, String, String)> {
        let start = text.find('{')?;
        let end = text.rfind('}')?;
        if end <= start {
            return None;
        }
        let v: Value = serde_json::from_str(&text[start..=end]).ok()?;
        let pass = v.get("pass")?.as_bool()?;
        let observed = v
            .get("observed")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let missing = v
            .get("missing")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        Some((pass, observed, missing))
    }

    fn parse_commit_json(text: &str) -> Option<(bool, String, String)> {
        let start = text.find('{')?;
        let end = text.rfind('}')?;
        if end <= start {
            return None;
        }
        let v: Value = serde_json::from_str(&text[start..=end]).ok()?;
        let sent = v.get("sent")?.as_bool()?;
        let observed = v
            .get("observed")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let missing = v
            .get("missing")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        Some((sent, observed, missing))
    }

    #[allow(clippy::too_many_arguments)]
    fn build_prompt(
        goal: &str,
        w: u32,
        h: u32,
        step_idx: usize,
        max_steps: usize,
        active_window: &str,
        ui_hint: &str,
        committed_summary: &str,
        last_verdict: &str,
        context_block: &str,
        history: &[StepRecord],
        stall_note: &str,
    ) -> String {
        let hist: String = history
            .iter()
            .rev()
            .take(6)
            .rev()
            .map(|r| format!("{}. {} -> {}", r.step, r.detail, r.verdict))
            .collect::<Vec<_>>()
            .join("\n");
        let win_line = if active_window.is_empty() {
            String::new()
        } else {
            format!("\nActive window: {active_window}")
        };
        let has_ui = !ui_hint.is_empty();
        let ui_line = if has_ui {
            format!("\nDetected numbered UI boxes drawn on image ([id]Name@(x,y)): {ui_hint}")
        } else {
            "\nNOTE: UIA detected 0 boxes on this frame — DO NOT emit «click_id N»! Use raw «click x,y», «open App», «focus \"App\"», or keyboard shortcuts.".into()
        };
        let click_rule = if has_ui {
            "2. Colored numbered boxes [N] are drawn on the screenshot. PREFER «click_id N», «dclick_id N», «open App», or «focus \"App\"» over raw x,y."
        } else {
            "2. No [N] boxes exist on this frame — use exact visual «click x,y», «open App», «focus \"App\"», or keyboard shortcuts («key ctrl+f», «key space»)."
        };
        let ctx_line = if context_block.trim().is_empty() {
            String::new()
        } else {
            format!("\nWorking memory:\n{context_block}")
        };
        let shortcut_line = Self::app_shortcut_hint(active_window, goal);
        let committed_line = if committed_summary.is_empty() {
            String::new()
        } else {
            format!("\nCOMMITTED EFFECTS (DO NOT REPEAT): {committed_summary}")
        };
        let verdict_line = if last_verdict.is_empty() {
            String::new()
        } else {
            format!("\nLAST ACTION VERDICT: {last_verdict} (cyan box marks exact changed region if any)")
        };
        let note_line = if stall_note.is_empty() {
            String::new()
        } else {
            format!("\n{stall_note}")
        };
        format!(
            "You are PARADOX Skydive, a local native Rust computer-use agent on {}.\n\
             Screen {w}x{h} | step {step_idx}/{max_steps} | axes: x=0..1000 LEFT→RIGHT, y=0..1000 TOP→BOTTOM (smaller y is HIGHER){win_line}{ui_line}{shortcut_line}{committed_line}{verdict_line}{ctx_line}\n\
             Goal: {goal}\n\
             Recent steps:\n{}{note_line}\n\n\
             STRICT EXECUTION RULES:\n\
             1. Reply with EXACTLY 1 PARADOX-RIL action per turn (multiple strokes allowed ONLY for «draw»/«drag»).\n\
             {click_rule}\n\
             3. If LAST ACTION VERDICT is NO_EFFECT or FOCUS_ONLY, the button action did NOT complete — adapt your next click/shortcut.\n\
             4. NEVER press Enter or click Send after «type!», and NEVER re-type text listed under COMMITTED EFFECTS.\n\
             5. Output ONLY the single «...» command (NO explanation prose). NEVER click the PARADOX icon/orb in the corner — you are already running.\n\
             Commands: «click_id 9» «dclick_id 12» «click_ui \"Name\"» «click 500,300» «dclick 420,380» «drag 300,400 600,400» \
             «draw 300,500 500,500 500,700 300,700 300,500» «type \"text\"» «type! \"text then Enter\"» «key ctrl+f» \
             «scroll down 3» «focus \"Paint\"» «open Notepad» «done \"what is visibly confirmed\"»\n\
             Never output «done» in the same reply as actions.",
            std::env::consts::OS,
            if hist.is_empty() { "(nothing yet)" } else { &hist }
        )
    }

    fn execute_step<G>(
        &self,
        tool: &str,
        args: &Value,
        w: u32,
        h: u32,
        elems: &[UiElementInfo],
        on_overlay: &mut G,
    ) -> Result<(String, Option<(i64, i64)>, bool), String>
    where
        G: FnMut(OverlayEvent),
    {
        match tool {
            "CLICK_SCREEN" => {
                let x = args["x"].as_i64().unwrap_or(0);
                let y = args["y"].as_i64().unwrap_or(0);
                if !(0..=1000).contains(&x) || !(0..=1000).contains(&y) {
                    return Err(format!(
                        "axis out of range ({x},{y}) — normalized coordinates must be 0..1000"
                    ));
                }
                let btn = match args["button"].as_str().unwrap_or("left") {
                    "right" => MouseButton::Right,
                    "middle" => MouseButton::Middle,
                    _ => MouseButton::Left,
                };
                let dbl = args["double"].as_bool().unwrap_or(false);
                let px = Self::norm_to_px(x, w);
                let py = Self::norm_to_px(y, h);
                on_overlay(OverlayEvent::Click {
                    x: px,
                    y: py,
                    label: if dbl { "DCLICK" } else { "CLICK" }.into(),
                });
                self.platform
                    .click_fast(px, py, btn, dbl, true)
                    .map_err(|e| e.to_string())?;
                Ok((
                    format!("{} {x},{y}", if dbl { "dclick" } else { "click" }),
                    Some((x, y)),
                    false,
                ))
            }
            "CLICK_ID" => {
                let cid = args["id"].as_u64().unwrap_or(0) as usize;
                let dbl = args["double"].as_bool().unwrap_or(false);
                let el = elems
                    .get(cid.saturating_sub(1))
                    .ok_or_else(|| format!("invalid click_id [{cid}]"))?;
                let cx = ((el.norm_rect[0] + el.norm_rect[2]) / 2) as i64;
                let cy = ((el.norm_rect[1] + el.norm_rect[3]) / 2) as i64;
                let px = Self::norm_to_px(cx, w);
                let py = Self::norm_to_px(cy, h);
                on_overlay(OverlayEvent::Click {
                    x: px,
                    y: py,
                    label: format!("[{cid}]"),
                });
                self.platform
                    .click_fast(px, py, MouseButton::Left, dbl, true)
                    .map_err(|e| e.to_string())?;
                Ok((
                    format!(
                        "{} [{cid}] \"{}\" @{cx},{cy}",
                        if dbl { "dclick_id" } else { "click_id" },
                        el.name.trim()
                    ),
                    Some((cx, cy)),
                    false,
                ))
            }
            "CLICK_UI" => {
                let name = args["name"].as_str().unwrap_or("");
                let el = self
                    .platform
                    .click_ui(name, MouseButton::Left, false)
                    .map_err(|e| e.to_string())?;
                let cx = ((el.norm_rect[0] + el.norm_rect[2]) / 2) as i64;
                let cy = ((el.norm_rect[1] + el.norm_rect[3]) / 2) as i64;
                on_overlay(OverlayEvent::Click {
                    x: Self::norm_to_px(cx, w),
                    y: Self::norm_to_px(cy, h),
                    label: el.name.trim().chars().take(16).collect(),
                });
                Ok((format!("click_ui \"{}\"", el.name.trim()), Some((cx, cy)), false))
            }
            "MOVE_MOUSE" => {
                let x = args["x"].as_i64().unwrap_or(0);
                let y = args["y"].as_i64().unwrap_or(0);
                let px = Self::norm_to_px(x, w);
                let py = Self::norm_to_px(y, h);
                on_overlay(OverlayEvent::Move {
                    x: px,
                    y: py,
                    label: "MOVE".into(),
                });
                self.platform
                    .move_mouse(px, py)
                    .map_err(|e| e.to_string())?;
                Ok((format!("move {x},{y}"), None, false))
            }
            "DRAG_MOUSE" => {
                let x1 = args["x1"].as_i64().unwrap_or(0);
                let y1 = args["y1"].as_i64().unwrap_or(0);
                let x2 = args["x2"].as_i64().unwrap_or(0);
                let y2 = args["y2"].as_i64().unwrap_or(0);
                let px1 = Self::norm_to_px(x1, w);
                let py1 = Self::norm_to_px(y1, h);
                let px2 = Self::norm_to_px(x2, w);
                let py2 = Self::norm_to_px(y2, h);
                on_overlay(OverlayEvent::Trail {
                    points: vec![[px1, py1], [px2, py2]],
                    label: "DRAG".into(),
                });
                self.platform
                    .drag_mouse(px1, py1, px2, py2, MouseButton::Left, 14)
                    .map_err(|e| e.to_string())?;
                Ok((format!("drag {x1},{y1}→{x2},{y2}"), None, false))
            }
            "DRAW_PATH" => {
                let arr = args["points"].as_array().ok_or("missing draw points")?;
                let mut pts_norm = Vec::with_capacity(arr.len());
                let mut pts_px = Vec::with_capacity(arr.len());
                for p in arr {
                    let x = p[0].as_i64().unwrap_or(0);
                    let y = p[1].as_i64().unwrap_or(0);
                    pts_norm.push((x, y));
                    pts_px.push([Self::norm_to_px(x, w), Self::norm_to_px(y, h)]);
                }
                on_overlay(OverlayEvent::Trail {
                    points: pts_px.clone(),
                    label: "DRAW".into(),
                });
                self.platform
                    .draw_path(&pts_px, MouseButton::Left, 10)
                    .map_err(|e| e.to_string())?;
                let (min_x, max_x) = pts_norm
                    .iter()
                    .fold((1000, 0), |a, p| (a.0.min(p.0), a.1.max(p.0)));
                let (min_y, max_y) = pts_norm
                    .iter()
                    .fold((1000, 0), |a, p| (a.0.min(p.1), a.1.max(p.1)));
                Ok((
                    format!("draw bbox=({min_x},{min_y}..{max_x},{max_y})"),
                    None,
                    false,
                ))
            }
            "TYPE_TEXT" => {
                let text = args["text"].as_str().unwrap_or("");
                let press_enter = args["press_enter"].as_bool().unwrap_or(false);
                self.platform.type_text(text).map_err(|e| e.to_string())?;
                if press_enter {
                    // Give omnibox/Search/Electron inputs a moment to register all typed characters before Enter.
                    std::thread::sleep(Duration::from_millis(90));
                    self.platform.press_key("enter").map_err(|e| e.to_string())?;
                }
                Ok((
                    format!(
                        "type{} \"{}\"",
                        if press_enter { "!" } else { "" },
                        text.chars().take(48).collect::<String>()
                    ),
                    None,
                    false,
                ))
            }
            "PRESS_KEY" => {
                let k = args["key"].as_str().unwrap_or("");
                self.platform.press_key(k).map_err(|e| e.to_string())?;
                Ok((format!("key {k}"), None, false))
            }
            "SCROLL" => {
                let dir = match args["direction"].as_str().unwrap_or("down") {
                    "up" => ScrollDir::Up,
                    "left" => ScrollDir::Left,
                    "right" => ScrollDir::Right,
                    _ => ScrollDir::Down,
                };
                let n = args["clicks"].as_i64().unwrap_or(3) as i32;
                self.platform.scroll(dir, n).map_err(|e| e.to_string())?;
                Ok((format!("scroll {dir:?} {n}"), None, false))
            }
            "FOCUS_WINDOW" => {
                let q = args["title_query"].as_str().unwrap_or("");
                self.platform.focus_window(q).map_err(|e| e.to_string())?;
                Ok((format!("focus \"{q}\""), None, true))
            }
            "OPEN_APP" => {
                let raw = args["app_name"].as_str().unwrap_or("").trim();
                let stripped = raw
                    .strip_prefix("App ")
                    .or_else(|| raw.strip_prefix("app "))
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .unwrap_or(raw);
                let target = if matches!(
                    stripped.to_ascii_lowercase().as_str(),
                    "settings" | "setting" | "windows settings" | "system settings"
                ) {
                    "ms-settings:"
                } else {
                    stripped
                };
                self.platform.open_app(target).map_err(|e| e.to_string())?;
                Ok((format!("open \"{target}\""), None, true))
            }
            "WAIT_SETTLE" => {
                let ms = args["ms"].as_u64().unwrap_or(250).min(2000);
                std::thread::sleep(Duration::from_millis(ms));
                Ok((format!("wait {ms}ms"), None, false))
            }
            other => Err(format!("unsupported RIL tool '{other}'")),
        }
    }

    async fn settle_capture(
        &self,
        width: u32,
        height: u32,
        prev_rgb: &[u8],
        click_norm: Option<(i64, i64)>,
        launched_or_committing: bool,
        cancel: &AtomicBool,
    ) -> Option<(paradox_platform::CapturedFrame, paradox_platform::ActionDiffReport)> {
        let max_wait = if launched_or_committing {
            Duration::from_millis(1200)
        } else {
            Duration::from_millis(850)
        };
        let step_wait = Duration::from_millis(180);
        let mut waited = Duration::ZERO;
        let mut last = None;
        while waited < max_wait {
            if cancel.load(Ordering::Acquire) {
                return None;
            }
            tokio::time::sleep(step_wait).await;
            waited += step_wait;
            if let Ok(next_f) = self.platform.capture_screen() {
                let diff = compute_action_diff_rgb(
                    width.min(next_f.width),
                    height.min(next_f.height),
                    prev_rgb,
                    &next_f.raw_rgb,
                    click_norm,
                    CLICK_ROI_RADIUS_NORM,
                );
                let hit = click_norm
                    .and_then(|_| diff.local_roi_ratio)
                    .map(|r| r >= 0.008)
                    .unwrap_or(diff.global_changed_ratio >= 0.006);
                last = Some((next_f, diff));
                if hit && (!launched_or_committing || waited >= Duration::from_millis(450)) {
                    return last;
                }
            }
        }
        last
    }

    async fn verify_commit_on_screen(
        &self,
        goal: &str,
        committed_summary: &str,
        frame: &paradox_platform::CapturedFrame,
        active_win: &str,
    ) -> Option<(bool, String, String)> {
        let prompt = format!(
            "You are a STRICT commit verifier. Goal: {goal}\n\
             Already dispatched: {committed_summary}\n\
             Active window: {active_win}\n\
             Check the screenshot: did that message/text/command visibly appear as SENT or submitted (e.g., message bubble in chat, cleared input box, or updated view)?\n\
             Reply ONLY JSON: {{\"sent\": true/false, \"observed\": \"...\", \"missing\": \"...\"}}"
        );
        let jpeg = prepare_vlm_frame_with_diff_rgb(
            frame.width,
            frame.height,
            &frame.raw_rgb,
            &[],
            None,
            VLM_MAX_W,
            VLM_MAX_H,
            VLM_JPEG_QUALITY,
        )
        .map(|(b, _, _)| b)
        .unwrap_or_else(|_| frame.jpeg_bytes.clone());
        let resp = self
            .router
            .analyze_image(&prompt, &jpeg, VisionTier::Expert)
            .await
            .ok()?;
        Self::parse_commit_json(&resp.text)
    }

    pub async fn run_goal<F>(
        &self,
        goal: &str,
        max_steps: usize,
        on_progress: F,
    ) -> SkydiveReport
    where
        F: FnMut(String, usize, usize),
    {
        let cancel = Arc::new(AtomicBool::new(false));
        self.run_goal_with_hooks(goal, max_steps, cancel, on_progress, |_| {})
            .await
    }

    pub async fn run_goal_with_hooks<F, G>(
        &self,
        goal: &str,
        max_steps: usize,
        cancel: Arc<AtomicBool>,
        on_progress: F,
        on_overlay: G,
    ) -> SkydiveReport
    where
        F: FnMut(String, usize, usize),
        G: FnMut(OverlayEvent),
    {
        self.run_goal_with_context(goal, max_steps, cancel, "", None, on_progress, on_overlay)
            .await
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn run_goal_with_context<F, G>(
        &self,
        goal: &str,
        max_steps: usize,
        cancel: Arc<AtomicBool>,
        context_block: &str,
        preferred_app: Option<&str>,
        mut on_progress: F,
        mut on_overlay: G,
    ) -> SkydiveReport
    where
        F: FnMut(String, usize, usize),
        G: FnMut(OverlayEvent),
    {
        let clamped = max_steps.clamp(1, 24);
        let wants_canvas = {
            let low = goal.to_ascii_lowercase();
            ["draw", "paint", "sketch", "house", "emoji", "smiley", "simly", "canvas", "colou"]
                .iter()
                .any(|k| low.contains(k))
        };

        let mut active_win = self.active_window_label();
        let mut pre_launched = false;

        let target_app = extract_app_from_goal(goal)
            .or_else(|| preferred_app.map(String::from));
        if let Some(app_name) = target_app {
            if !Self::active_window_matches(&active_win, &app_name) {
                if self.platform.focus_window(&app_name).is_ok() {
                    on_progress(format!("Pre-focus: \"{app_name}\""), 0, clamped);
                    pre_launched = true;
                    tokio::time::sleep(Duration::from_millis(450)).await;
                } else if self.platform.open_app(&app_name).is_ok() {
                    on_progress(format!("Pre-launch: \"{app_name}\""), 0, clamped);
                    pre_launched = true;
                    tokio::time::sleep(Duration::from_millis(1200)).await;
                }
                active_win = self.active_window_label();
            }
        }

        if cancel.load(Ordering::Acquire) {
            return SkydiveReport {
                ok: false,
                done: false,
                cancelled: true,
                summary: "Cancelled by user.".into(),
                fast_steps: 0,
                expert_steps: 0,
                audit_passed: None,
                steps: Vec::new(),
            };
        }

        let before_goal_probes = collect_goal_probes(goal).await;

        let mut frame = match self.platform.capture_screen() {
            Ok(f) => f,
            Err(e) => {
                return SkydiveReport {
                    ok: false,
                    done: false,
                    cancelled: false,
                    summary: format!("capture failed: {e}"),
                    fast_steps: 0,
                    expert_steps: 0,
                    audit_passed: None,
                    steps: Vec::new(),
                };
            }
        };
        let mut elems = self.platform.inspect_ui(80).unwrap_or_default();
        let mut history: Vec<StepRecord> = Vec::new();
        let mut all_clicks: Vec<(i64, i64)> = Vec::new();
        let mut ledger = IdempotencyLedger::new();
        let mut no_change_streak = 0u32;
        let mut changed_steps = u32::from(pre_launched);
        let mut escalate_next = false;
        let mut expert_override_once = false;
        let mut audit_rejects = 0u32;
        let mut stall_note = String::new();
        let mut last_verdict_str = String::new();
        let mut last_diff_box: Option<[i32; 4]> = None;
        let mut fast_steps = 0u32;
        let mut expert_steps = 0u32;

        self.log(
            "skydive_start",
            json!({"goal": goal, "max_steps": clamped, "active_win": active_win, "pre_launched": pre_launched}),
        );

        for step_idx in 1..=clamped {
            ledger.advance_step(step_idx);
            if cancel.load(Ordering::Acquire) {
                return SkydiveReport {
                    ok: false,
                    done: false,
                    cancelled: true,
                    summary: format!("Stopped by user after {} step(s).", history.len()),
                    fast_steps,
                    expert_steps,
                    audit_passed: None,
                    steps: history,
                };
            }

            let use_expert = escalate_next
                || (wants_canvas && step_idx == 1)
                || no_change_streak >= 1
                || !stall_note.is_empty();
            let tier = if use_expert {
                VisionTier::Expert
            } else {
                VisionTier::Fast
            };
            escalate_next = false;

            let prompt = Self::build_prompt(
                goal,
                frame.width,
                frame.height,
                step_idx,
                clamped,
                &active_win,
                &Self::ui_hint(&elems),
                &ledger.render_pinned_summary(),
                &last_verdict_str,
                context_block,
                &history,
                &stall_note,
            );
            stall_note.clear();

            let vlm_jpeg = prepare_vlm_frame_with_diff_rgb(
                frame.width,
                frame.height,
                &frame.raw_rgb,
                &elems,
                last_diff_box,
                VLM_MAX_W,
                VLM_MAX_H,
                VLM_JPEG_QUALITY,
            )
            .map(|(bytes, _, _)| bytes)
            .unwrap_or_else(|_| frame.jpeg_bytes.clone());

            let resp = match self.router.analyze_image(&prompt, &vlm_jpeg, tier).await {
                Ok(r) => r,
                Err(e) => {
                    return SkydiveReport {
                        ok: false,
                        done: false,
                        cancelled: false,
                        summary: format!("vision error: {e}"),
                        fast_steps,
                        expert_steps,
                        audit_passed: None,
                        steps: history,
                    };
                }
            };

            if cancel.load(Ordering::Acquire) {
                return SkydiveReport {
                    ok: false,
                    done: false,
                    cancelled: true,
                    summary: format!("Stopped by user after {} step(s).", history.len()),
                    fast_steps,
                    expert_steps,
                    audit_passed: None,
                    steps: history,
                };
            }

            let mut actions = Vec::new();
            let mut done_claim: Option<String> = None;
            for body in Self::extract_action_bodies(&resp.text) {
                if let Some(step) = parse_ril_command(&body) {
                    if step.tool == "DONE" {
                        done_claim = Some(
                            step.args["summary"]
                                .as_str()
                                .unwrap_or("completed")
                                .to_string(),
                        );
                        break;
                    }
                    actions.push(step);
                }
            }

            if actions.is_empty() && done_claim.is_some() {
                let claim = done_claim.unwrap_or_default();
                if changed_steps == 0 && audit_rejects < 1 {
                    audit_rejects += 1;
                    stall_note =
                        "VERIFICATION REJECTED: 0 actions produced a verified screen change yet."
                            .into();
                    continue;
                }
                let audit_prompt = format!(
                    "You are a STRICT visual QA auditor. Goal: {goal}\nClaimed: {claim}\n\
                     Active window: {active_win}\n\
                     Committed effects: {}\n\
                     Verify strictly (drawing orientation/no stray lines, media Pause icon, sent message, active app).\n\
                     Reply ONLY JSON: {{\"pass\": true/false, \"observed\": \"...\", \"missing\": \"...\"}}",
                    ledger.render_pinned_summary()
                );
                let audit_jpeg = prepare_vlm_frame_with_diff_rgb(
                    frame.width,
                    frame.height,
                    &frame.raw_rgb,
                    &[],
                    last_diff_box,
                    VLM_MAX_W,
                    VLM_MAX_H,
                    VLM_JPEG_QUALITY,
                )
                .map(|(bytes, _, _)| bytes)
                .unwrap_or_else(|_| frame.jpeg_bytes.clone());
                if let Ok(a_resp) = self
                    .router
                    .analyze_image(&audit_prompt, &audit_jpeg, VisionTier::Expert)
                    .await
                {
                    if let Some((pass, obs, miss)) = Self::parse_audit_json(&a_resp.text) {
                        self.log(
                            "qa_audit",
                            json!({"step": step_idx, "pass": pass, "observed": obs, "missing": miss}),
                        );
                        if !pass {
                            if audit_rejects < 2 && step_idx < clamped {
                                audit_rejects += 1;
                                stall_note = format!("VISUAL AUDIT FAILED: {obs}. Fix: {miss}");
                                continue;
                            }
                            return SkydiveReport {
                                ok: false,
                                done: false,
                                cancelled: false,
                                summary: format!("[INCOMPLETE] {obs} {miss}").trim().to_string(),
                                fast_steps,
                                expert_steps,
                                audit_passed: Some(false),
                                steps: history,
                            };
                        }
                        return SkydiveReport {
                            ok: true,
                            done: true,
                            cancelled: false,
                            summary: if obs.is_empty() { claim } else { obs },
                            fast_steps,
                            expert_steps,
                            audit_passed: Some(true),
                            steps: history,
                        };
                    }
                }
                return SkydiveReport {
                    ok: changed_steps > 0,
                    done: changed_steps > 0,
                    cancelled: false,
                    summary: claim,
                    fast_steps,
                    expert_steps,
                    audit_passed: None,
                    steps: history,
                };
            }

            if actions.is_empty() {
                let preview: String = resp.text.chars().take(160).collect();
                self.log(
                    "parse_error",
                    json!({"step": step_idx, "tier": tier.as_str(), "raw_reply": preview}),
                );
                on_progress(
                    format!("Step {step_idx}/{clamped}: [PARSE_ERROR] retrying with Expert"),
                    step_idx,
                    clamped,
                );
                history.push(StepRecord {
                    step: step_idx,
                    tier: tier.as_str().into(),
                    detail: format!(
                        "PARSE_ERROR: {}",
                        resp.text.chars().take(60).collect::<String>()
                    ),
                    changed: false,
                    verdict: "PARSE_ERROR".into(),
                    roi_pct: None,
                    latency_ms: resp.latency_ms,
                });
                stall_note = "Reply format invalid — reply with EXACTLY one action like «click 500,300», «key ctrl+f», or «type! \"text\"».".into();
                escalate_next = true;
                no_change_streak += 1;
                if no_change_streak >= 4 {
                    break;
                }
                continue;
            }

            let before_rgb = frame.raw_rgb.clone();
            let before_w = frame.width;
            let before_h = frame.height;
            let before_win = active_win.clone();
            let before_elems = elems.clone();

            let mut labels = Vec::new();
            let mut step_clicks = Vec::new();
            let mut last_click_norm = None;
            let mut launched_or_committing = false;
            let mut committed_this_step = false;
            let mut blocked_reason: Option<String> = None;
            let mut exec_err: Option<String> = None;

            for act in &actions {
                if cancel.load(Ordering::Acquire) {
                    return SkydiveReport {
                        ok: false,
                        done: false,
                        cancelled: true,
                        summary: format!("Stopped by user after {} step(s).", history.len()),
                        fast_steps,
                        expert_steps,
                        audit_passed: None,
                        steps: history,
                    };
                }
                let target_lbl = Self::click_target_label(&act.tool, &act.args, &elems);
                if let Err(reason) = ledger.check_before_exec(
                    &act.tool,
                    &act.args,
                    target_lbl.as_deref(),
                    expert_override_once,
                ) {
                    blocked_reason = Some(reason);
                    break;
                }
                expert_override_once = false;

                let is_commit = is_committing_action(&act.tool, &act.args, target_lbl.as_deref());
                let is_click = matches!(
                    act.tool.as_str(),
                    "CLICK_SCREEN" | "CLICK_ID" | "CLICK_UI"
                );
                let is_draw_or_drag = matches!(act.tool.as_str(), "DRAW_PATH" | "DRAG_MOUSE");

                match self.execute_step(
                    &act.tool,
                    &act.args,
                    frame.width,
                    frame.height,
                    &elems,
                    &mut on_overlay,
                ) {
                    Ok((lbl, pt, is_launch)) => {
                        ledger.record_executed(
                            step_idx,
                            &act.tool,
                            &act.args,
                            target_lbl.as_deref(),
                        );
                        labels.push(lbl);
                        if let Some(p) = pt {
                            step_clicks.push(p);
                            last_click_norm = Some(p);
                        }
                        if is_launch || is_commit {
                            launched_or_committing = true;
                        }
                        if is_commit {
                            committed_this_step = true;
                        }
                        // Strict single-act verification gate: halt batch immediately after ANY
                        // click, launch, focus, or committing action so we verify effect before acting again!
                        if !is_draw_or_drag && (is_click || is_launch || is_commit) {
                            break;
                        }
                    }
                    Err(e) => {
                        exec_err = Some(e);
                        break;
                    }
                }
            }

            if let Some(err) = exec_err {
                // Recover cleanly from invalid click_id or out-of-range raw-pixel coordinates (e.g. x=1536)!
                if (err.starts_with("invalid click_id") || err.starts_with("axis out of range"))
                    && step_idx < clamped
                {
                    let is_axis = err.starts_with("axis out of range");
                    self.log(
                        "action_error",
                        json!({"step": step_idx, "error": err, "uia_count": elems.len()}),
                    );
                    on_progress(
                        format!("Step {step_idx}/{clamped}: [RECOVER] {err} (UIA={})", elems.len()),
                        step_idx,
                        clamped,
                    );
                    history.push(StepRecord {
                        step: step_idx,
                        tier: tier.as_str().into(),
                        detail: err.clone(),
                        changed: false,
                        verdict: if is_axis { "AXIS_ERROR" } else { "INVALID_ID" }.into(),
                        roi_pct: None,
                        latency_ms: resp.latency_ms,
                    });
                    stall_note = if is_axis {
                        format!(
                            "ERROR: {err}. DO NOT output raw pixels (>1000)! Use «click_id N» or divide pixel x,y by screen {w}x{h} and multiply by 1000.",
                            w = frame.width,
                            h = frame.height
                        )
                    } else {
                        format!(
                            "ERROR: {err}. Available UIA boxes: {}. DO NOT use click_id above {} — use raw «click x,y» (0..1000) or keyboard shortcuts!",
                            elems.len(),
                            elems.len()
                        )
                    };
                    escalate_next = true;
                    no_change_streak += 1;
                    if no_change_streak >= 4 {
                        break;
                    }
                    continue;
                }
                return SkydiveReport {
                    ok: false,
                    done: false,
                    cancelled: false,
                    summary: err,
                    fast_steps,
                    expert_steps,
                    audit_passed: None,
                    steps: history,
                };
            }

            // If the idempotency ledger blocked a duplicate send/enter/click, immediately ask Expert
            // whether the earlier commit already landed on screen instead of letting it spam!
            if let Some(reason) = blocked_reason {
                self.log(
                    "action_blocked",
                    json!({"step": step_idx, "reason": reason, "committed": ledger.render_pinned_summary()}),
                );
                on_progress(
                    format!("Step {step_idx}/{clamped}: [GUARD] {reason} — verifying screen"),
                    step_idx,
                    clamped,
                );
                if let Some((sent, obs, miss)) = self
                    .verify_commit_on_screen(
                        goal,
                        &ledger.render_pinned_summary(),
                        &frame,
                        &active_win,
                    )
                    .await
                {
                    expert_steps += 1;
                    if sent {
                        return SkydiveReport {
                            ok: true,
                            done: true,
                            cancelled: false,
                            summary: if obs.is_empty() {
                                "Verified earlier action already completed on screen.".into()
                            } else {
                                obs
                            },
                            fast_steps,
                            expert_steps,
                            audit_passed: Some(true),
                            steps: history,
                        };
                    }
                    expert_override_once = true;
                    stall_note = format!(
                        "EXPERT CONFIRMED NOT SENT: {obs} {miss}. You may retry ONCE cleanly."
                    );
                } else {
                    stall_note = format!("DUPLICATE BLOCKED: {reason}. Check screen before sending again.");
                }
                escalate_next = true;
                continue;
            }

            if tier == VisionTier::Expert {
                expert_steps += 1;
            } else {
                fast_steps += 1;
            }

            // Stage-A parallel verification: overlap settle capture with zero-token OS probes.
            let mut diff = paradox_platform::ActionDiffReport {
                global_changed_ratio: 0.0,
                local_roi_ratio: last_click_norm.map(|_| 0.0),
                changed_bbox_norm: None,
            };
            let (settle_res, after_probes) = tokio::join!(
                self.settle_capture(
                    before_w,
                    before_h,
                    &before_rgb,
                    last_click_norm,
                    launched_or_committing,
                    &cancel,
                ),
                collect_goal_probes(goal)
            );
            if let Some((next_f, d)) = settle_res {
                frame = next_f;
                diff = d;
            } else if cancel.load(Ordering::Acquire) {
                return SkydiveReport {
                    ok: false,
                    done: false,
                    cancelled: true,
                    summary: format!("Stopped by user after {} step(s).", history.len()),
                    fast_steps,
                    expert_steps,
                    audit_passed: None,
                    steps: history,
                };
            }

            elems = self.platform.inspect_ui(80).unwrap_or_default();
            active_win = self.active_window_label();

            // Clicking away from the PARADOX window only focused the underlying app — do NOT count
            // it as a completed button press or waste a Coordinator VLM call on it.
            let focus_only = before_win.to_ascii_lowercase().contains("paradox")
                && !active_win.to_ascii_lowercase().contains("paradox")
                && !active_win.is_empty()
                && diff.local_roi_ratio.unwrap_or(0.0) < 0.01;

            let verdict = verify_action_outcome(
                &before_win,
                &active_win,
                &before_elems,
                &elems,
                &diff,
                last_click_norm.is_some(),
            );
            let changed = !focus_only && verdict.succeeded();
            let verdict_str = if focus_only {
                format!("FOCUS_ONLY (activated {active_win}; click target button next)")
            } else {
                verdict.summary()
            };
            let roi_pct = diff.local_roi_ratio.map(|r| (r * 100.0).round() as u32);
            last_verdict_str = verdict_str.clone();
            last_diff_box = diff.changed_bbox_norm;

            if changed {
                changed_steps += 1;
                no_change_streak = 0;
            } else if focus_only {
                // Keep streak clean on focus activation, just remind next step to click the control.
                stall_note = format!(
                    "Window '{active_win}' is NOW focused. Execute the actual button/shortcut for '{goal}'."
                );
            } else {
                no_change_streak += 1;
                escalate_next = true;
                stall_note = format!(
                    "PREVIOUS ACTION FAILED ({verdict_str}). Do NOT repeat blindly — pick a different control/strategy!"
                );
            }

            let detail = labels.join("; ");
            let badge = if tier == VisionTier::Expert { "[S2] " } else { "" };
            let uia_tag = format!("[UIA: {}]", elems.len());
            on_progress(
                format!(
                    "Step {step_idx}/{clamped}: {badge}{detail} — {verdict_str} ({} ms) {uia_tag}",
                    resp.latency_ms
                ),
                step_idx,
                clamped,
            );
            self.log(
                "skydive_step",
                json!({
                    "step": step_idx,
                    "tier": tier.as_str(),
                    "raw_reply": resp.text.chars().take(240).collect::<String>(),
                    "executed": detail,
                    "verdict": verdict_str,
                    "focus_only": focus_only,
                    "roi_pct": roi_pct,
                    "global_pct": (diff.global_changed_ratio * 100.0).round(),
                    "uia_count": elems.len(),
                    "active_win": active_win,
                    "latency_ms": resp.latency_ms,
                }),
            );
            history.push(StepRecord {
                step: step_idx,
                tier: tier.as_str().into(),
                detail: detail.clone(),
                changed,
                verdict: verdict_str.clone(),
                roi_pct,
                latency_ms: resp.latency_ms,
            });

            // Zero-token OS goal completion check (e.g., SMTC Playing, wallpaper changed).
            if let Some(done_msg) =
                check_goal_satisfied_by_probes(goal, &before_goal_probes, &after_probes)
            {
                self.log(
                    "probe_verified_done",
                    json!({"step": step_idx, "summary": done_msg}),
                );
                return SkydiveReport {
                    ok: true,
                    done: true,
                    cancelled: false,
                    summary: done_msg,
                    fast_steps,
                    expert_steps,
                    audit_passed: Some(true),
                    steps: history,
                };
            }

            // Stage-B Smart Coordinator VLM check: runs ONLY on commits or big visual changes
            // on milestone goals (never wastes tokens on NO_EFFECT, FOCUS_ONLY, or routine clicks!).
            if should_run_coordinator_vlm(goal, &verdict, &diff, committed_this_step, focus_only) {
                let coord_prompt = build_coordinator_prompt(
                    goal,
                    &detail,
                    &verdict_str,
                    &active_win,
                    &ledger.render_pinned_summary(),
                );
                let coord_jpeg = prepare_vlm_frame_with_diff_rgb(
                    frame.width,
                    frame.height,
                    &frame.raw_rgb,
                    &[],
                    last_diff_box,
                    VLM_MAX_W,
                    VLM_MAX_H,
                    VLM_JPEG_QUALITY,
                )
                .map(|(b, _, _)| b)
                .unwrap_or_else(|_| frame.jpeg_bytes.clone());
                if let Ok(c_resp) = self
                    .router
                    .analyze_image(&coord_prompt, &coord_jpeg, VisionTier::Expert)
                    .await
                {
                    expert_steps += 1;
                    if let Some(cv) = parse_coordinator_json(&c_resp.text) {
                        self.log(
                            "coordinator_check",
                            json!({
                                "step": step_idx,
                                "done": cv.done,
                                "progressed": cv.progressed,
                                "observed": cv.observed,
                                "next_hint": cv.next_hint,
                            }),
                        );
                        if cv.done {
                            return SkydiveReport {
                                ok: true,
                                done: true,
                                cancelled: false,
                                summary: if cv.observed.is_empty() {
                                    format!("Verified completed: {detail}")
                                } else {
                                    cv.observed
                                },
                                fast_steps,
                                expert_steps,
                                audit_passed: Some(true),
                                steps: history,
                            };
                        }
                        if !cv.next_hint.is_empty() {
                            stall_note = format!(
                                "COORDINATOR HINT: {} ({})",
                                cv.next_hint, cv.observed
                            );
                        }
                    }
                }
            }

            // Radius-based global repeat-click guard catches non-consecutive retries.
            for pt in step_clicks {
                all_clicks.push(pt);
                let hits = Self::count_nearby_clicks(&all_clicks, pt, REPEAT_CLICK_RADIUS_NORM);
                if hits >= REPEAT_CLICK_MAX_TOTAL {
                    return SkydiveReport {
                        ok: false,
                        done: false,
                        cancelled: false,
                        summary: format!(
                            "Stopped repeat-click loop near ({},{}) after {hits} clicks ('{detail}')",
                            pt.0, pt.1
                        ),
                        fast_steps,
                        expert_steps,
                        audit_passed: None,
                        steps: history,
                    };
                }
                if hits == 2 {
                    stall_note = format!(
                        "LOOP WARNING: already clicked near ({},{}) twice! Try «open ...», «click_id N», or a completely different area.",
                        pt.0, pt.1
                    );
                }
            }

            if no_change_streak >= 4 {
                break;
            }
        }

        SkydiveReport {
            ok: false,
            done: false,
            cancelled: false,
            summary: format!(
                "Executed {} step(s) toward '{goal}' without confirmed completion.",
                history.len()
            ),
            fast_steps,
            expert_steps,
            audit_passed: None,
            steps: history,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agent::vlm_client::{VlmBackend, VlmResponse};
    use crate::error::NodeError;
    use futures_util::future::BoxFuture;
    use paradox_platform::{MockPlatform, RecordedAction};
    use std::sync::Mutex;

    struct ScriptedVlm {
        replies: Mutex<Vec<String>>,
        tiers: Mutex<Vec<VisionTier>>,
        prompts: Mutex<Vec<String>>,
    }

    impl ScriptedVlm {
        fn new(replies: Vec<&str>) -> Self {
            Self {
                replies: Mutex::new(replies.into_iter().map(String::from).collect()),
                tiers: Mutex::new(Vec::new()),
                prompts: Mutex::new(Vec::new()),
            }
        }
    }

    impl VlmBackend for ScriptedVlm {
        fn id(&self) -> &str {
            "stub"
        }
        fn model(&self) -> &str {
            "stub-vlm"
        }
        fn is_configured(&self) -> bool {
            true
        }
        fn analyze_image<'a>(
            &'a self,
            prompt: &'a str,
            _jpeg: &'a [u8],
            tier: VisionTier,
            _timeout: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            let prompt_s = prompt.to_string();
            Box::pin(async move {
                self.tiers.lock().unwrap().push(tier);
                self.prompts.lock().unwrap().push(prompt_s);
                let text = self.replies.lock().unwrap().remove(0);
                Ok(VlmResponse {
                    text,
                    provider: "stub".into(),
                    model: "stub-vlm".into(),
                    tier,
                    latency_ms: 4,
                    used_fallback: false,
                })
            })
        }
        fn chat_text<'a>(
            &'a self,
            _s: &'a str,
            _h: &'a [(String, String)],
            tier: VisionTier,
            _t: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            self.analyze_image("", &[], tier, Duration::from_secs(1))
        }
    }

    struct ChangingFramePlatform {
        inner: MockPlatform,
        click_count: Mutex<u8>,
    }

    impl PlatformBackend for ChangingFramePlatform {
        fn info(&self) -> paradox_platform::PlatformInfo {
            self.inner.info()
        }
        fn capture_screen(
            &self,
        ) -> Result<paradox_platform::CapturedFrame, paradox_platform::PlatformError> {
            self.inner.capture_screen()
        }
        fn click(
            &self,
            x: i32,
            y: i32,
            button: MouseButton,
            double: bool,
        ) -> Result<(), paradox_platform::PlatformError> {
            let res = self.inner.click(x, y, button, double);
            let mut n = self.click_count.lock().unwrap();
            *n = n.saturating_add(1);
            let fill = n.wrapping_mul(80);
            let _ = self.inner.set_frame_rgb(100, 100, vec![fill; 100 * 100 * 3]);
            res
        }
        fn move_mouse(&self, x: i32, y: i32) -> Result<(), paradox_platform::PlatformError> {
            self.inner.move_mouse(x, y)
        }
        fn scroll(&self, dir: ScrollDir, amount: i32) -> Result<(), paradox_platform::PlatformError> {
            self.inner.scroll(dir, amount)
        }
        fn type_text(&self, text: &str) -> Result<(), paradox_platform::PlatformError> {
            self.inner.type_text(text)
        }
        fn press_key(&self, chord: &str) -> Result<(), paradox_platform::PlatformError> {
            self.inner.press_key(chord)
        }
        fn open_app(&self, target: &str) -> Result<String, paradox_platform::PlatformError> {
            self.inner.open_app(target)
        }
        fn run_command(
            &self,
            cmd: &str,
            timeout_ms: u64,
        ) -> Result<paradox_platform::CommandOutput, paradox_platform::PlatformError> {
            self.inner.run_command(cmd, timeout_ms)
        }
        fn read_file(
            &self,
            path: &str,
            max_bytes: usize,
        ) -> Result<String, paradox_platform::PlatformError> {
            self.inner.read_file(path, max_bytes)
        }
        fn write_file(&self, path: &str, content: &str) -> Result<(), paradox_platform::PlatformError> {
            self.inner.write_file(path, content)
        }
        fn list_dir(
            &self,
            path: &str,
        ) -> Result<Vec<paradox_platform::DirEntryInfo>, paradox_platform::PlatformError> {
            self.inner.list_dir(path)
        }
        fn clipboard_get(&self) -> Result<String, paradox_platform::PlatformError> {
            self.inner.clipboard_get()
        }
        fn clipboard_set(&self, text: &str) -> Result<(), paradox_platform::PlatformError> {
            self.inner.clipboard_set(text)
        }
    }

    #[tokio::test]
    async fn skydive_escalates_on_parse_error_and_rejects_bad_audit() {
        let mock = Arc::new(ChangingFramePlatform {
            inner: MockPlatform::new(100, 100),
            click_count: Mutex::new(0),
        });
        let vlm = Arc::new(ScriptedVlm::new(vec![
            "not valid ril",
            "«click 500,500»",
            "«done \"all good\"»",
            "{\"pass\": false, \"observed\": \"wrong\", \"missing\": \"fix\"}",
            "«click 400,400»",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(mock, router);
        let report = agent.run_goal("click target", 4, |_, _, _| {}).await;
        assert!(!report.done);
        assert_eq!(report.expert_steps, 2);
        let tiers = vlm.tiers.lock().unwrap().clone();
        assert_eq!(tiers[0], VisionTier::Fast);
        assert_eq!(tiers[1], VisionTier::Expert);
    }

    #[tokio::test]
    async fn skydive_stops_non_consecutive_repeat_click_loop_at_3() {
        let mock = Arc::new(ChangingFramePlatform {
            inner: MockPlatform::new(100, 100),
            click_count: Mutex::new(0),
        });
        let vlm = Arc::new(ScriptedVlm::new(vec![
            "«click 367,972»",
            "«click 304,391»",
            "«click 367,975»",
            "«click 109,970»",
            "«click 372,973»",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(mock, router);
        let mut overlay_clicks = 0usize;
        let report = agent
            .run_goal_with_hooks(
                "click apple",
                10,
                Arc::new(AtomicBool::new(false)),
                |_, _, _| {},
                |ev| {
                    if matches!(ev, OverlayEvent::Click { .. }) {
                        overlay_clicks += 1;
                    }
                },
            )
            .await;
        assert!(!report.done);
        assert!(report.summary.contains("repeat-click loop"));
        assert_eq!(report.steps.len(), 5);
        assert_eq!(overlay_clicks, 5);
    }

    #[tokio::test]
    async fn skydive_prevents_double_whatsapp_hi_in_batch_and_verifies_commit() {
        let mock = Arc::new(MockPlatform::new(100, 100));
        let vlm = Arc::new(ScriptedVlm::new(vec![
            // Tries to double-send in ONE batch (`type! "hi"` followed by `key enter`).
            "«type! \"hi\"» «key enter»",
            // Post-commit Stage-B Coordinator check confirms "hi" bubble IS visible -> DONE immediately!
            "{\"done\": true, \"progressed\": true, \"observed\": \"hi bubble sent in chat\", \"next_hint\": \"\"}",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(Arc::clone(&mock) as Arc<dyn PlatformBackend>, router);
        let report = agent.run_goal("send hi in chat", 6, |_, _, _| {}).await;
        assert!(report.done);
        assert_eq!(report.audit_passed, Some(true));
        let recorded = mock.recorded_actions();
        let typed = recorded
            .iter()
            .filter(|a| matches!(a, RecordedAction::TypeText { text } if text == "hi"))
            .count();
        let enters = recorded
            .iter()
            .filter(|a| matches!(a, RecordedAction::PressKey { chord } if chord == "enter"))
            .count();
        assert_eq!(typed, 1, "must type 'hi' strictly once");
        assert_eq!(enters, 1, "batch must halt after committing type! (no double enter)");
    }

    #[tokio::test]
    async fn skydive_marks_distant_blink_as_no_effect_and_escalates() {
        struct DistantBlinkPlatform {
            inner: MockPlatform,
            clicked: AtomicBool,
        }
        impl PlatformBackend for DistantBlinkPlatform {
            fn info(&self) -> paradox_platform::PlatformInfo { self.inner.info() }
            fn capture_screen(&self) -> Result<paradox_platform::CapturedFrame, paradox_platform::PlatformError> {
                self.inner.capture_screen()
            }
            fn click(&self, x: i32, y: i32, btn: MouseButton, dbl: bool) -> Result<(), paradox_platform::PlatformError> {
                let res = self.inner.click(x, y, btn, dbl);
                if !self.clicked.swap(true, Ordering::AcqRel) {
                    // Flip only a 2x2 pixel corner blink far from (500,500)
                    let mut rgb = self.inner.capture_screen()?.raw_rgb;
                    for cy in 2..4 {
                        for cx in 94..96 {
                            let i = (cy * 100 + cx) * 3;
                            rgb[i] = 255;
                            rgb[i + 1] = 255;
                            rgb[i + 2] = 255;
                        }
                    }
                    let _ = self.inner.set_frame_rgb(100, 100, rgb);
                }
                res
            }
            fn move_mouse(&self, x: i32, y: i32) -> Result<(), paradox_platform::PlatformError> { self.inner.move_mouse(x, y) }
            fn scroll(&self, d: ScrollDir, a: i32) -> Result<(), paradox_platform::PlatformError> { self.inner.scroll(d, a) }
            fn type_text(&self, t: &str) -> Result<(), paradox_platform::PlatformError> { self.inner.type_text(t) }
            fn press_key(&self, k: &str) -> Result<(), paradox_platform::PlatformError> { self.inner.press_key(k) }
            fn open_app(&self, t: &str) -> Result<String, paradox_platform::PlatformError> { self.inner.open_app(t) }
            fn run_command(&self, c: &str, ms: u64) -> Result<paradox_platform::CommandOutput, paradox_platform::PlatformError> { self.inner.run_command(c, ms) }
            fn read_file(&self, p: &str, m: usize) -> Result<String, paradox_platform::PlatformError> { self.inner.read_file(p, m) }
            fn write_file(&self, p: &str, c: &str) -> Result<(), paradox_platform::PlatformError> { self.inner.write_file(p, c) }
            fn list_dir(&self, p: &str) -> Result<Vec<paradox_platform::DirEntryInfo>, paradox_platform::PlatformError> { self.inner.list_dir(p) }
            fn clipboard_get(&self) -> Result<String, paradox_platform::PlatformError> { self.inner.clipboard_get() }
            fn clipboard_set(&self, t: &str) -> Result<(), paradox_platform::PlatformError> { self.inner.clipboard_set(t) }
        }

        let plat = Arc::new(DistantBlinkPlatform {
            inner: MockPlatform::new(100, 100),
            clicked: AtomicBool::new(false),
        });
        let vlm = Arc::new(ScriptedVlm::new(vec![
            "«click 500,500»",
            "«click 200,200»",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(plat, router);
        let report = agent.run_goal("click button", 2, |_, _, _| {}).await;
        assert!(report.steps[0].verdict.starts_with("NO_EFFECT"));
        assert!(!report.steps[0].changed);
        let tiers = vlm.tiers.lock().unwrap().clone();
        assert_eq!(tiers[0], VisionTier::Fast);
        assert_eq!(tiers[1], VisionTier::Expert);
        assert!(vlm.prompts.lock().unwrap()[1].contains("NO_EFFECT"));
    }

    #[tokio::test]
    async fn skydive_respects_cancel_flag_immediately() {
        let mock = Arc::new(MockPlatform::new(100, 100));
        let vlm = Arc::new(ScriptedVlm::new(vec!["«click 500,500»"]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(mock, router);
        let cancel = Arc::new(AtomicBool::new(true));
        let report = agent
            .run_goal_with_hooks("click target", 8, cancel, |_, _, _| {}, |_| {})
            .await;
        assert!(report.cancelled);
        assert!(!report.done);
        assert!(report.steps.is_empty());
    }

    #[tokio::test]
    async fn skydive_recovers_from_invalid_click_id_accepts_bare_ril_and_coordinates_done() {
        let mock = Arc::new(ChangingFramePlatform {
            inner: MockPlatform::new(100, 100),
            click_count: Mutex::new(0),
        });
        let vlm = Arc::new(ScriptedVlm::new(vec![
            // Step 1: hallucinates click_id [7] even though UIA returned 0 boxes -> must RECOVER, not abort!
            "«click_id 7»",
            // Step 2: drops guillemets (`click 499,39`) -> fallback bare-RIL parser executes it!
            "click 499,39",
            // Stage-B Coordinator sees big ROI change on a "play tamil song" goal -> confirms DONE!
            "{\"done\":true,\"progressed\":true,\"observed\":\"One Name song playing with Pause icon\",\"next_hint\":\"\"}",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(mock, router);
        let report = agent
            .run_goal_with_context(
                "play tamil song",
                6,
                Arc::new(AtomicBool::new(false)),
                "Last active app: Apple Music",
                Some("Apple Music"),
                |_, _, _| {},
                |_| {},
            )
            .await;
        assert!(report.done, "expected recovered run to finish done: {report:?}");
        assert!(report.summary.contains("One Name"));
        let prompts = vlm.prompts.lock().unwrap();
        let p0 = &prompts[0];
        assert!(p0.contains("DO NOT emit «click_id N»"), "missing 0-UIA warning: {p0}");
        assert!(p0.contains("Last active app: Apple Music"), "missing memory block: {p0}");
        let p1 = &prompts[1];
        assert!(p1.contains("invalid click_id [7]"), "missing recovery error note: {p1}");
    }

    #[tokio::test]
    async fn skydive_recovers_from_raw_pixel_axis_error() {
        let mock = Arc::new(ChangingFramePlatform {
            inner: MockPlatform::new(1920, 1080),
            click_count: Mutex::new(0),
        });
        let vlm = Arc::new(ScriptedVlm::new(vec![
            "«click 1536,375»",
            "«click 500,500»",
        ]));
        let router = Arc::new(TwoBrainRouter::new(
            Arc::clone(&vlm) as Arc<dyn VlmBackend>,
            None,
            None,
        ));
        let agent = SkydiveCursorAgent::new(mock, router);
        let report = agent.run_goal("click center", 2, |_, _, _| {}).await;
        assert_eq!(report.steps.len(), 2);
        assert_eq!(report.steps[0].verdict, "AXIS_ERROR");
        assert!(report.steps[1].changed);
        let prompts = vlm.prompts.lock().unwrap();
        assert!(prompts[1].contains("axis out of range (1536,375)"));
    }
}
