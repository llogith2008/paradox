//! Self-building Tool Forge with Blood capability auditing, smoke testing, and hard timeouts.

pub mod blood;

use std::fs;
use std::path::PathBuf;

use paradox_platform::command::run_command_with_stdin_and_timeout;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::agent::forge::blood::{
    detect_blood_cli, parse_blood_capabilities, verify_blood_project, BloodToolchain,
    ToolCapability,
};
use crate::error::NodeError;

const DEFAULT_TOOL_TIMEOUT_MS: u64 = 15_000;
const MAX_TOOL_TIMEOUT_MS: u64 = 60_000;

/// Runtime used by a forged tool (Blood is first-class; scripts provide instant Windows fallback).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolRuntime {
    Blood,
    Python,
    PowerShell,
    Node,
}

impl ToolRuntime {
    pub fn label(self) -> &'static str {
        match self {
            ToolRuntime::Blood => "Blood",
            ToolRuntime::Python => "Python",
            ToolRuntime::PowerShell => "PowerShell",
            ToolRuntime::Node => "Node.js",
        }
    }
}

/// Persisted metadata for one self-built tool (`<root>/<name>/tool.json`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ToolManifest {
    pub name: String,
    pub description: String,
    pub runtime: ToolRuntime,
    #[serde(default)]
    pub capabilities: Vec<ToolCapability>,
    pub entrypoint: String,
    #[serde(default = "default_timeout_ms")]
    pub timeout_ms: u64,
}

fn default_timeout_ms() -> u64 {
    DEFAULT_TOOL_TIMEOUT_MS
}

/// Registry that validates, builds, smoke-tests, lists, executes, and deletes forged tools.
pub struct ToolForge {
    root_dir: PathBuf,
    allowed_caps: Vec<ToolCapability>,
    blood: Option<BloodToolchain>,
}

impl ToolForge {
    pub fn new(root_dir: PathBuf, allowed_caps: Vec<ToolCapability>) -> Self {
        Self {
            root_dir,
            allowed_caps,
            blood: detect_blood_cli(),
        }
    }

    pub fn blood_status(&self) -> Option<&BloodToolchain> {
        self.blood.as_ref()
    }

    pub fn default_root_dir() -> PathBuf {
        let base = crate::config::default_vault_path();
        match base.parent() {
            Some(dir) => dir.join("forge_tools"),
            None => PathBuf::from("forge_tools"),
        }
    }

    fn validate_tool_name(name: &str) -> Result<String, NodeError> {
        let clean = name.trim().to_ascii_lowercase();
        if clean.len() < 2
            || clean.len() > 48
            || !clean
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
        {
            return Err(NodeError::Config(
                "tool name must be 2..=48 lowercase alphanumeric/dash/underscore chars".into(),
            ));
        }
        Ok(clean)
    }

    fn check_caps(&self, caps: &[ToolCapability]) -> Result<(), NodeError> {
        for c in caps {
            if !self.allowed_caps.contains(c) {
                return Err(NodeError::Config(format!(
                    "capability '{}' is not permitted by ToolForge policy",
                    c.badge()
                )));
            }
        }
        Ok(())
    }

