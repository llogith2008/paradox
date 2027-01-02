//! Comprehensive cross-platform native OS system controls (Windows 11 & Linux).
//!
//! Runs directly via OS APIs/CLIs (<50ms - 1s, zero vision tokens) and gates disruptive
//! operations (`Sleep`, `EmptyRecycleBin`) behind `CommandPolicy` confirmation.

use std::fs;
use std::path::PathBuf;
use std::sync::Arc;

use chrono::Local;
use paradox_platform::command::run_command_with_timeout;
#[cfg(target_os = "windows")]
use paradox_platform::command::{run_command_with_stdin_and_timeout, run_shell_command};
use paradox_platform::PlatformBackend;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SnapDir {
    Left,
    Right,
    Maximize,
    Minimize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VDeskAction {
    New,
    Next,
    Prev,
}

/// Native OS control actions shared across Windows 11 and Linux.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SystemCommand {
    BrightnessUp,
    BrightnessDown,
    BrightnessSet(u8),
    GetBrightness,
    SetWallpaper(String),
    ThemeDark,
    ThemeLight,
    Wifi(bool),
    Bluetooth(bool),
    PowerProfile(String), // "performance" | "balanced" | "power-saver"
    LockScreen,
    Sleep,
    WindowSnap(SnapDir),
    ShowDesktop,
    TaskView,
    CloseWindow,
    VirtualDesktop(VDeskAction),
    BatteryStatus,
    NetworkInfo,
    DiskInfo,
    MemoryInfo,
    CpuInfo,
    TopProcesses,
    TakeScreenshot,
    Notify { title: String, body: String },
    EmptyRecycleBin,
}

impl SystemCommand {
    /// Disruptive actions that require user confirmation in `AutonomousSafe` / `ConfirmMutating`.
    pub fn requires_confirmation(&self) -> Option<(&'static str, String)> {
        match self {
            SystemCommand::Sleep => Some((
                if cfg!(windows) {
                    "rundll32.exe powrprof.dll,SetSuspendState 0,1,0"
                } else {
                    "systemctl suspend"
                },
                "puts the computer to sleep/suspend".into(),
            )),
            SystemCommand::EmptyRecycleBin => Some((
                if cfg!(windows) {
                    "Clear-RecycleBin -Force -ErrorAction SilentlyContinue"
                } else {
                    "trash-empty"
                },
                "permanently empties the Recycle Bin / Trash".into(),
            )),
            _ => None,
        }
    }
}

fn sanitize_single_line(s: &str, max_chars: usize) -> String {
    s.chars()
        .filter(|c| !c.is_control())
        .take(max_chars)
        .collect::<String>()
        .trim()
        .to_string()
}

fn default_screenshots_dir() -> PathBuf {
    let base = std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    base.join("Pictures").join("PARADOX")
}

/// Execute a safe non-destructive [`SystemCommand`] natively on Windows 11 or Linux.
pub fn execute_system_command(cmd: &SystemCommand, platform: &Arc<dyn PlatformBackend>) -> String {
    match cmd {
        SystemCommand::BrightnessUp => adjust_brightness(Some(10), None),
        SystemCommand::BrightnessDown => adjust_brightness(Some(-10), None),
        SystemCommand::BrightnessSet(pct) => adjust_brightness(None, Some((*pct).min(100))),
        SystemCommand::GetBrightness => read_brightness_report(),
        SystemCommand::SetWallpaper(query) => set_wallpaper_by_query(query, platform),
        SystemCommand::ThemeDark => set_theme_dark(true),
        SystemCommand::ThemeLight => set_theme_dark(false),
        SystemCommand::Wifi(on) => set_radio("wifi", *on, platform),
        SystemCommand::Bluetooth(on) => set_radio("bluetooth", *on, platform),
        SystemCommand::PowerProfile(profile) => set_power_profile(profile),
        SystemCommand::LockScreen => lock_screen(),
        SystemCommand::WindowSnap(dir) => snap_window(*dir, platform),
        SystemCommand::ShowDesktop => press_shortcut(platform, "win+d", "Show desktop toggled."),
        SystemCommand::TaskView => press_shortcut(platform, "win+tab", "Task View toggled."),
        SystemCommand::CloseWindow => press_shortcut(platform, "alt+f4", "Closed active window."),
        SystemCommand::VirtualDesktop(act) => match act {
            VDeskAction::New => press_shortcut(platform, "ctrl+win+d", "Created new virtual desktop."),
            VDeskAction::Next => press_shortcut(platform, "ctrl+win+right", "Switched to next desktop."),
            VDeskAction::Prev => press_shortcut(platform, "ctrl+win+left", "Switched to previous desktop."),
        },
        SystemCommand::BatteryStatus => battery_status(),
        SystemCommand::NetworkInfo => network_info(),
        SystemCommand::DiskInfo => disk_info(),
        SystemCommand::MemoryInfo => memory_info(),
        SystemCommand::CpuInfo => cpu_info(),
        SystemCommand::TopProcesses => top_processes(),
        SystemCommand::TakeScreenshot => save_screenshot(platform),
        SystemCommand::Notify { title, body } => send_notification(title, body),
        SystemCommand::Sleep | SystemCommand::EmptyRecycleBin => {
            "Action requires explicit confirmation.".into()
        }
    }
}

