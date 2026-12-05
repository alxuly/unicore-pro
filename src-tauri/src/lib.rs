//! [unicore] pro: a window around the [unicore] backend (`unicore chat --serve`, web_shell.py).
//! The app finds or prepares the runtime (the bundled [unicore] wheel in a private Python venv, or an
//! existing `unicore`), starts it on 127.0.0.1 with a fresh token, tells the window the port and keeps it alive.
mod backend;
mod updates;

use backend::{Backend, Info};
use std::sync::{Arc, Mutex};
use tauri::{Manager, RunEvent, State};

type Shared = Arc<Mutex<Backend>>;

#[tauri::command]
fn backend_info(state: State<'_, Shared>) -> Info {
    state.lock().unwrap().info.clone()
}

#[tauri::command]
fn start_backend(app: tauri::AppHandle, state: State<'_, Shared>, project: String) -> Info {
    backend::start(app, state.inner().clone(), project)
}

#[tauri::command]
fn backend_log(state: State<'_, Shared>) -> String {
    backend::log_tail(&state.lock().unwrap(), 400)
}

#[tauri::command]
fn restart_backend(app: tauri::AppHandle, state: State<'_, Shared>, project: String) -> Info {
    backend::stop(state.inner());
    backend::start(app, state.inner().clone(), project)
}

#[tauri::command]
async fn updates_check(state: State<'_, Shared>, core: Option<String>) -> Result<updates::Status, String> {
    let data = state.lock().unwrap().data_dir.clone();
    tauri::async_runtime::spawn_blocking(move || updates::check(&data, core)).await.map_err(|e| e.to_string())
}

#[tauri::command]
async fn updates_fetch_core(state: State<'_, Shared>) -> Result<String, String> {
    let data = state.lock().unwrap().data_dir.clone();
    tauri::async_runtime::spawn_blocking(move || updates::fetch_core(&data)).await.map_err(|e| e.to_string())?
}

/// The app itself: the Tauri updater against the channel's latest.json (signed bundles), then a restart.
#[cfg(desktop)]
#[tauri::command]
async fn updates_install_app(app: tauri::AppHandle) -> Result<bool, String> {
    use tauri_plugin_updater::UpdaterExt;
    let key = updates::pubkey().ok_or("в этой сборке нет ключа подписи обновлений — поставьте новую версию вручную")?;
    let token = updates::token().ok_or("канал обновлений не настроен")?;
    let url = tauri::async_runtime::spawn_blocking(updates::app_manifest_url).await.map_err(|e| e.to_string())??;
    let updater = app
        .updater_builder()
        .pubkey(key)
        .endpoints(vec![url.parse().map_err(|e: url::ParseError| e.to_string())?])
        .map_err(|e| e.to_string())?
        .header("Authorization", format!("Bearer {}", token))
        .map_err(|e| e.to_string())?
        .header("Accept", "application/octet-stream")
        .map_err(|e| e.to_string())?
        .build()
        .map_err(|e| e.to_string())?;
    let Some(update) = updater.check().await.map_err(|e| e.to_string())? else { return Ok(false) };
    update.download_and_install(|_, _| {}, || {}).await.map_err(|e| e.to_string())?;
    app.restart();
}

/// On the phone the app comes through TestFlight / the App Store.
#[cfg(mobile)]
#[tauri::command]
async fn updates_install_app() -> Result<bool, String> {
    Err("на телефоне приложение обновляется через TestFlight".into())
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let shared: Shared = Arc::new(Mutex::new(Backend::default()));
    #[allow(unused_mut)]
    let mut builder = tauri::Builder::default().plugin(tauri_plugin_dialog::init());
    // the updater only with the signature key's public half (a build without it never offers an app update)
    #[cfg(desktop)]
    if let Some(key) = updates::pubkey() {
        builder = builder.plugin(tauri_plugin_updater::Builder::new().pubkey(key).build());
    }
    let app = builder
        .manage(shared.clone())
        .invoke_handler(tauri::generate_handler![backend_info, start_backend, backend_log, restart_backend, updates_check,
                                                 updates_fetch_core, updates_install_app])
        .setup(|app| {
            let dir = app.path().app_data_dir()?;
            std::fs::create_dir_all(&dir).ok();
            app.state::<Shared>().lock().unwrap().data_dir = dir;
            app.state::<Shared>().lock().unwrap().resources = app.path().resource_dir().ok();
            // `unicore-pro /path/to/project` (or «Открыть с помощью» a folder): straight into that project.
            if let Some(folder) = std::env::args().skip(1).find(|a| !a.starts_with('-')) {
                let path = std::path::Path::new(&folder);
                if path.is_dir() {
                    let full = std::fs::canonicalize(path).unwrap_or(path.to_path_buf());
                    let text = full.to_string_lossy().trim_start_matches(r"\\?\").to_string();
                    backend::start(app.handle().clone(), app.state::<Shared>().inner().clone(), text);
                }
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("unicore pro: the window could not start");
    app.run(move |_, event| {
        if let RunEvent::Exit = event {
            backend::stop(&shared);
        }
    });
}
