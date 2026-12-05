//! The update channel: the releases of this public repository (alxuly/unicore-pro), read without a key.
//! * `v0.x.y` — the app itself: signed bundles and latest.json for the Tauri updater;
//! * `core-v4.3.N` — the engine as a wheel with core-latest.json ({version, wheel, sha256}), installed into the
//!   app's own Python runtime on the next start: a new engine without a new app.
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub const REPO: &str = "alxuly/unicore-pro";

pub fn token() -> Option<String> {
    if cfg!(debug_assertions) {
        if let Ok(key) = std::env::var("UNICORE_UPDATE_TOKEN_TEST") {
            return Some(key);
        }
    }
    option_env!("UNICORE_UPDATE_TOKEN").filter(|t| !t.trim().is_empty()).map(|t| t.to_string())
}

pub fn pubkey() -> Option<&'static str> {
    option_env!("UNICORE_UPDATER_PUBKEY").filter(|t| !t.trim().is_empty())
}

#[derive(Serialize, Default, Clone)]
pub struct Status {
    pub configured: bool,
    pub app_current: String,
    pub app_latest: Option<String>,
    pub app_notes: Option<String>,
    pub app_newer: bool,
    pub app_installable: bool,
    pub core_current: Option<String>,
    pub core_latest: Option<String>,
    pub core_notes: Option<String>,
    pub core_newer: bool,
    pub core_pending: Option<String>,
    pub error: Option<String>,
}

/// GitHub's API; a debug build can be pointed at a local fake (UNICORE_UPDATE_API) for tests — a release build cannot.
fn base() -> String {
    if cfg!(debug_assertions) {
        if let Ok(url) = std::env::var("UNICORE_UPDATE_API") {
            return url.trim_end_matches('/').to_string();
        }
    }
    "https://api.github.com".to_string()
}

fn client() -> Result<reqwest::blocking::Client, String> {
    reqwest::blocking::Client::builder()
        .user_agent(concat!("unicore-pro/", env!("CARGO_PKG_VERSION")))
        .timeout(Duration::from_secs(600))
        .connect_timeout(Duration::from_secs(15))
        .build()
        .map_err(|e| e.to_string())
}

fn api(path: &str) -> Result<Value, String> {
    // a public channel answers without a key; a private one needs the key baked in at build time
    let mut request = client()?.get(format!("{}/repos/{REPO}{path}", base()));
    if let Some(key) = token() {
        request = request.bearer_auth(key);
    }
    let response = request
        .header("Accept", "application/vnd.github+json")
        .header("X-GitHub-Api-Version", "2022-11-28")
        .send()
        .map_err(|e| format!("нет связи с GitHub: {e}"))?;
    let status = response.status();
    if status.as_u16() == 401 || status.as_u16() == 403 || status.as_u16() == 404 {
        return Err(format!("ключ канала обновлений не подходит ({status}): у него должно быть право читать {REPO}"));
    }
    if !status.is_success() {
        return Err(format!("GitHub ответил {status}"));
    }
    response.json::<Value>().map_err(|e| e.to_string())
}

/// An asset's bytes. GitHub answers with a redirect to its storage; reqwest drops the key on the way there.
fn download(asset_id: u64) -> Result<Vec<u8>, String> {
    let mut request = client()?.get(format!("{}/repos/{REPO}/releases/assets/{asset_id}", base()));
    if let Some(key) = token() {
        request = request.bearer_auth(key);
    }
    let response = request
        .header("Accept", "application/octet-stream")
        .send()
        .map_err(|e| format!("не скачалось: {e}"))?;
    if !response.status().is_success() {
        return Err(format!("не скачалось: GitHub ответил {}", response.status()));
    }
    Ok(response.bytes().map_err(|e| e.to_string())?.to_vec())
}

/// "v0.2.1" / "core-v4.3.75" / "R4.3.75" → [0, 2, 1]; the numbers only.
pub fn numbers(text: &str) -> Vec<u64> {
    text.split(|c: char| !c.is_ascii_digit()).filter(|p| !p.is_empty()).filter_map(|p| p.parse().ok()).collect()
}