    /// Audit capabilities, write manifest + source, run verification/smoke test, and register tool.
    pub fn create_and_verify_tool(
        &self,
        mut manifest: ToolManifest,
        source: &str,
        test_input: Value,
    ) -> Result<ToolManifest, NodeError> {
        manifest.name = Self::validate_tool_name(&manifest.name)?;
        manifest.timeout_ms = manifest.timeout_ms.clamp(200, MAX_TOOL_TIMEOUT_MS);

        // Enforce explicit manifest capabilities BEFORE writing or spawning anything.
        self.check_caps(&manifest.capabilities)?;

        // For Blood tools, statically parse `needs { ... }` from source and fail closed on extras!
        if manifest.runtime == ToolRuntime::Blood {
            let declared = parse_blood_capabilities(source)?;
            self.check_caps(&declared)?;
            for c in declared {
                if !manifest.capabilities.contains(&c) {
                    manifest.capabilities.push(c);
                }
            }
            if self.blood.is_none() {
                return Err(NodeError::Config(
                    "Blood CLI not installed (install via blood-lang.org or use Python/PowerShell fallback)".into(),
                ));
            }
        }

        let tool_dir = self.root_dir.join(&manifest.name);
        fs::create_dir_all(&tool_dir)
            .map_err(|e| NodeError::Config(format!("cannot create tool dir: {e}")))?;

        let entry_name = manifest.entrypoint.trim();
        if entry_name.is_empty()
            || entry_name.contains("..")
            || entry_name.contains('/')
            || entry_name.contains('\\')
        {
            return Err(NodeError::Config("invalid tool entrypoint filename".into()));
        }
        let entry_path = tool_dir.join(entry_name);
        fs::write(&entry_path, source.as_bytes())
            .map_err(|e| NodeError::Config(format!("cannot write tool source: {e}")))?;

        let manifest_path = tool_dir.join("tool.json");
        let manifest_json = serde_json::to_string_pretty(&manifest)
            .map_err(|e| NodeError::Config(format!("manifest serialize error: {e}")))?;
        fs::write(&manifest_path, manifest_json)
            .map_err(|e| NodeError::Config(format!("cannot write tool.json: {e}")))?;

        // Verify Blood project or run JSON-stdio smoke test.
        if manifest.runtime == ToolRuntime::Blood {
            if let Some(tc) = &self.blood {
                verify_blood_project(&tool_dir, tc, manifest.timeout_ms)?;
            }
        } else {
            let _ = self.execute_tool(&manifest.name, test_input)?;
        }

        Ok(manifest)
    }

    /// Create, verify/smoke-test, and clean up `<root>/<name>/` if verification fails so no
    /// broken tool ever remains registered in `list_tools()`.
    pub fn create_and_verify_or_cleanup(
        &self,
        manifest: ToolManifest,
        source: &str,
        test_input: Value,
    ) -> Result<ToolManifest, NodeError> {
        let clean_name = Self::validate_tool_name(&manifest.name)?;
        match self.create_and_verify_tool(manifest, source, test_input) {
            Ok(saved) => Ok(saved),
            Err(err) => {
                let dir = self.root_dir.join(clean_name);
                if dir.exists() {
                    let _ = fs::remove_dir_all(&dir);
                }
                Err(err)
            }
        }
    }

    /// Compact summary of saved tools injected into intent/planner prompts for automatic reuse.
    pub fn catalog_summary(&self, max_items: usize) -> String {
        let tools = self.list_tools();
        if tools.is_empty() || max_items == 0 {
            return String::new();
        }
        tools
            .into_iter()
            .take(max_items)
            .map(|t| {
                let caps = if t.capabilities.is_empty() {
                    "none".to_string()
                } else {
                    t.capabilities
                        .iter()
                        .map(|c| c.badge())
                        .collect::<Vec<_>>()
                        .join(",")
                };
                format!("- {}: {} [caps: {caps}]", t.name, t.description)
            })
            .collect::<Vec<_>>()
            .join("\n")
    }

    pub fn list_tools(&self) -> Vec<ToolManifest> {
        let Ok(entries) = fs::read_dir(&self.root_dir) else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for ent in entries.flatten() {
            let mp = ent.path().join("tool.json");
            if let Ok(raw) = fs::read_to_string(&mp) {
                if let Ok(m) = serde_json::from_str::<ToolManifest>(&raw) {
                    out.push(m);
                }
            }
        }
        out.sort_by(|a, b| a.name.cmp(&b.name));
        out
    }

    pub fn delete_tool(&self, name: &str) -> Result<bool, NodeError> {
        let clean = Self::validate_tool_name(name)?;
        let dir = self.root_dir.join(clean);
        if dir.exists() {
            fs::remove_dir_all(&dir)
                .map_err(|e| NodeError::Config(format!("failed removing tool: {e}")))?;
            Ok(true)
        } else {
            Ok(false)
        }
    }