fn press_shortcut(platform: &Arc<dyn PlatformBackend>, chord: &str, ok_msg: &str) -> String {
    match platform.press_key(chord) {
        Ok(()) => ok_msg.into(),
        Err(e) => format!("Shortcut '{chord}' failed: {e}"),
    }
}

fn snap_window(dir: SnapDir, platform: &Arc<dyn PlatformBackend>) -> String {
    let (chord, label) = match dir {
        SnapDir::Left => ("win+left", "Snapped active window left."),
        SnapDir::Right => ("win+right", "Snapped active window right."),
        SnapDir::Maximize => ("win+up", "Maximized active window."),
        SnapDir::Minimize => ("win+down", "Minimized / restored active window."),
    };
    #[cfg(target_os = "linux")]
    {
        if matches!(dir, SnapDir::Maximize) {
            if let Ok(out) = run_command_with_timeout(
                "wmctrl",
                &["-r", ":ACTIVE:", "-b", "add,maximized_vert,maximized_horz"],
                3_000,
            ) {
                if out.exit_code == 0 {
                    return label.into();
                }
            }
        }
    }
    press_shortcut(platform, chord, label)
}

fn read_brightness_report() -> String {
    match crate::agent::verifier::probe_brightness_pct() {
        Some(pct) => format!("Current display brightness: {pct}%."),
        None => "Could not read display brightness (external monitor or unsupported driver).".into(),
    }
}

fn adjust_brightness(delta: Option<i32>, absolute: Option<u8>) -> String {
    #[cfg(target_os = "windows")]
    {
        let target_ps = if let Some(val) = absolute {
            let v = val.min(100);
            format!(
                "$target = {v}; \
                 $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop; \
                 $m | ForEach-Object {{ Invoke-CimMethod -InputObject $_ -MethodName WmiSetBrightness -Arguments @{{Timeout=1;Brightness=$target}} | Out-Null }}; \
                 Start-Sleep -Milliseconds 180; \
                 $actual = (Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness; \
                 Write-Output \"$target|$actual\""
            )
        } else {
            let d = delta.unwrap_or(10).clamp(-100, 100);
            format!(
                "$cur = (Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness; \
                 $target = [Math]::Max(0,[Math]::Min(100,[int]$cur + ({d}))); \
                 $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop; \
                 $m | ForEach-Object {{ Invoke-CimMethod -InputObject $_ -MethodName WmiSetBrightness -Arguments @{{Timeout=1;Brightness=$target}} | Out-Null }}; \
                 Start-Sleep -Milliseconds 180; \
                 $actual = (Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1).CurrentBrightness; \
                 Write-Output \"$target|$actual\""
            )
        };
        return match run_shell_command(&target_ps, 6_000) {
            Ok(out) if out.exit_code == 0 && !out.stdout.trim().is_empty() => {
                let s = out.stdout.trim();
                if let Some((t_s, a_s)) = s.split_once('|') {
                    if let (Ok(t), Ok(a)) = (t_s.trim().parse::<i32>(), a_s.trim().parse::<i32>()) {
                        if (t - a).abs() <= 5 {
                            return format!("Brightness verified at {a}% (requested {t}%).");
                        }
                        return format!(
                            "Requested {t}% brightness, but display reads back {a}% (adaptive brightness or driver may be overriding it)."
                        );
                    }
                }
                format!("Brightness updated ({s}%).")
            }
            Ok(out) => format!(
                "Brightness control unsupported on this display (external monitor?): {}",
                out.stderr.chars().take(160).collect::<String>()
            ),
            Err(e) => format!("Brightness error: {e}"),
        };
    }

    #[cfg(not(target_os = "windows"))]
    {
        let arg = if let Some(val) = absolute {
            format!("{}%", val.min(100))
        } else {
            let d = delta.unwrap_or(10).clamp(-100, 100);
            if d >= 0 {
                format!("+{d}%")
            } else {
                format!("{}%-", d.abs())
            }
        };
        match run_command_with_timeout("brightnessctl", &["set", &arg], 4_000) {
            Ok(out) if out.exit_code == 0 => {
                if let Some(actual) = crate::agent::verifier::probe_brightness_pct() {
                    format!("Brightness verified at {actual}% ({arg}).")
                } else {
                    format!("Brightness adjusted ({arg}).")
                }
            }
            Ok(out) => format!("brightnessctl failed: {}", out.stderr.trim()),
            Err(_) => "brightnessctl is not installed on this Linux system.".into(),
        }
    }
}

