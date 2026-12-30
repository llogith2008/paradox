//! Safe filesystem path validation that blocks traversal, symlinks escaping roots,
//! and sensitive secret files/directories.

use std::fs;
use std::path::{Component, Path, PathBuf};

use crate::PlatformError;

/// Determine default allowed root directories (user home directory, falling back to cwd).
pub fn default_allowed_roots() -> Vec<PathBuf> {
    if let Some(home) = user_home_dir() {
        return vec![home];
    }
    match std::env::current_dir() {
        Ok(dir) => vec![dir],
        Err(_) => Vec::new(),
    }
}

fn user_home_dir() -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    {
        if let Some(profile) = std::env::var_os("USERPROFILE") {
            if !profile.is_empty() {
                return Some(PathBuf::from(profile));
            }
        }
        if let (Some(drive), Some(path)) =
            (std::env::var_os("HOMEDRIVE"), std::env::var_os("HOMEPATH"))
        {
            let mut combined = drive;
            combined.push(path);
            if !combined.is_empty() {
                return Some(PathBuf::from(combined));
            }
        }
        None
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::env::var_os("HOME")
            .filter(|h| !h.is_empty())
            .map(PathBuf::from)
    }
}

fn expand_tilde(raw: &str) -> PathBuf {
    if raw == "~" {
        if let Some(home) = user_home_dir() {
            return home;
        }
    } else if let Some(rest) = raw.strip_prefix("~/").or_else(|| raw.strip_prefix("~\\")) {
        if let Some(home) = user_home_dir() {
            return home.join(rest);
        }
    }
    PathBuf::from(raw)
}

/// Check whether any component of `path` identifies a sensitive secret file or directory.
///
/// Always blocks: `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`,
/// `.ssh/`, `vault/`, `secrets.enc`, `auth_master.key`, `node_host_ed25519.key`,
/// and `credentials*` (case-insensitive).
pub fn is_sensitive_path(path: &Path) -> bool {
    for comp in path.components() {
        if let Component::Normal(os_name) = comp {
            let name = os_name.to_string_lossy().to_ascii_lowercase();
            if is_sensitive_component(&name) {
                return true;
            }
        }
    }
    false
}

fn is_sensitive_component(lower_name: &str) -> bool {
    // Sensitive directories (also blocked when targeted directly).
    if matches!(
        lower_name,
        ".ssh" | "vault" | ".aws" | ".gnupg" | ".kube" | ".docker" | ".paradox"
    ) {
        return true;
    }

    // Exact secret filenames.
    if matches!(
        lower_name,
        ".env"
            | "secrets.enc"
            | "auth_master.key"
            | "node_host_ed25519.key"
            | "authorized_keys"
            | ".netrc"
            | ".npmrc"
            | ".pypirc"
            | ".git-credentials"
    ) {
        return true;
    }

    // Prefix patterns.
    if lower_name.starts_with(".env.")
        || lower_name.starts_with("id_rsa")
        || lower_name.starts_with("id_ed25519")
        || lower_name.starts_with("id_ecdsa")
        || lower_name.starts_with("id_dsa")
        || lower_name.starts_with("credentials")
    {
        return true;
    }

    // Key/certificate/vault extensions.
    if lower_name.ends_with(".pem")
        || lower_name.ends_with(".key")
        || lower_name.ends_with(".p12")
        || lower_name.ends_with(".pfx")
        || lower_name.ends_with(".kdbx")
        || lower_name.ends_with(".jks")
        || lower_name.ends_with(".ppk")
    {
        return true;
    }

    false
}

/// Check whether a string path is safe for virtual (in-memory) backends,
/// rejecting null bytes, traversal components, and sensitive secret patterns.
pub(crate) fn validate_virtual_path(path: &str) -> Result<PathBuf, PlatformError> {
    if path.trim().is_empty() {
        return Err(PlatformError::InvalidPath("path is empty".into()));
    }
    if path.contains('\0') {
        return Err(PlatformError::InvalidPath("path contains null byte".into()));
    }
    let candidate = PathBuf::from(path);
    for comp in candidate.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(PlatformError::InvalidPath(format!(
                "path traversal rejected: {path}"
            )));
        }
    }
    if is_sensitive_path(&candidate) {
        return Err(PlatformError::SensitivePathBlocked(format!(
            "access to sensitive path denied: {path}"
        )));
    }
    Ok(candidate)
}

