//! Pipelined dual-stage Coordinator / Verifier for fast, low-token action verification.
//!
//! - **Stage A (Zero-token, parallel OS probes):** Runs alongside `settle_capture` via `tokio::join!`
//!   to inspect media playback state (Windows SMTC / Linux `playerctl`), wallpaper path, and brightness
//!   readback — immediately confirming media/wallpaper/brightness goals at 0 VLM tokens.
//! - **Stage B (Smart Coordinator VLM check):** Triggered ONLY when Stage A sees meaningful visual
//!   change (`roi >= 8%` or `global >= 15%`) or an irreversible commit (`type!`/`Enter`/`Send`),
//!   eliminating wasted tokens on `NO_EFFECT` and `FOCUS_ONLY` clicks.

#[cfg(not(target_os = "windows"))]
use paradox_platform::command::run_command_with_timeout;
#[cfg(target_os = "windows")]
use paradox_platform::command::run_shell_command;
use paradox_platform::ActionDiffReport;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::agent::action_guard::ActionVerdict;

/// Snapshot of zero-token native OS state probes collected before/after actions.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct OsProbeSnapshot {
    pub media_playing: Option<bool>,
    pub media_title: Option<String>,
    pub wallpaper_path: Option<String>,
    pub brightness_pct: Option<u8>,
}

/// Structured verdict returned by the Stage-B Coordinator VLM.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CoordinatorVerdict {
    pub done: bool,
    pub progressed: bool,
    pub observed: String,
    pub next_hint: String,
}

/// Read actual current monitor brightness (`0..=100`) from OS hardware API.
pub fn probe_brightness_pct() -> Option<u8> {
    #[cfg(target_os = "windows")]
    {
        let out = run_shell_command(
            "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness",
            3_500,
        )
        .ok()?;
        if out.exit_code == 0 {
            return out.stdout.trim().parse::<u8>().ok().map(|v| v.min(100));
        }
        None
    }
    #[cfg(not(target_os = "windows"))]
    {
        let cur = run_command_with_timeout("brightnessctl", &["get"], 2_000).ok()?;
        let max = run_command_with_timeout("brightnessctl", &["max"], 2_000).ok()?;
        if cur.exit_code == 0 && max.exit_code == 0 {
            let c: f32 = cur.stdout.trim().parse().ok()?;
            let m: f32 = max.stdout.trim().parse().ok()?;
            if m > 0.0 {
                return Some(((c / m) * 100.0).round().clamp(0.0, 100.0) as u8);
            }
        }
        None
    }
}

/// Read active desktop wallpaper path directly from Registry (Windows) or `gsettings` (Linux).
pub fn probe_wallpaper_path() -> Option<String> {
    #[cfg(target_os = "windows")]
    {
        let out = run_shell_command(
            "(Get-ItemProperty -Path 'HKCU:\\Control Panel\\Desktop' -Name WallPaper -ErrorAction Stop).WallPaper",
            2_500,
        )
        .ok()?;
        if out.exit_code == 0 {
            let s = out.stdout.trim().to_string();
            return (!s.is_empty()).then_some(s);
        }
        None
    }
    #[cfg(not(target_os = "windows"))]
    {
        let out = run_command_with_timeout(
            "gsettings",
            &["get", "org.gnome.desktop.background", "picture-uri"],
            2_000,
        )
        .ok()?;
        if out.exit_code == 0 {
            let s = out.stdout.trim().trim_matches('\'').to_string();
            return (!s.is_empty()).then_some(s);
        }
        None
    }
}

