//! Role 2+3: Native Rust Two-Brain SkydiveCursorAgent running directly against `PlatformBackend`.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use paradox_platform::{prepare_vlm_frame_rgb, MouseButton, PlatformBackend, ScrollDir, UiElementInfo};
use paradox_proto::ril::parse_ril_command;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::agent::host_router::extract_app_from_goal;
use crate::agent::router::TwoBrainRouter;
use crate::agent::vlm_client::VisionTier;

const VLM_MAX_W: u32 = 1280;
const VLM_MAX_H: u32 = 720;
const VLM_JPEG_QUALITY: u8 = 72;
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

/// Closed-loop local desktop cursor controller with SoM `[N]` grounding, pre-launch,
/// adaptive settle, radius-based loop prevention, live overlay events, and barge-in cancel.
pub struct SkydiveCursorAgent {
    platform: Arc<dyn PlatformBackend>,
    router: Arc<TwoBrainRouter>,
}

impl SkydiveCursorAgent {
    pub fn new(platform: Arc<dyn PlatformBackend>, router: Arc<TwoBrainRouter>) -> Self {
        Self { platform, router }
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

    fn frame_changed(before: &[u8], after: &[u8]) -> bool {
        if before.len() != after.len() {
            return true;
        }
        let mut diff_count = 0usize;
        let step = (before.len() / 8_000).max(1);
        let mut i = 0;
        while i < before.len() {
            let d = (before[i] as i16 - after[i] as i16).abs();
            if d > 18 {
                diff_count += 1;
                if diff_count >= 12 {
                    return true;
                }
            }
            i += step;
        }
        false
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

    fn build_prompt(
        goal: &str,
        w: u32,
        h: u32,
        step_idx: usize,
        max_steps: usize,
        active_window: &str,
        ui_hint: &str,
        history: &[StepRecord],
        stall_note: &str,
    ) -> String {
        let hist: String = history
            .iter()
            .rev()
            .take(6)
            .rev()
            .map(|r| format!("{}. {} (changed={})", r.step, r.detail, r.changed))
            .collect::<Vec<_>>()
            .join("\n");
        let win_line = if active_window.is_empty() {
            String::new()
        } else {
            format!("\nActive window: {active_window}")
        };
        let ui_line = if ui_hint.is_empty() {
            String::new()
        } else {
            format!("\nDetected numbered UI boxes drawn on image ([id]Name@(x,y)): {ui_hint}")
        };
        let note_line = if stall_note.is_empty() {
            String::new()
        } else {
            format!("\n{stall_note}")
        };
        format!(
            "You are PARADOX Skydive, a local native Rust computer-use agent on {}.\n\
             Screen {w}x{h} | step {step_idx}/{max_steps} | axes: x=0..1000 LEFT→RIGHT, y=0..1000 TOP→BOTTOM (smaller y is HIGHER){win_line}{ui_line}\n\
             Goal: {goal}\n\
             Done so far:\n{}{note_line}\n\n\
             GROUNDING RULE: Colored numbered boxes [N] are drawn on the screenshot. PREFER «click_id N», «dclick_id N», «open App», or «focus \"App\"» over raw x,y whenever a box or app fits! Never re-click a taskbar icon if the app is already launching or open.\n\
             Reply ONLY with 1-4 PARADOX-RIL commands using INTEGER coords 0..1000:\n\
             «click_id 9» «dclick_id 12» «click_ui \"Name\"» «click 500,300» «dclick 420,380» «drag 300,400 600,400» \
             «draw 300,500 500,500 500,700 300,700 300,500» «type \"text\"» «type! \"text then Enter\"» «key ctrl+l» \
             «scroll down 3» «focus \"Paint\"» «open App Name» «done \"what is visibly confirmed\"»\n\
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
                self.platform.type_text(text).map_err(|e| e.to_string())?;
                if args["press_enter"].as_bool().unwrap_or(false) {
                    self.platform.press_key("enter").map_err(|e| e.to_string())?;
                }
                Ok((
                    format!("type \"{}\"", text.chars().take(48).collect::<String>()),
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
                let target = args["app_name"].as_str().unwrap_or("");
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
        prev_rgb: &[u8],
        launched_or_focused: bool,
        cancel: &AtomicBool,
    ) -> Option<(paradox_platform::CapturedFrame, bool)> {
        let max_wait = if launched_or_focused {
            Duration::from_millis(1200)
        } else {
            Duration::from_millis(850)
        };
        let step_wait = Duration::from_millis(180);
        let mut waited = Duration::ZERO;
        let mut last_frame = None;
        while waited < max_wait {
            if cancel.load(Ordering::Acquire) {
                return None;
            }
            tokio::time::sleep(step_wait).await;
            waited += step_wait;
            if let Ok(next_f) = self.platform.capture_screen() {
                let changed = Self::frame_changed(prev_rgb, &next_f.raw_rgb);
                last_frame = Some((next_f, changed));
                if changed && (!launched_or_focused || waited >= Duration::from_millis(450)) {
                    return last_frame;
                }
            }
        }
        last_frame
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

        // Pre-launch / focus any named app natively BEFORE step 1 so we never click taskbar 5x!
        if let Some(app_name) = extract_app_from_goal(goal) {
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
        let mut no_change_streak = 0u32;
        let mut changed_steps = u32::from(pre_launched);
        let mut escalate_next = false;
        let mut audit_rejects = 0u32;
        let mut stall_note = String::new();
        let mut fast_steps = 0u32;
        let mut expert_steps = 0u32;

        for step_idx in 1..=clamped {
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
                &history,
                &stall_note,
            );
            stall_note.clear();

            // Resize to 1280x720 and draw Set-of-Mark [N] bounding boxes for sharper grounding & faster uploads.
            let vlm_jpeg = prepare_vlm_frame_rgb(
                frame.width,
                frame.height,
                &frame.raw_rgb,
                &elems,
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
            for body in Self::extract_ril_bodies(&resp.text) {
                if let Some(step) = parse_ril_command(body) {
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
                        "VERIFICATION REJECTED: 0 actions visibly changed screen yet.".into();
                    continue;
                }
                let audit_prompt = format!(
                    "You are a STRICT visual QA auditor. Goal: {goal}\nClaimed: {claim}\n\
                     Active window: {active_win}\n\
                     Verify strictly (drawing orientation/no stray lines, media Pause icon, sent message, active app).\n\
                     Reply ONLY JSON: {{\"pass\": true/false, \"observed\": \"...\", \"missing\": \"...\"}}"
                );
                let audit_jpeg = prepare_vlm_frame_rgb(
                    frame.width,
                    frame.height,
                    &frame.raw_rgb,
                    &[],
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
                history.push(StepRecord {
                    step: step_idx,
                    tier: tier.as_str().into(),
                    detail: format!(
                        "PARSE_ERROR: {}",
                        resp.text.chars().take(60).collect::<String>()
                    ),
                    changed: false,
                    latency_ms: resp.latency_ms,
                });
                escalate_next = true;
                no_change_streak += 1;
                if no_change_streak >= 3 {
                    break;
                }
                continue;
            }

            let mut labels = Vec::new();
            let mut step_clicks = Vec::new();
            let mut launched_any = false;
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
                match self.execute_step(
                    &act.tool,
                    &act.args,
                    frame.width,
                    frame.height,
                    &elems,
                    &mut on_overlay,
                ) {
                    Ok((lbl, pt, is_launch)) => {
                        labels.push(lbl);
                        if let Some(p) = pt {
                            step_clicks.push(p);
                        }
                        if is_launch {
                            launched_any = true;
                        }
                    }
                    Err(e) => {
                        exec_err = Some(e);
                        break;
                    }
                }
            }
            if let Some(err) = exec_err {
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

            if tier == VisionTier::Expert {
                expert_steps += 1;
            } else {
                fast_steps += 1;
            }

            let prev_rgb = frame.raw_rgb.clone();
            let mut changed = false;
            if let Some((next_f, ch)) = self.settle_capture(&prev_rgb, launched_any, &cancel).await {
                frame = next_f;
                changed = ch;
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
            if changed {
                changed_steps += 1;
                no_change_streak = 0;
            } else {
                no_change_streak += 1;
            }

            elems = self.platform.inspect_ui(80).unwrap_or_default();
            active_win = self.active_window_label();

            let detail = labels.join("; ");
            let badge = if tier == VisionTier::Expert { "[S2] " } else { "" };
            let uia_tag = format!("[UIA: {}]", elems.len());
            on_progress(
                format!(
                    "Step {step_idx}/{clamped}: {badge}{detail} ({} ms) {uia_tag}",
                    resp.latency_ms
                ),
                step_idx,
                clamped,
            );
            history.push(StepRecord {
                step: step_idx,
                tier: tier.as_str().into(),
                detail: detail.clone(),
                changed,
                latency_ms: resp.latency_ms,
            });

            // Radius-based global repeat-click guard catches non-consecutive retries
            // (e.g. Apple Music taskbar 367,972 / 372,973 across separate steps!).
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
    use paradox_platform::MockPlatform;
    use std::sync::Mutex;

    struct ScriptedVlm {
        replies: Mutex<Vec<String>>,
        tiers: Mutex<Vec<VisionTier>>,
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
            _prompt: &'a str,
            _jpeg: &'a [u8],
            tier: VisionTier,
            _timeout: Duration,
        ) -> BoxFuture<'a, Result<VlmResponse, NodeError>> {
            Box::pin(async move {
                self.tiers.lock().unwrap().push(tier);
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
        let vlm = Arc::new(ScriptedVlm {
            replies: Mutex::new(vec![
                "not valid ril".into(),                                              // step 1: fast -> parse error
                "«click 500,500»".into(),                                            // step 2: expert (escalated!)
                "«done \"all good\"»".into(),                                        // step 3: claims done
                "{\"pass\": false, \"observed\": \"wrong\", \"missing\": \"fix\"}".into(), // audit rejects!
                "«click 400,400»".into(),                                            // step 4: expert retries
            ]),
            tiers: Mutex::new(Vec::new()),
        });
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
        let vlm = Arc::new(ScriptedVlm {
            replies: Mutex::new(vec![
                "«click 367,972»".into(), // hit 1
                "«click 304,391»".into(), // stray click in between!
                "«click 367,975»".into(), // hit 2 (within radius 28)
                "«click 109,970»".into(), // another stray click!
                "«click 372,973»".into(), // hit 3 -> MUST STOP immediately!
            ]),
            tiers: Mutex::new(Vec::new()),
        });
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
    async fn skydive_respects_cancel_flag_immediately() {
        let mock = Arc::new(MockPlatform::new(100, 100));
        let vlm = Arc::new(ScriptedVlm {
            replies: Mutex::new(vec!["«click 500,500»".into()]),
            tiers: Mutex::new(Vec::new()),
        });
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
}