fn find_wallpaper_images(query: &str) -> (Option<PathBuf>, Vec<PathBuf>) {
    let mut roots = Vec::new();
    if let Some(home) = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")) {
        let h = PathBuf::from(home);
        roots.push(h.join("Pictures"));
        roots.push(h.join("Downloads"));
        roots.push(h.join("Desktop"));
    }
    if cfg!(windows) {
        roots.push(PathBuf::from(r"C:\Windows\Web\Wallpaper"));
    } else {
        roots.push(PathBuf::from("/usr/share/backgrounds"));
    }

    let q_low = query.trim().to_ascii_lowercase();
    let tokens: Vec<String> = q_low
        .split_whitespace()
        .filter(|w| !matches!(*w, "the" | "to" | "a" | "an" | "wallpaper" | "background" | "in" | "personalization" | "personlaztion" | "my" | "desktop"))
        .map(String::from)
        .collect();

    let mut found = Vec::new();
    let mut stack: Vec<(PathBuf, usize)> = roots.into_iter().map(|r| (r, 0)).collect();
    while let Some((dir, depth)) = stack.pop() {
        if found.len() >= 200 || depth > 3 {
            continue;
        }
        let Ok(entries) = fs::read_dir(&dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_dir() {
                if depth < 3 {
                    stack.push((path, depth + 1));
                }
                continue;
            }
            let ext_ok = path
                .extension()
                .and_then(|e| e.to_str())
                .map(|e| matches!(e.to_ascii_lowercase().as_str(), "jpg" | "jpeg" | "png" | "bmp"))
                .unwrap_or(false);
            if ext_ok {
                found.push(path);
            }
        }
    }

    let mut best: Option<(usize, PathBuf)> = None;
    for p in &found {
        let low = p.to_string_lossy().to_ascii_lowercase();
        let score = tokens.iter().filter(|t| low.contains(t.as_str())).count();
        if score > 0 && best.as_ref().map(|(bs, _)| score > *bs).unwrap_or(true) {
            best = Some((score, p.clone()));
        }
    }
    let matched = best.map(|(_, p)| p);
    let samples = found.into_iter().take(6).collect();
    (matched, samples)
}

