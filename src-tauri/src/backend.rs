//! The [unicore] process of the window: where it comes from, how it starts, and what the window hears about it.
use serde::Serialize;
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Emitter};

#[derive(Serialize, Clone, Default)]
pub struct Info {
    pub phase: String, // idle | setup | starting | ready | error
    pub port: Option<u16>,
    pub token: Option<String>,
    pub message: Option<String>,
    pub log: Option<String>,
}

#[derive(Default)]
pub struct Backend {
    pub info: Info,
    pub data_dir: PathBuf,
    pub resources: Option<PathBuf>,
    child: Option<Child>,
    generation: u64,
    stopping: bool,
}

impl Backend {
    fn log_path(&self) -> PathBuf {
        self.data_dir.join("unicore-pro.log")
    }
}

type Shared = Arc<Mutex<Backend>>;

fn publish(app: &AppHandle, shared: &Shared, info: Info) {
    shared.lock().unwrap().info = info.clone();
    let _ = app.emit("backend", info);
}

fn phase(phase: &str, message: &str) -> Info {
    Info { phase: phase.into(), message: Some(message.into()), ..Default::default() }
}

pub fn log_tail(backend: &Backend, lines: usize) -> String {
    let mut text = String::new();
    if let Ok(mut file) = File::open(backend.log_path()) {
        let size = file.metadata().map(|m| m.len()).unwrap_or(0);
        let _ = file.seek(SeekFrom::Start(size.saturating_sub(64 * 1024)));
        let _ = file.read_to_string(&mut text);
    }
    let all: Vec<&str> = text.lines().collect();
    all[all.len().saturating_sub(lines)..].join("\n")
}

fn log(path: &Path, line: &str) {
    if let Ok(mut file) = OpenOptions::new().create(true).append(true).open(path) {
        let _ = writeln!(file, "{line}");
    }
}

fn token() -> String {
    format!("{}{}", uuid::Uuid::new_v4().simple(), uuid::Uuid::new_v4().simple())
}

#[cfg(windows)]
fn quiet(command: &mut Command) -> &mut Command {
    use std::os::windows::process::CommandExt;
    command.creation_flags(0x0800_0000) // CREATE_NO_WINDOW: no console flashes
}
#[cfg(not(windows))]
fn quiet(command: &mut Command) -> &mut Command {
    command
}

/// A GUI app on macOS starts with a bare PATH: add the places Python and uv usually live.
fn search_path() -> String {
    let mut parts: Vec<String> = std::env::var("PATH").unwrap_or_default().split(if cfg!(windows) { ';' } else { ':' }).map(String::from).collect();
    if !cfg!(windows) {
        let home = std::env::var("HOME").unwrap_or_default();
        for extra in ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", &format!("{home}/.local/bin"), &format!("{home}/.cargo/bin")] {
            if !parts.iter().any(|p| p == extra) {
                parts.push(extra.to_string());
            }
        }
    }
    parts.join(if cfg!(windows) { ";" } else { ":" })
}