/// Validate and resolve a filesystem path safely.
///
/// - Rejects empty strings and null bytes.
/// - Rejects sensitive files and directories both before and after canonicalization.
/// - Resolves symlinks via canonicalization (and rejects broken symlinks).
/// - Enforces containment within `allowed_roots` (defaults to user home directory).
/// - For non-existent paths (e.g., new files for write), canonicalizes the deepest
///   existing ancestor and rejects any `..` segments in the non-existent tail.
pub fn validate_safe_path(
    path: &str,
    allowed_roots: Option<&[PathBuf]>,
    for_write: bool,
) -> Result<PathBuf, PlatformError> {
    if path.trim().is_empty() {
        return Err(PlatformError::InvalidPath("path is empty".into()));
    }
    if path.contains('\0') {
        return Err(PlatformError::InvalidPath("path contains null byte".into()));
    }

    let roots: Vec<PathBuf> = match allowed_roots {
        Some(slice) => {
            if slice.is_empty() {
                return Err(PlatformError::InvalidPath(
                    "no allowed roots configured".into(),
                ));
            }
            slice.to_vec()
        }
        None => {
            let defaults = default_allowed_roots();
            if defaults.is_empty() {
                return Err(PlatformError::InvalidPath(
                    "unable to determine default allowed root".into(),
                ));
            }
            defaults
        }
    };

    let mut canonical_roots = Vec::with_capacity(roots.len());
    for root in &roots {
        if let Ok(canon) = fs::canonicalize(root) {
            canonical_roots.push(canon);
        }
    }
    if canonical_roots.is_empty() {
        return Err(PlatformError::InvalidPath(
            "none of the configured allowed roots exist".into(),
        ));
    }

    let expanded = expand_tilde(path);

    // Block obviously sensitive paths early before touching symlink targets.
    if is_sensitive_path(&expanded) {
        return Err(PlatformError::SensitivePathBlocked(format!(
            "access to sensitive path denied: {path}"
        )));
    }

    let candidate = if expanded.is_absolute() {
        expanded
    } else {
        canonical_roots[0].join(expanded)
    };

    // Detect broken symlinks explicitly (metadata fails, symlink_metadata succeeds).
    let resolved = match fs::symlink_metadata(&candidate) {
        Ok(meta) => {
            let canon = fs::canonicalize(&candidate).map_err(|err| {
                if meta.file_type().is_symlink() {
                    PlatformError::InvalidPath(format!(
                        "broken or disallowed symlink '{path}': {err}"
                    ))
                } else {
                    PlatformError::Io(err)
                }
            })?;
            if is_sensitive_path(&canon) {
                return Err(PlatformError::SensitivePathBlocked(format!(
                    "symlink resolves to sensitive path: {path}"
                )));
            }
            canon
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            resolve_nonexistent(&candidate, path, for_write)?
        }
        Err(err) => return Err(PlatformError::Io(err)),
    };

    if is_sensitive_path(&resolved) {
        return Err(PlatformError::SensitivePathBlocked(format!(
            "access to sensitive path denied: {path}"
        )));
    }

    let within_root = canonical_roots
        .iter()
        .any(|root| resolved.starts_with(root));
    if !within_root {
        return Err(PlatformError::InvalidPath(format!(
            "path escapes allowed roots: {path}"
        )));
    }

    // For writes, make sure the existing parent (if any) is not a symlink to outside/sensitive
    // (already ensured above by canonicalizing the deepest existing ancestor).
    Ok(resolved)
}