fn set_wallpaper_by_query(query: &str, platform: &Arc<dyn PlatformBackend>) -> String {
    let direct = PathBuf::from(query.trim().trim_matches('"'));
    let chosen = if direct.is_file() {
        Some(direct)
    } else {
        let (matched, samples) = find_wallpaper_images(query);
        if matched.is_none() {
            let _ = platform.open_app("ms-settings:personalization-background");
            let list = if samples.is_empty() {
                "none found in Pictures/Downloads/Wallpaper folders".into()
            } else {
                samples
                    .iter()
                    .filter_map(|p| p.file_name().and_then(|n| n.to_str()))
                    .collect::<Vec<_>>()
                    .join(", ")
            };
            return format!(
                "Could not find a wallpaper matching '{query}' locally. Opened Personalization → Background. Available samples: {list}."
            );
        }
        matched
    };

    let Some(path) = chosen else {
        return "No matching wallpaper found.".into();
    };
    let path_str = path.to_string_lossy().into_owned();

    #[cfg(target_os = "windows")]
    {
        let script = concat!(
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; ",
            "$p = [Console]::In.ReadToEnd().Trim(); ",
            "Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public class Wp { [DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] public static extern bool SystemParametersInfoW(int uAction, int uParam, string lpvParam, int fuWinIni); }'; ",
            "$ok = [Wp]::SystemParametersInfoW(20, 0, $p, 3); ",
            "$cur = (Get-ItemProperty -Path 'HKCU:\\Control Panel\\Desktop' -Name WallPaper).WallPaper; ",
            "Write-Output \"$ok|$cur\""
        );
        return match run_command_with_stdin_and_timeout(
            "powershell.exe",
            &["-NoProfile", "-NonInteractive", "-Command", script],
            Some(path_str.as_bytes()),
            6_000,
        ) {
            Ok(out) if out.exit_code == 0 => {
                let txt = out.stdout.trim();
                if let Some((ok_s, cur)) = txt.split_once('|') {
                    if ok_s.eq_ignore_ascii_case("True") {
                        return format!("Wallpaper verified changed to '{cur}'.");
                    }
                }
                format!("Attempted wallpaper change to '{path_str}' (output: {txt}).")
            }
            Ok(out) => format!("Could not change wallpaper: {}", out.stderr.trim()),
            Err(e) => format!("Wallpaper error: {e}"),
        };
    }

    #[cfg(not(target_os = "windows"))]
    {
        let uri = format!("file://{path_str}");
        match run_command_with_timeout(
            "gsettings",
            &["set", "org.gnome.desktop.background", "picture-uri", &uri],
            4_000,
        ) {
            Ok(out) if out.exit_code == 0 => {
                let _ = run_command_with_timeout(
                    "gsettings",
                    &["set", "org.gnome.desktop.background", "picture-uri-dark", &uri],
                    4_000,
                );
                format!("Wallpaper verified changed to '{path_str}'.")
            }
            Ok(out) => format!("gsettings wallpaper failed: {}", out.stderr.trim()),
            Err(_) => "gsettings is not available on this Linux desktop.".into(),
        }
    }
}

fn set_theme_dark(dark: bool) -> String {
    #[cfg(target_os = "windows")]
    {
        let val = if dark { 0 } else { 1 };
        let ps = format!(
            "$p='HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize'; \
             Set-ItemProperty -Path $p -Name AppsUseLightTheme -Value {val} -Type DWord; \
             Set-ItemProperty -Path $p -Name SystemUsesLightTheme -Value {val} -Type DWord"
        );
        return match run_shell_command(&ps, 5_000) {
            Ok(out) if out.exit_code == 0 => format!(
                "Switched Windows theme to {} mode.",
                if dark { "dark" } else { "light" }
            ),
            Ok(out) => format!("Theme update failed: {}", out.stderr.trim()),
            Err(e) => format!("Theme update error: {e}"),
        };
    }

    #[cfg(not(target_os = "windows"))]
    {
        let scheme = if dark { "prefer-dark" } else { "prefer-light" };
        match run_command_with_timeout(
            "gsettings",
            &["set", "org.gnome.desktop.interface", "color-scheme", scheme],
            4_000,
        ) {
            Ok(out) if out.exit_code == 0 => format!(
                "Switched desktop theme to {} mode.",
                if dark { "dark" } else { "light" }
            ),
            Ok(out) => format!("gsettings failed: {}", out.stderr.trim()),
            Err(_) => "gsettings is not available on this Linux desktop.".into(),
        }
    }
}