fn find_on_path(name: &str) -> Option<PathBuf> {
    let exts: Vec<&str> = if cfg!(windows) { vec![".exe", ".cmd", ".bat", ""] } else { vec![""] };
    for dir in std::env::split_paths(&search_path()) {
        for ext in &exts {
            let candidate = dir.join(format!("{name}{ext}"));
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn venv_program(venv: &Path, name: &str) -> PathBuf {
    if cfg!(windows) { venv.join("Scripts").join(format!("{name}.exe")) } else { venv.join("bin").join(name) }
}

/// A Python 3.12 or 3.13 to build the private runtime with.
fn find_python() -> Option<Vec<String>> {
    let mut candidates: Vec<Vec<String>> = Vec::new();
    if cfg!(windows) {
        for v in ["-3.13", "-3.12"] {
            candidates.push(vec!["py".into(), v.into()]);
        }
        candidates.push(vec!["python".into()]);
    } else {
        for name in ["python3.13", "python3.12", "python3"] {
            if let Some(path) = find_on_path(name) {
                candidates.push(vec![path.to_string_lossy().into()]);
            }
        }
    }
    for candidate in candidates {
        let mut command = Command::new(&candidate[0]);
        command.args(&candidate[1..]).args(["-c", "import sys; print(int((3,12) <= sys.version_info[:2] < (3,14)))"]).env("PATH", search_path());
        if let Ok(out) = quiet(&mut command).output() {
            if out.status.success() && String::from_utf8_lossy(&out.stdout).trim() == "1" {
                return Some(candidate);
            }
        }
    }
    None
}

fn run_step(app: &AppHandle, shared: &Shared, log_file: &Path, message: &str, program: &[String], args: &[&str]) -> Result<(), String> {
    publish(app, shared, phase("setup", message));
    log(log_file, &format!("$ {} {}", program.join(" "), args.join(" ")));
    let mut command = Command::new(&program[0]);
    command.args(&program[1..]).args(args).env("PATH", search_path()).stdin(Stdio::null());
    let out = quiet(&mut command).output().map_err(|e| format!("{message}: {e}"))?;
    log(log_file, &String::from_utf8_lossy(&out.stdout));
    log(log_file, &String::from_utf8_lossy(&out.stderr));
    if out.status.success() { Ok(()) } else { Err(format!("{message} — не вышло (подробности в журнале)")) }
}

/// Where `unicore` comes from: UNICORE_PRO_UNICORE, the private runtime (made from the bundled wheel on first
/// run, and again when the app brings a newer one), or a `unicore` already on PATH.
fn runtime(app: &AppHandle, shared: &Shared) -> Result<PathBuf, String> {
    if let Ok(path) = std::env::var("UNICORE_PRO_UNICORE") {
        return Ok(PathBuf::from(path));
    }
    let (data, resources, log_file) = {
        let b = shared.lock().unwrap();
        (b.data_dir.clone(), b.resources.clone(), b.log_path())
    };
    let bundled_dir = resources.map(|dir| dir.join("backend"));
    let mut wheel = bundled_dir
        .as_ref()
        .and_then(|dir| fs::read_dir(dir).ok())
        .and_then(|entries| entries.filter_map(|e| e.ok()).map(|e| e.path()).find(|p| p.extension().map_or(false, |x| x == "whl")));
    // A newer engine from the update channel (updates.rs) wins over the one inside the app.
    if let Some((version, path)) = crate::updates::pending(&data) {
        let bundled = bundled_dir.as_ref().and_then(|d| fs::read_to_string(d.join("core-version.txt")).ok()).unwrap_or_default();
        if wheel.is_none() || crate::updates::numbers(&version) > crate::updates::numbers(&bundled) {
            wheel = Some(path);
        }
    }
    let venv = data.join("runtime");
    let unicore = venv_program(&venv, "unicore");
    if let Some(wheel) = wheel {
        let stamp = venv.join("installed-from.txt");
        // The wheel keeps one name across [unicore] releases: its bytes say whether the runtime is current.
        let bytes = fs::read(&wheel).map_err(|e| e.to_string())?;
        let hash = bytes.iter().fold(0xcbf2_9ce4_8422_2325u64, |h, b| (h ^ *b as u64).wrapping_mul(0x100_0000_01b3));
        let name = format!("{} {:016x}", wheel.file_name().unwrap().to_string_lossy(), hash);
        if unicore.is_file() && fs::read_to_string(&stamp).map_or(false, |s| s.trim() == name) {
            return Ok(unicore);
        }
        let python = find_python().ok_or_else(|| {
            "Нужен Python 3.12 или 3.13. macOS: brew install python@3.13 · Windows: winget install Python.Python.3.13 · Linux: пакет python3.12 (или новее, до 3.13)".to_string()
        })?;
        if !venv_program(&venv, "python").is_file() {
            let target = venv.to_string_lossy().to_string();
            run_step(app, shared, &log_file, "Создаю среду Python для [unicore]…", &python, &["-m", "venv", &target])?;
        }
        let pip = vec![venv_program(&venv, "python").to_string_lossy().to_string()];
        let wheel_text = wheel.to_string_lossy().to_string();
        run_step(app, shared, &log_file, "Ставлю [unicore]…", &pip, &["-m", "pip", "install", "--disable-pip-version-check", "--quiet", &wheel_text])?;
        // The package keeps its version number across [unicore] releases: pip would call it «already satisfied».
        run_step(app, shared, &log_file, "Обновляю [unicore]…", &pip, &["-m", "pip", "install", "--force-reinstall", "--no-deps", "--disable-pip-version-check", "--quiet", &wheel_text])?;
        let _ = fs::write(&stamp, &name);
        return Ok(unicore);
    }
    if unicore.is_file() {
        return Ok(unicore);
    }
    find_on_path("unicore").ok_or_else(|| "Не найден [unicore]: в этой сборке нет встроенного пакета. Укажите программу в UNICORE_PRO_UNICORE.".to_string())
}

pub fn start(app: AppHandle, shared: Shared, project: String) -> Info {
    {
        let mut b = shared.lock().unwrap();
        if matches!(b.info.phase.as_str(), "setup" | "starting" | "ready") {
            return b.info.clone();
        }
        b.generation += 1;
        b.stopping = false;
        b.info = phase("starting", "Запускаю [unicore]…");
    }
    let info = shared.lock().unwrap().info.clone();
    thread::spawn(move || {
        if let Err(message) = launch(&app, &shared, &project) {
            let mut info = phase("error", &message);
            info.log = Some(log_tail(&shared.lock().unwrap(), 60));
            publish(&app, &shared, info);
        }
    });
    info
}

fn launch(app: &AppHandle, shared: &Shared, project: &str) -> Result<(), String> {
    let program = runtime(app, shared)?;
    publish(app, shared, phase("starting", "Запускаю [unicore]…"));
    let secret = token();
    let log_file = shared.lock().unwrap().log_path();
    log(&log_file, &format!("--- start {} --project {project}", program.display()));
    let stderr = OpenOptions::new().create(true).append(true).open(&log_file).map_err(|e| e.to_string())?;
    // Windows: the venv's python itself, not the Scripts\unicore.exe shim — stopping the shim left python.exe
    // running (and holding the port and the project) when the window closed or switched folders.
    let shim_python = program.parent().map(|dir| dir.join("python.exe"));
    let direct = cfg!(windows) && shim_python.as_ref().map_or(false, |p| p.is_file());
    let mut command = if direct { Command::new(shim_python.unwrap()) } else { Command::new(&program) };
    if direct {
        command.args(["-m", "unicore"]);
    }
    command
        .args(["chat", "--ultra", "--project", project, "--serve", "0"]) // --ultra: Workflow and Pro are available
        .current_dir(project)
        .env("UNICORE_SERVE_TOKEN", &secret)
        .env("PYTHONUTF8", "1")
        .env("UNICORE_DEVICE_KIND", "pro")
        .env("PATH", search_path())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(stderr));
    let mut child = quiet(&mut command).spawn().map_err(|e| format!("Не запустился {}: {e}", program.display()))?;
    let stdout = child.stdout.take().unwrap();
    let generation = {
        let mut b = shared.lock().unwrap();
        b.child = Some(child);
        b.generation
    };
    // The first line of stdout names the port; the rest goes to the journal.
    let (sender, receiver) = std::sync::mpsc::channel::<u16>();
    let journal = log_file.clone();
    thread::spawn(move || {
        let mut sent = false;
        for line in BufReader::new(stdout).lines().map_while(Result::ok) {
            if !sent && line.contains("\"unicore_serve\"") {
                if let Ok(value) = serde_json::from_str::<serde_json::Value>(&line) {
                    if let Some(port) = value.get("port").and_then(|p| p.as_u64()) {
                        let _ = sender.send(port as u16);
                        sent = true;
                        continue;
                    }
                }
            }
            log(&journal, &line);
        }
    });
    let started = Instant::now();
    let port = loop {
        if let Ok(port) = receiver.recv_timeout(Duration::from_millis(200)) {
            break port;
        }
        let exited = shared.lock().unwrap().child.as_mut().map_or(true, |c| c.try_wait().ok().flatten().is_some());
        if exited {
            return Err("[unicore] закрылся при запуске.".into());
        }
        if started.elapsed() > Duration::from_secs(120) {
            stop(shared);
            return Err("[unicore] не ответил за две минуты.".into());
        }
    };
    publish(app, shared, Info { phase: "ready".into(), port: Some(port), token: Some(secret), ..Default::default() });
    // Watch it: if it ends on its own, the window says so (and can start it again from the start screen).
    let app = app.clone();
    let shared = shared.clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_millis(500));
        let mut b = shared.lock().unwrap();
        if b.generation != generation || b.stopping {
            return;
        }
        let done = b.child.as_mut().map_or(true, |c| c.try_wait().ok().flatten().is_some());
        if done {
            b.child = None;
            drop(b);
            let mut info = phase("error", "[unicore] завершился. Откройте папку, чтобы продолжить.");
            info.log = Some(log_tail(&shared.lock().unwrap(), 60));
            publish(&app, &shared, info);
            return;
        }
    });
    Ok(())
}

pub fn stop(shared: &Shared) {
    let mut b = shared.lock().unwrap();
    b.stopping = true;
    if let Some(mut child) = b.child.take() {
        let _ = child.kill();
        let _ = child.wait();
    }
    b.info = Info { phase: "idle".into(), ..Default::default() };
}