    /// Execute a registered forged tool via JSON-over-stdin/stdout with hard timeout kill.
    pub fn execute_tool(&self, name: &str, input: Value) -> Result<Value, NodeError> {
        let clean = Self::validate_tool_name(name)?;
        let tool_dir = self.root_dir.join(&clean);
        let raw_manifest = fs::read_to_string(tool_dir.join("tool.json"))
            .map_err(|_| NodeError::Config(format!("forged tool '{clean}' not found")))?;
        let manifest: ToolManifest = serde_json::from_str(&raw_manifest)
            .map_err(|e| NodeError::Config(format!("corrupt tool.json: {e}")))?;
        self.check_caps(&manifest.capabilities)?;

        let entry_path = tool_dir.join(&manifest.entrypoint);
        let entry_str = entry_path.to_string_lossy().into_owned();
        let stdin_bytes = serde_json::to_vec(&input)
            .map_err(|e| NodeError::Config(format!("input encode failed: {e}")))?;
        let timeout_ms = manifest.timeout_ms.clamp(200, MAX_TOOL_TIMEOUT_MS);

        let output = match manifest.runtime {
            ToolRuntime::Python => {
                let py = if cfg!(windows) { "python" } else { "python3" };
                run_command_with_stdin_and_timeout(py, &[&entry_str], Some(&stdin_bytes), timeout_ms)
            }
            ToolRuntime::PowerShell => run_command_with_stdin_and_timeout(
                "powershell.exe",
                &["-NoProfile", "-NonInteractive", "-File", &entry_str],
                Some(&stdin_bytes),
                timeout_ms,
            ),
            ToolRuntime::Node => {
                run_command_with_stdin_and_timeout("node", &[&entry_str], Some(&stdin_bytes), timeout_ms)
            }
            ToolRuntime::Blood => {
                if let Some(tc) = &self.blood {
                    if tc.mode == "wsl" {
                        let cmd = format!(
                            "export PATH=\"$HOME/.blood/bin:$PATH\"; cd '{}' && blood run",
                            tool_dir.to_string_lossy().replace('\'', "'\\''")
                        );
                        run_command_with_stdin_and_timeout(
                            "wsl",
                            &["-e", "bash", "-lc", &cmd],
                            Some(&stdin_bytes),
                            timeout_ms,
                        )
                    } else {
                        run_command_with_stdin_and_timeout(
                            "blood",
                            &["run", &entry_str],
                            Some(&stdin_bytes),
                            timeout_ms,
                        )
                    }
                } else {
                    return Err(NodeError::Config("Blood CLI is not installed".into()));
                }
            }
        }
        .map_err(|e| NodeError::Config(format!("tool spawn error: {e}")))?;

        if output.timed_out {
            return Err(NodeError::Config(format!(
                "forged tool '{clean}' timed out after {timeout_ms}ms and was terminated"
            )));
        }
        if output.exit_code != 0 {
            return Err(NodeError::Config(format!(
                "forged tool '{clean}' exited {}: {}",
                output.exit_code,
                output.stderr.chars().take(240).collect::<String>()
            )));
        }
        let stdout = output.stdout.trim();
        if stdout.is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_str::<Value>(stdout).or_else(|_| Ok(Value::String(stdout.to_string())))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn blood_capability_parser_extracts_and_fails_closed() {
        let caps = parse_blood_capabilities("fn run(x: Str) -> Str needs { FsRead, Clock } fails { IoErr } { x }").unwrap();
        assert_eq!(caps, vec![ToolCapability::FsRead, ToolCapability::Clock]);
        assert!(parse_blood_capabilities("fn bad() needs { MagicRoot } {}").is_err());
    }

    #[test]
    fn forge_rejects_forbidden_blood_capability_before_spawn() {
        let dir = std::env::temp_dir().join(format!("paradox-forge-cap-{}", uuid::Uuid::new_v4()));
        let forge = ToolForge::new(dir.clone(), vec![ToolCapability::FsRead, ToolCapability::Clock]);
        let manifest = ToolManifest {
            name: "bad_net".into(),
            description: "tries net".into(),
            runtime: ToolRuntime::Blood,
            capabilities: vec![],
            entrypoint: "main.blood".into(),
            timeout_ms: 5_000,
        };
        let err = forge
            .create_and_verify_tool(manifest, "fn run() needs { Net } {}", json!({}))
            .unwrap_err()
            .to_string();
        assert!(err.contains("Net"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn forge_builds_runs_and_times_out_json_stdio_tool() {
        let dir = std::env::temp_dir().join(format!("paradox-forge-py-{}", uuid::Uuid::new_v4()));
        let forge = ToolForge::new(dir.clone(), vec![ToolCapability::FsRead]);

        let manifest = ToolManifest {
            name: "adder".into(),
            description: "adds a and b".into(),
            runtime: ToolRuntime::Python,
            capabilities: vec![],
            entrypoint: "tool.py".into(),
            timeout_ms: 5_000,
        };
        let py_src = "import json, sys\nd = json.load(sys.stdin)\nprint(json.dumps({'sum': d['a'] + d['b']}))\n";
        forge
            .create_and_verify_tool(manifest, py_src, json!({"a": 2, "b": 3}))
            .unwrap();
        assert_eq!(forge.list_tools().len(), 1);
        let out = forge.execute_tool("adder", json!({"a": 10, "b": 7})).unwrap();
        assert_eq!(out["sum"], 17);

        let sleeper = ToolManifest {
            name: "sleeper".into(),
            description: "hangs".into(),
            runtime: ToolRuntime::Python,
            capabilities: vec![],
            entrypoint: "sleep.py".into(),
            timeout_ms: 300,
        };
        let err = forge
            .create_and_verify_tool(sleeper, "import time\ntime.sleep(5)\n", json!({}))
            .unwrap_err()
            .to_string();
        assert!(err.contains("timed out"));

        assert!(forge.delete_tool("adder").unwrap());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn catalog_summary_lists_and_caps_tools() {
        let dir = std::env::temp_dir().join(format!("paradox-forge-cat-{}", uuid::Uuid::new_v4()));
        let forge = ToolForge::new(dir.clone(), vec![ToolCapability::FsRead, ToolCapability::Clock]);
        for i in 0..3 {
            let m = ToolManifest {
                name: format!("tool_{i}"),
                description: format!("helper {i}"),
                runtime: ToolRuntime::Python,
                capabilities: vec![ToolCapability::Clock],
                entrypoint: "tool.py".into(),
                timeout_ms: 5_000,
            };
            forge
                .create_and_verify_tool(m, "import sys,json\nprint('{}')\n", json!({}))
                .unwrap();
        }
        let summary = forge.catalog_summary(2);
        assert_eq!(summary.lines().count(), 2);
        assert!(summary.contains("tool_0"));
        assert!(summary.contains("Clock"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn failed_repair_cleans_up_dir_and_never_leaves_broken_tool() {
        let dir = std::env::temp_dir().join(format!("paradox-forge-clean-{}", uuid::Uuid::new_v4()));
        let forge = ToolForge::new(dir.clone(), vec![ToolCapability::FsRead]);

        // Net cap rejected BEFORE creating tool dir.
        let net_m = ToolManifest {
            name: "net_probe".into(),
            description: "disallowed net".into(),
            runtime: ToolRuntime::Python,
            capabilities: vec![ToolCapability::Net],
            entrypoint: "tool.py".into(),
            timeout_ms: 5_000,
        };
        assert!(forge
            .create_and_verify_or_cleanup(net_m, "print('{}')\n", json!({}))
            .is_err());
        assert!(!dir.join("net_probe").exists());

        // Broken syntax fails smoke test and cleans up dir cleanly.
        let bad_m = ToolManifest {
            name: "broken_tool".into(),
            description: "bad python".into(),
            runtime: ToolRuntime::Python,
            capabilities: vec![],
            entrypoint: "tool.py".into(),
            timeout_ms: 5_000,
        };
        assert!(forge
            .create_and_verify_or_cleanup(bad_m, "def broken(: pass\n", json!({}))
            .is_err());
        assert!(!dir.join("broken_tool").exists());
        assert!(forge.list_tools().is_empty());
        let _ = fs::remove_dir_all(&dir);
    }
}