fn newest<'a>(releases: &'a [Value], prefix: &str) -> Option<&'a Value> {
    releases
        .iter()
        .filter(|r| !r["draft"].as_bool().unwrap_or(false))
        .filter(|r| {
            let tag = r["tag_name"].as_str().unwrap_or("");
            tag.starts_with(prefix) && (prefix != "v" || !tag.starts_with("core-"))
        })
        .max_by(|a, b| numbers(a["tag_name"].as_str().unwrap_or("")).cmp(&numbers(b["tag_name"].as_str().unwrap_or(""))))
}

fn asset(release: &Value, wanted: impl Fn(&str) -> bool) -> Option<(u64, String)> {
    release["assets"].as_array()?.iter().find_map(|a| {
        let name = a["name"].as_str()?;
        if wanted(name) { Some((a["id"].as_u64()?, name.to_string())) } else { None }
    })
}

fn releases() -> Result<Vec<Value>, String> {
    Ok(api("/releases?per_page=40")?.as_array().cloned().unwrap_or_default())
}

pub fn pending(data_dir: &Path) -> Option<(String, PathBuf)> {
    let text = fs::read_to_string(data_dir.join("updates").join("core.json")).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let wheel = PathBuf::from(value["path"].as_str()?);
    if wheel.is_file() { Some((value["version"].as_str()?.to_string(), wheel)) } else { None }
}

pub fn check(data_dir: &Path, core_current: Option<String>) -> Status {
    let mut status = Status {
        configured: true,
        app_current: env!("CARGO_PKG_VERSION").to_string(),
        core_current: core_current.clone(),
        core_pending: pending(data_dir).map(|(v, _)| v),
        ..Default::default()
    };
    if !status.configured {
        return status;
    }
    let list = match releases() {
        Ok(list) => list,
        Err(e) => {
            status.error = Some(e);
            return status;
        }
    };
    if let Some(app) = newest(&list, "v") {
        let tag = app["tag_name"].as_str().unwrap_or("").to_string();
        status.app_newer = numbers(&tag) > numbers(&status.app_current);
        status.app_installable = pubkey().is_some() && asset(app, |n| n == "latest.json").is_some();
        status.app_notes = app["body"].as_str().map(|s| s.to_string());
        status.app_latest = Some(tag.trim_start_matches('v').to_string());
    }
    if let Some(core) = newest(&list, "core-v") {
        let tag = core["tag_name"].as_str().unwrap_or("").trim_start_matches("core-v").to_string();
        let have = status.core_pending.clone().or(core_current).unwrap_or_default();
        status.core_newer = numbers(&tag) > numbers(&have);
        status.core_notes = core["body"].as_str().map(|s| s.to_string());
        status.core_latest = Some(tag);
    }
    status
}

/// Download the newest core wheel, check its SHA-256 and leave it for the next start of the backend.
pub fn fetch_core(data_dir: &Path) -> Result<String, String> {
    let list = releases()?;
    let release = newest(&list, "core-v").ok_or("в канале нет выпусков [unicore]")?;
    let (manifest_id, _) = asset(release, |n| n == "core-latest.json").ok_or("в выпуске нет core-latest.json")?;
    let manifest: Value = serde_json::from_slice(&download(manifest_id)?).map_err(|e| e.to_string())?;
    let version = manifest["version"].as_str().ok_or("core-latest.json без version")?.to_string();
    let wheel_name = manifest["wheel"].as_str().ok_or("core-latest.json без wheel")?.to_string();
    let expected = manifest["sha256"].as_str().ok_or("core-latest.json без sha256")?.to_lowercase();
    if wheel_name.contains('/') || wheel_name.contains('\\') || !wheel_name.ends_with(".whl") {
        return Err("странное имя пакета в core-latest.json".into());
    }
    let (wheel_id, _) = asset(release, |n| n == wheel_name).ok_or("в выпуске нет пакета, названного в core-latest.json")?;
    let bytes = download(wheel_id)?;
    let actual = format!("{:x}", Sha256::digest(&bytes));
    if actual != expected {
        return Err("пакет не совпал по SHA-256 — не ставлю".into());
    }
    let folder = data_dir.join("updates").join(format!("core-{version}"));
    fs::create_dir_all(&folder).map_err(|e| e.to_string())?;
    let path = folder.join(&wheel_name);
    fs::write(&path, &bytes).map_err(|e| e.to_string())?;
    let note = serde_json::json!({ "version": version, "path": path.to_string_lossy() });
    fs::write(data_dir.join("updates").join("core.json"), note.to_string()).map_err(|e| e.to_string())?;
    Ok(version)
}