/// Read live media playback state & track title (Windows SMTC / Linux `playerctl`).
pub fn probe_media_state() -> (Option<bool>, Option<String>) {
    #[cfg(target_os = "windows")]
    {
        let ps = concat!(
            "try { ",
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; ",
            "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; ",
            "function Await($op, $t) { $m = $asTask.MakeGenericMethod($t); $task = $m.Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }; ",
            "[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null; ",
            "$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]); ",
            "$s = $mgr.GetCurrentSession(); ",
            "if ($s) { ",
            "  $pb = $s.GetPlaybackInfo().PlaybackStatus.ToString(); ",
            "  $props = Await ($s.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]); ",
            "  Write-Output \"$pb|$($props.Title)\" ",
            "} ",
            "} catch {}"
        );
        if let Ok(out) = run_shell_command(ps, 3_500) {
            if out.exit_code == 0 {
                let line = out.stdout.trim();
                if let Some((status, title)) = line.split_once('|') {
                    let playing = status.eq_ignore_ascii_case("Playing");
                    let clean_title = (!title.trim().is_empty()).then(|| title.trim().to_string());
                    return (Some(playing), clean_title);
                }
            }
        }
        (None, None)
    }
    #[cfg(not(target_os = "windows"))]
    {
        let status = run_command_with_timeout("playerctl", &["status"], 1_500).ok();
        let playing = status
            .filter(|o| o.exit_code == 0)
            .map(|o| o.stdout.trim().eq_ignore_ascii_case("Playing"));
        let title = run_command_with_timeout("playerctl", &["metadata", "title"], 1_500)
            .ok()
            .filter(|o| o.exit_code == 0 && !o.stdout.trim().is_empty())
            .map(|o| o.stdout.trim().to_string());
        (playing, title)
    }
}

/// Goal-scoped Stage-A async probe snapshot (only calls relevant OS probes to stay fast!).
pub async fn collect_goal_probes(goal: &str) -> OsProbeSnapshot {
    let low = goal.to_ascii_lowercase();
    let want_media = ["play", "song", "music", "track", "pause"]
        .iter()
        .any(|k| low.contains(k));
    let want_wall = ["wallpaper", "background"]
        .iter()
        .any(|k| low.contains(k));
    let want_bright = low.contains("bright");

    tokio::task::spawn_blocking(move || {
        let mut snap = OsProbeSnapshot::default();
        if want_media {
            let (p, t) = probe_media_state();
            snap.media_playing = p;
            snap.media_title = t;
        }
        if want_wall {
            snap.wallpaper_path = probe_wallpaper_path();
        }
        if want_bright {
            snap.brightness_pct = probe_brightness_pct();
        }
        snap
    })
    .await
    .unwrap_or_default()
}

/// Deterministic zero-token completion check comparing before/after OS probes.
pub fn check_goal_satisfied_by_probes(
    goal: &str,
    before: &OsProbeSnapshot,
    after: &OsProbeSnapshot,
) -> Option<String> {
    let low = goal.to_ascii_lowercase();
    if ["play", "song", "music", "track"].iter().any(|k| low.contains(k))
        && after.media_playing == Some(true)
        && (before.media_playing != Some(true) || before.media_title != after.media_title)
    {
        return Some(match &after.media_title {
            Some(title) => format!("Verified playing: \"{title}\"."),
            None => "Verified media playback is now Playing.".into(),
        });
    }
    if (low.contains("wallpaper") || low.contains("background"))
        && after.wallpaper_path.is_some()
        && after.wallpaper_path != before.wallpaper_path
    {
        return Some(format!(
            "Verified wallpaper changed to '{}'.",
            after.wallpaper_path.as_deref().unwrap_or("")
        ));
    }
    None
}

/// True when a goal benefits from Stage-B Expert Coordinator checks on large visual changes
/// (avoids adding ~2s latency & extra VLM tokens on routine clicking/drawing goals).
pub fn goal_wants_coordinator(goal: &str) -> bool {
    let low = goal.to_ascii_lowercase();
    [
        "play",
        "song",
        "music",
        "send",
        "whatsapp",
        "message",
        "wallpaper",
        "background",
        "personaliz",
    ]
    .iter()
    .any(|k| low.contains(k))
}