fn resolve_nonexistent(
    candidate: &Path,
    raw_input: &str,
    for_write: bool,
) -> Result<PathBuf, PlatformError> {
    let mut current = candidate;
    let mut tail: Vec<std::ffi::OsString> = Vec::new();

    loop {
        match fs::symlink_metadata(current) {
            Ok(meta) => {
                if meta.file_type().is_symlink() && fs::canonicalize(current).is_err() {
                    return Err(PlatformError::InvalidPath(format!(
                        "broken symlink in path '{raw_input}'"
                    )));
                }
                let base = fs::canonicalize(current).map_err(PlatformError::Io)?;
                if for_write && !base.is_dir() {
                    return Err(PlatformError::InvalidPath(format!(
                        "parent path is not a directory: {raw_input}"
                    )));
                }
                let mut rebuilt = base;
                for part in tail.into_iter().rev() {
                    rebuilt.push(part);
                }
                return Ok(rebuilt);
            }
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                match (current.file_name(), current.parent()) {
                    (Some(name), Some(parent)) => {
                        let name_path = Path::new(name);
                        if matches!(
                            name_path.components().next(),
                            Some(Component::ParentDir)
                        ) {
                            return Err(PlatformError::InvalidPath(format!(
                                "path traversal rejected: {raw_input}"
                            )));
                        }
                        if name == ".." {
                            return Err(PlatformError::InvalidPath(format!(
                                "path traversal rejected: {raw_input}"
                            )));
                        }
                        tail.push(name.to_os_string());
                        current = parent;
                    }
                    _ => {
                        return Err(PlatformError::InvalidPath(format!(
                            "cannot resolve path: {raw_input}"
                        )));
                    }
                }
            }
            Err(err) => return Err(PlatformError::Io(err)),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "paradox_fs_safe_{label}_{}_{}",
            std::process::id(),
            nanos
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn allows_normal_file_inside_root() {
        let root = make_temp_dir("allow");
        let file = root.join("notes.txt");
        fs::write(&file, "hello").unwrap();

        let resolved = validate_safe_path(
            file.to_str().unwrap(),
            Some(std::slice::from_ref(&root)),
            false,
        )
        .unwrap();
        assert_eq!(resolved, fs::canonicalize(&file).unwrap());

        let new_file = root.join("sub").join("new.txt");
        let resolved_write = validate_safe_path(
            new_file.to_str().unwrap(),
            Some(std::slice::from_ref(&root)),
            true,
        )
        .unwrap();
        assert!(resolved_write.starts_with(fs::canonicalize(&root).unwrap()));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn blocks_traversal_null_and_empty() {
        let root = make_temp_dir("traversal");
        let escape = format!("{}/../etc/passwd", root.display());
        assert!(matches!(
            validate_safe_path(&escape, Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::InvalidPath(_))
        ));
        assert!(matches!(
            validate_safe_path("../secret.txt", Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::InvalidPath(_))
        ));
        assert!(matches!(
            validate_safe_path("missing/../../outside.txt", Some(std::slice::from_ref(&root)), true),
            Err(PlatformError::InvalidPath(_))
        ));
        assert!(matches!(
            validate_safe_path("abc\0def", Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::InvalidPath(_))
        ));
        assert!(matches!(
            validate_safe_path("   ", Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::InvalidPath(_))
        ));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn blocks_sensitive_files_and_dirs() {
        let root = make_temp_dir("sensitive");
        let blocked_rel = [
            ".env",
            ".env.local",
            ".env.production",
            "server.pem",
            "private.key",
            "id_rsa",
            "id_rsa.pub",
            "id_ed25519",
            "id_ed25519_work",
            ".ssh/id_ed25519",
            ".ssh/config",
            "vault/secrets.enc",
            "secrets.enc",
            "auth_master.key",
            "node_host_ed25519.key",
            "credentials.json",
            "CREDENTIALS.TOML",
        ];
        for rel in blocked_rel {
            let p = root.join(rel);
            let res = validate_safe_path(
                p.to_str().unwrap(),
                Some(std::slice::from_ref(&root)),
                false,
            );
            assert!(
                matches!(res, Err(PlatformError::SensitivePathBlocked(_))),
                "expected {rel} to be blocked, got {res:?}"
            );
        }

        let _ = fs::remove_dir_all(&root);
    }

    #[cfg(unix)]
    #[test]
    fn blocks_symlinks_escaping_root_or_pointing_to_env() {
        use std::os::unix::fs::symlink;

        let root = make_temp_dir("symlink_root");
        let outside = make_temp_dir("symlink_outside");
        let outside_file = outside.join("secret.txt");
        fs::write(&outside_file, "top-secret").unwrap();

        let env_file = root.join(".env");
        fs::write(&env_file, "TOKEN=nope").unwrap();

        let link_outside = root.join("escape_link.txt");
        symlink(&outside_file, &link_outside).unwrap();

        let link_env = root.join("innocent.txt");
        symlink(&env_file, &link_env).unwrap();

        let link_broken = root.join("broken_link.txt");
        symlink(outside.join("does_not_exist"), &link_broken).unwrap();

        assert!(matches!(
            validate_safe_path(link_outside.to_str().unwrap(), Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::InvalidPath(_))
        ));
        assert!(matches!(
            validate_safe_path(link_env.to_str().unwrap(), Some(std::slice::from_ref(&root)), false),
            Err(PlatformError::SensitivePathBlocked(_))
        ));
        assert!(matches!(
            validate_safe_path(link_broken.to_str().unwrap(), Some(std::slice::from_ref(&root)), true),
            Err(PlatformError::InvalidPath(_))
        ));

        let _ = fs::remove_dir_all(&root);
        let _ = fs::remove_dir_all(&outside);
    }
}