/// The URL of the newest app release's latest.json, for the Tauri updater (read with the same key).
pub fn app_manifest_url() -> Result<String, String> {
    let list = releases()?;
    let release = newest(&list, "v").ok_or("в канале нет выпусков приложения")?;
    let (id, _) = asset(release, |n| n == "latest.json").ok_or("в выпуске приложения нет latest.json")?;
    Ok(format!("{}/repos/{REPO}/releases/assets/{id}", base()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpListener;

    #[test]
    fn versions_compare_by_numbers() {
        assert!(numbers("v0.10.0") > numbers("v0.9.9"));
        assert!(numbers("core-v4.3.75") > numbers("4.3.74"));
        assert_eq!(numbers("R4.3.75"), vec![4, 3, 75]);
    }

    /// A fake GitHub: the release list, a core-latest.json and a wheel, read with the key; the wheel must match.
    #[test]
    fn core_update_is_found_downloaded_and_checked() {
        let wheel = b"PK fake wheel".to_vec();
        let sha = format!("{:x}", Sha256::digest(&wheel));
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let manifest = format!("{{\"version\": \"4.3.80\", \"wheel\": \"unicore-4.3.80-py3-none-any.whl\", \"sha256\": \"{sha}\"}}");
        let releases = format!(r#"[{{"tag_name": "v0.2.0", "draft": false, "body": "", "assets": []}},
            {{"tag_name": "v9.9.9", "draft": true, "body": "", "assets": []}},
            {{"tag_name": "core-v4.3.80", "draft": false, "body": "новое", "assets": [
              {{"id": 11, "name": "core-latest.json"}}, {{"id": 12, "name": "unicore-4.3.80-py3-none-any.whl"}}]}},
            {{"tag_name": "core-v4.3.79", "draft": false, "body": "", "assets": []}}]"#);
        let served = std::thread::spawn(move || {
            for stream in listener.incoming().take(4) {
                let mut stream = stream.unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                reader.read_line(&mut first).unwrap();
                let mut authorized = false;
                loop {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    if line.to_lowercase().starts_with("authorization: bearer test-key") { authorized = true; }
                    if line == "\r\n" || line.is_empty() { break; }
                }
                let body: Vec<u8> = if !authorized { b"{}".to_vec() }
                    else if first.contains("/releases?") { releases.clone().into_bytes() }
                    else if first.contains("/assets/11") { manifest.clone().into_bytes() }
                    else if first.contains("/assets/12") { wheel.clone() } else { b"[]".to_vec() };
                let status = if authorized { "200 OK" } else { "401 Unauthorized" };
                let _ = write!(stream, "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len());
                let _ = stream.write_all(&body);
                let mut rest = Vec::new();
                let _ = reader.read_to_end(&mut rest);
            }
        });
        std::env::set_var("UNICORE_UPDATE_API", format!("http://127.0.0.1:{port}"));
        std::env::set_var("UNICORE_UPDATE_TOKEN_TEST", "test-key");
        let data = std::env::temp_dir().join(format!("unicore-updates-test-{port}"));
        let status = check(&data, Some("4.3.75".into()));
        assert!(status.configured && status.error.is_none(), "{:?}", status.error);
        assert_eq!(status.core_latest.as_deref(), Some("4.3.80"));
        assert!(status.core_newer && !status.app_newer && status.app_latest.as_deref() == Some("0.2.0"));
        let version = fetch_core(&data).unwrap();
        assert_eq!(version, "4.3.80");
        let (pending_version, path) = pending(&data).unwrap();
        assert_eq!(pending_version, "4.3.80");
        assert_eq!(std::fs::read(path).unwrap(), b"PK fake wheel");
        let _ = std::fs::remove_dir_all(&data);
        served.join().unwrap();
    }
}