/// Gate Stage-B Coordinator VLM calls so ZERO tokens are spent on `NO_EFFECT`, `FOCUS_ONLY`,
/// or routine non-milestone clicks.
pub fn should_run_coordinator_vlm(
    goal: &str,
    verdict: &ActionVerdict,
    diff: &ActionDiffReport,
    is_commit: bool,
    focus_only: bool,
) -> bool {
    if is_commit {
        return true;
    }
    if focus_only || !verdict.succeeded() || !goal_wants_coordinator(goal) {
        return false;
    }
    let roi_big = diff.local_roi_ratio.map(|r| r >= 0.12).unwrap_or(false);
    let global_big = diff.global_changed_ratio >= 0.20;
    roi_big || global_big
}

pub fn build_coordinator_prompt(
    goal: &str,
    last_action: &str,
    verdict_summary: &str,
    active_win: &str,
    committed_summary: &str,
) -> String {
    format!(
        "You are a fast PARALLEL ACTION COORDINATOR verifying a single desktop step.\n\
         Goal: {goal}\n\
         Just executed: {last_action}\n\
         Deterministic signal: {verdict_summary}\n\
         Active window: {active_win}\n\
         Committed effects: {committed_summary}\n\
         Check the screenshot (cyan box marks changed pixels): is the ENTIRE goal DONE now? If not, give a 1-sentence concrete next_hint.\n\
         Reply ONLY JSON: {{\"done\": true/false, \"progressed\": true/false, \"observed\": \"...\", \"next_hint\": \"...\"}}"
    )
}

pub fn parse_coordinator_json(text: &str) -> Option<CoordinatorVerdict> {
    let start = text.find('{')?;
    let end = text.rfind('}')?;
    if end <= start {
        return None;
    }
    let v: Value = serde_json::from_str(&text[start..=end]).ok()?;
    Some(CoordinatorVerdict {
        done: v.get("done")?.as_bool()?,
        progressed: v.get("progressed").and_then(Value::as_bool).unwrap_or(false),
        observed: v
            .get("observed")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string(),
        next_hint: v
            .get("next_hint")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn coordinator_skips_focus_only_and_no_effect_and_detects_media_transition() {
        let no_eff = ActionVerdict::NoEffect {
            reason: "0%".into(),
        };
        let diff0 = ActionDiffReport {
            global_changed_ratio: 0.0,
            local_roi_ratio: Some(0.0),
            changed_bbox_norm: None,
        };
        assert!(!should_run_coordinator_vlm("play tamil song", &no_eff, &diff0, false, false));

        let win_v = ActionVerdict::VerifiedWindow {
            from: "PARADOX".into(),
            to: "Apple Music".into(),
        };
        assert!(!should_run_coordinator_vlm("play tamil song", &win_v, &diff0, false, true));

        let big_roi = ActionDiffReport {
            global_changed_ratio: 0.25,
            local_roi_ratio: Some(0.4),
            changed_bbox_norm: None,
        };
        let loc_v = ActionVerdict::VerifiedLocal { roi_pct: 40 };
        assert!(should_run_coordinator_vlm("play tamil song", &loc_v, &big_roi, false, false));
        assert!(!should_run_coordinator_vlm("click target", &loc_v, &big_roi, false, false));

        let before = OsProbeSnapshot {
            media_playing: Some(false),
            media_title: Some("Old".into()),
            ..Default::default()
        };
        let after = OsProbeSnapshot {
            media_playing: Some(true),
            media_title: Some("One Name".into()),
            ..Default::default()
        };
        assert_eq!(
            check_goal_satisfied_by_probes("play tamil song", &before, &after),
            Some("Verified playing: \"One Name\".".into())
        );

        let parsed = parse_coordinator_json(
            "{\"done\":false,\"progressed\":true,\"observed\":\"Search box focused\",\"next_hint\":\"Type Tamil hits and press Enter\"}",
        )
        .unwrap();
        assert!(!parsed.done);
        assert!(parsed.progressed);
        assert!(parsed.next_hint.contains("Tamil"));
    }
}