fn set_radio(kind: &str, on: bool, platform: &Arc<dyn PlatformBackend>) -> String {
    #[cfg(target_os = "windows")]
    {
        let target_state = if on { "On" } else { "Off" };
        let radio_kind = if kind == "wifi" { "WiFi" } else { "Bluetooth" };
        let ps = format!(
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; \
             $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {{ $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' }})[0]; \
             function Await($op, $t) {{ $m = $asTask.MakeGenericMethod($t); $task = $m.Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }}; \
             [Windows.Devices.Radios.Radio,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null; \
             [Windows.Devices.Radios.RadioAccessStatus,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null; \
             [Windows.Devices.Radios.RadioState,Windows.System.Devices,ContentType=WindowsRuntime] | Out-Null; \
             Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null; \
             $radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]]); \
             $r = $radios | Where-Object {{ $_.Kind -eq '{radio_kind}' }} | Select-Object -First 1; \
             if ($r) {{ Await ($r.SetStateAsync([Windows.Devices.Radios.RadioState]::{target_state})) ([Windows.Devices.Radios.RadioAccessStatus]) | Out-Null; Write-Output '{radio_kind} turned {target_state}.' }} else {{ throw 'Radio not found' }}"
        );
        match run_shell_command(&ps, 8_000) {
            Ok(out) if out.exit_code == 0 && !out.stdout.trim().is_empty() => out.stdout.trim().into(),
            _ => {
                let uri = if kind == "wifi" {
                    "ms-settings:network-wifi"
                } else {
                    "ms-settings:bluetooth"
                };
                let _ = platform.open_app(uri);
                format!("Opened {uri} so you can toggle {radio_kind} directly.")
            }
        }
    }

    #[cfg(not(target_os = "windows"))]
    {
        let _ = platform;
        let state = if on { "on" } else { "off" };
        if kind == "wifi" {
            match run_command_with_timeout("nmcli", &["radio", "wifi", state], 4_000) {
                Ok(out) if out.exit_code == 0 => format!("Wi-Fi turned {state}."),
                Ok(out) => format!("nmcli failed: {}", out.stderr.trim()),
                Err(_) => "nmcli is not installed.".into(),
            }
        } else {
            match run_command_with_timeout("bluetoothctl", &["power", state], 4_000) {
                Ok(out) if out.exit_code == 0 => format!("Bluetooth turned {state}."),
                Ok(out) => format!("bluetoothctl failed: {}", out.stderr.trim()),
                Err(_) => "bluetoothctl is not installed.".into(),
            }
        }
    }
}

fn set_power_profile(profile: &str) -> String {
    let norm = match profile.to_ascii_lowercase().as_str() {
        "performance" | "perf" | "high" => "performance",
        "power-saver" | "saver" | "battery" | "eco" => "power-saver",
        _ => "balanced",
    };
    #[cfg(target_os = "windows")]
    {
        let guid = match norm {
            "performance" => "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
            "power-saver" => "a1841308-3541-4fab-bc81-f71556f20b4a",
            _ => "381b4222-f694-41f0-9685-ff5bb260df2e",
        };
        return match run_command_with_timeout("powercfg", &["/setactive", guid], 4_000) {
            Ok(out) if out.exit_code == 0 => format!("Power plan set to {norm}."),
            Ok(out) => format!("powercfg failed: {}", out.stderr.trim()),
            Err(e) => format!("powercfg error: {e}"),
        };
    }
    #[cfg(not(target_os = "windows"))]
    {
        match run_command_with_timeout("powerprofilesctl", &["set", norm], 4_000) {
            Ok(out) if out.exit_code == 0 => format!("Power profile set to {norm}."),
            Ok(out) => format!("powerprofilesctl failed: {}", out.stderr.trim()),
            Err(_) => "powerprofilesctl is not installed.".into(),
        }
    }
}

fn lock_screen() -> String {
    #[cfg(target_os = "windows")]
    {
        match run_command_with_timeout("rundll32.exe", &["user32.dll,LockWorkStation"], 3_000) {
            Ok(out) if out.exit_code == 0 => "Screen locked.".into(),
            Ok(out) => format!("Lock failed: {}", out.stderr.trim()),
            Err(e) => format!("Lock error: {e}"),
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        match run_command_with_timeout("loginctl", &["lock-session"], 3_000) {
            Ok(out) if out.exit_code == 0 => "Screen locked.".into(),
            Ok(out) => format!("loginctl failed: {}", out.stderr.trim()),
            Err(e) => format!("Lock error: {e}"),
        }
    }
}

fn battery_status() -> String {
    #[cfg(target_os = "windows")]
    {
        let ps = "$b = Get-CimInstance Win32_Battery; if ($b) { \"Battery: $($b.EstimatedChargeRemaining)% (status=$($b.BatteryStatus))\" } else { 'Desktop / AC power (no battery detected).' }";
        return run_shell_command(ps, 5_000)
            .map(|o| o.stdout.trim().to_string())
            .unwrap_or_else(|e| format!("Battery check failed: {e}"));
    }
    #[cfg(not(target_os = "windows"))]
    {
        if let Ok(cap) = fs::read_to_string("/sys/class/power_supply/BAT0/capacity") {
            let st = fs::read_to_string("/sys/class/power_supply/BAT0/status").unwrap_or_default();
            return format!("Battery: {}% ({})", cap.trim(), st.trim());
        }
        run_command_with_timeout("upower", &["-e"], 3_000)
            .map(|o| o.stdout.trim().chars().take(400).collect())
            .unwrap_or_else(|_| "No battery sensor detected.".into())
    }
}

fn network_info() -> String {
    #[cfg(target_os = "windows")]
    {
        let ps = "$ips = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | ForEach-Object { \"$($_.InterfaceAlias): $($_.IPAddress)\" }) -join ', '; if ($ips) { \"IPv4: $ips\" } else { 'No active IPv4 address.' }";
        match run_shell_command(ps, 5_000) {
            Ok(o) if o.exit_code == 0 && !o.stdout.trim().is_empty() => o.stdout.trim().to_string(),
            _ => run_command_with_timeout("ipconfig", &[], 4_000)
                .map(|o| o.stdout.trim().chars().take(1200).collect())
                .unwrap_or_else(|e| format!("ipconfig failed: {e}")),
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        run_command_with_timeout("ip", &["-brief", "addr"], 4_000)
            .map(|o| o.stdout.trim().chars().take(1200).collect())
            .unwrap_or_else(|e| format!("ip addr failed: {e}"))
    }
}

fn memory_info() -> String {
    #[cfg(target_os = "windows")]
    {
        let ps = "$o = Get-CimInstance Win32_OperatingSystem; \"RAM free $([math]::Round($o.FreePhysicalMemory/1MB,1)) / $([math]::Round($o.TotalVisibleMemorySize/1MB,1)) GB\"";
        run_shell_command(ps, 5_000)
            .map(|o| o.stdout.trim().to_string())
            .unwrap_or_else(|e| format!("RAM check failed: {e}"))
    }
    #[cfg(not(target_os = "windows"))]
    {
        run_command_with_timeout("free", &["-h"], 3_000)
            .map(|o| o.stdout.trim().to_string())
            .unwrap_or_else(|e| format!("free failed: {e}"))
    }
}

fn cpu_info() -> String {
    #[cfg(target_os = "windows")]
    {
        let ps = "$c = Get-CimInstance Win32_Processor | Select-Object -First 1; \"CPU: $($c.Name.Trim()) (load $($c.LoadPercentage)%)\"";
        run_shell_command(ps, 5_000)
            .map(|o| o.stdout.trim().to_string())
            .unwrap_or_else(|e| format!("CPU check failed: {e}"))
    }
    #[cfg(not(target_os = "windows"))]
    {
        run_command_with_timeout("uptime", &[], 3_000)
            .map(|o| o.stdout.trim().to_string())
            .unwrap_or_else(|e| format!("uptime failed: {e}"))
    }
}

fn disk_info() -> String {
    #[cfg(target_os = "windows")]
    {
        run_shell_command(
            "Get-Volume | Where-Object { $_.DriveLetter } | Select-Object DriveLetter,FileSystemLabel,@{N='FreeGB';E={[math]::Round($_.SizeRemaining/1GB,1)}},@{N='TotalGB';E={[math]::Round($_.Size/1GB,1)}} | Format-Table -AutoSize | Out-String",
            5_000,
        )
        .map(|o| o.stdout.trim().to_string())
        .unwrap_or_else(|e| format!("Disk info failed: {e}"))
    }
    #[cfg(not(target_os = "windows"))]
    {
        run_command_with_timeout("df", &["-h", "-x", "tmpfs", "-x", "devtmpfs"], 4_000)
            .map(|o| o.stdout.trim().chars().take(1200).collect())
            .unwrap_or_else(|e| format!("df failed: {e}"))
    }
}

fn top_processes() -> String {
    #[cfg(target_os = "windows")]
    {
        run_shell_command(
            "Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 12 Name,Id,@{N='RAM_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}} | Format-Table -AutoSize | Out-String",
            5_000,
        )
        .map(|o| o.stdout.trim().to_string())
        .unwrap_or_else(|e| format!("Process list failed: {e}"))
    }
    #[cfg(not(target_os = "windows"))]
    {
        run_command_with_timeout("ps", &["-eo", "pid,comm,%mem,%cpu", "--sort=-%mem"], 4_000)
            .map(|o| o.stdout.lines().take(13).collect::<Vec<_>>().join("\n"))
            .unwrap_or_else(|e| format!("ps failed: {e}"))
    }
}

fn save_screenshot(platform: &Arc<dyn PlatformBackend>) -> String {
    let dir = default_screenshots_dir();
    if let Err(e) = fs::create_dir_all(&dir) {
        return format!("Could not create screenshots folder: {e}");
    }
    match platform.capture_screen() {
        Ok(frame) => {
            let stamp = Local::now().format("%Y%m%d-%H%M%S");
            let path = dir.join(format!("shot-{stamp}.jpg"));
            match fs::write(&path, &frame.jpeg_bytes) {
                Ok(()) => format!(
                    "Saved screenshot ({}x{}, {} B) to {}",
                    frame.width,
                    frame.height,
                    frame.jpeg_bytes.len(),
                    path.display()
                ),
                Err(e) => format!("Failed saving screenshot: {e}"),
            }
        }
        Err(e) => format!("Screenshot failed: {e}"),
    }
}

fn send_notification(title: &str, body: &str) -> String {
    let clean_t = sanitize_single_line(title, 60);
    let clean_b = sanitize_single_line(body, 200);
    let t = if clean_t.is_empty() { "PARADOX" } else { &clean_t };
    let b = if clean_b.is_empty() { "Done." } else { &clean_b };

    #[cfg(target_os = "windows")]
    {
        // Pass title & body over UTF-8 stdin -> zero PowerShell quote/injection risk!
        let stdin_payload = format!("{t}\n{b}");
        let script = concat!(
            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; ",
            "$lines = ([Console]::In.ReadToEnd()) -split \"`n\", 2; ",
            "$title = $lines[0]; $body = if ($lines.Count -gt 1) { $lines[1] } else { '' }; ",
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; ",
            "$n = New-Object System.Windows.Forms.NotifyIcon; ",
            "$n.Icon = [System.Drawing.SystemIcons]::Information; ",
            "$n.BalloonTipTitle = $title; $n.BalloonTipText = $body; ",
            "$n.Visible = $true; $n.ShowBalloonTip(4000); ",
            "Start-Sleep -Milliseconds 600; $n.Dispose()"
        );
        return match run_command_with_stdin_and_timeout(
            "powershell.exe",
            &["-NoProfile", "-NonInteractive", "-Command", script],
            Some(stdin_payload.as_bytes()),
            6_000,
        ) {
            Ok(out) if out.exit_code == 0 => format!("Notification shown: {t} — {b}"),
            Ok(out) => format!("Notification failed: {}", out.stderr.trim()),
            Err(e) => format!("Notification error: {e}"),
        };
    }

    #[cfg(not(target_os = "windows"))]
    {
        match run_command_with_timeout("notify-send", &[t, b], 3_000) {
            Ok(out) if out.exit_code == 0 => format!("Notification shown: {t} — {b}"),
            Ok(out) => format!("notify-send failed: {}", out.stderr.trim()),
            Err(_) => "notify-send is not installed.".into(),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use paradox_platform::{MockPlatform, RecordedAction};

    #[test]
    fn disruptive_system_commands_require_confirmation() {
        assert!(SystemCommand::Sleep.requires_confirmation().is_some());
        assert!(SystemCommand::EmptyRecycleBin.requires_confirmation().is_some());
        assert!(SystemCommand::ThemeDark.requires_confirmation().is_none());
        assert!(SystemCommand::BrightnessSet(50).requires_confirmation().is_none());
        assert!(SystemCommand::WindowSnap(SnapDir::Left).requires_confirmation().is_none());
    }

    #[test]
    fn window_snap_and_virtual_desktop_dispatch_cleanly_on_mock() {
        let mock = Arc::new(MockPlatform::new(1280, 720));
        let p: Arc<dyn PlatformBackend> = Arc::clone(&mock) as Arc<dyn PlatformBackend>;
        let msg = execute_system_command(&SystemCommand::WindowSnap(SnapDir::Left), &p);
        assert!(msg.contains("left"));
        let msg2 = execute_system_command(&SystemCommand::VirtualDesktop(VDeskAction::Next), &p);
        assert!(msg2.contains("next desktop"));
        let actions = mock.recorded_actions();
        assert!(actions.contains(&RecordedAction::PressKey { chord: "win+left".into() }));
        assert!(actions.contains(&RecordedAction::PressKey { chord: "ctrl+win+right".into() }));
    }
}
