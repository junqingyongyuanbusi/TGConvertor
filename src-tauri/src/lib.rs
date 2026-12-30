use std::fs;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::sync::mpsc;
use std::time::Duration;

use tauri::ipc::{InvokeBody, Request};
use tauri::{Manager, State};
use tauri_plugin_dialog::{DialogExt, FilePath};

struct LoginServer(Mutex<Option<Child>>, Mutex<Option<String>>);

impl Drop for LoginServer {
    fn drop(&mut self) {
        if let Ok(mut child) = self.0.lock() {
            if let Some(mut process) = child.take() {
                let _ = process.kill();
                let _ = process.wait();
            }
        }
    }
}

/// Saves the rendered result through the native macOS Save dialog.
/// The page sends the bytes raw (no base64), with the file name in a header.
#[tauri::command]
async fn save_download(
    app: tauri::AppHandle,
    request: Request<'_>,
) -> Result<Option<String>, String> {
    let InvokeBody::Raw(bytes) = request.body() else {
        return Err("expected a raw file payload".into());
    };
    let name = request
        .headers()
        .get("x-file-name")
        .and_then(|value| value.to_str().ok())
        .filter(|value| !value.is_empty())
        .unwrap_or("download");
    let name = name.rsplit(['/', '\\']).next().unwrap_or("download").to_string();

    let parent = app.get_webview_window("main").ok_or("window unavailable")?;
    let (tx, rx) = mpsc::channel();
    parent
        .dialog()
        .file()
        .set_file_name(&name)
        .save_file(move |path| {
            let _ = tx.send(path);
        });
    let path = rx.recv().map_err(|_| "save dialog closed unexpectedly")?;
    let Some(path) = path else {
        return Ok(None); // user cancelled
    };
    let target = match path {
        FilePath::Path(path) => path,
        FilePath::Url(url) => url
            .to_file_path()
            .map_err(|_| "unsupported save location".to_string())?,
    };
    fs::write(&target, bytes).map_err(|error| format!("could not save file: {error}"))?;
    Ok(Some(target.to_string_lossy().into_owned()))
}

/// Loopback base URL of the bundled login sidecar, if it is running.
#[tauri::command]
fn login_server(state: State<'_, LoginServer>) -> Option<String> {
    state.1.lock().ok().and_then(|base| base.clone())
}

fn find_sidecar() -> Option<PathBuf> {
    let triple = env!("TARGET_TRIPLE");
    let exe = std::env::current_exe().ok()?;
    let dir = exe.parent()?;
    // Tauri copies externalBin into Contents/MacOS and strips the target-triple suffix.
    let bundled = dir.join("tgconvertor-login-server");
    if bundled.is_file() {
        return Some(bundled);
    }
    let suffixed = dir.join(format!("tgconvertor-login-server-{triple}"));
    suffixed.is_file().then_some(suffixed)
}

fn start_login_server(app: &tauri::AppHandle) -> Option<(Child, String)> {
    let bin = find_sidecar()?;
    let data = app.path().app_data_dir().ok()?;
    let output_dir = data.join("sessions");
    let env_file = data.join(".env");
    let static_dir = app.path().resource_dir().ok()?.join("web-dist");
    if !static_dir.is_dir() {
        return None;
    }
    fs::create_dir_all(&output_dir).ok()?;

    let mut child = Command::new(&bin)
        .arg("--static-dir")
        .arg(&static_dir)
        .arg("--output-dir")
        .arg(&output_dir)
        .arg("--env-file")
        .arg(&env_file)
        .arg("--port")
        .arg("0")
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .ok()?;

    // The sidecar prints {"host": ..., "port": ...} to stderr once bound. Keep draining
    // stderr afterwards so a full pipe buffer can never block the server.
    let stderr = child.stderr.take()?;
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let reader = BufReader::new(stderr);
        for line in reader.lines() {
            let Ok(line) = line else { break };
            let _ = tx.send(line);
        }
    });
    let first = rx.recv_timeout(Duration::from_secs(30)).ok()?;
    let value: serde_json::Value = serde_json::from_str(&first).ok()?;
    let host = value.get("host")?.as_str()?.to_string();
    let port = value.get("port")?.as_u64()?;
    let base = format!("http://{host}:{port}");
    Some((child, base))
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![save_download, login_server])
        .setup(|app| {
            let handle = app.handle().clone();
            let (child, base) = match start_login_server(&handle) {
                Some((child, base)) => (Some(child), Some(base)),
                None => (None, None),
            };
            app.manage(LoginServer
                (Mutex::new(child), Mutex::new(base)));
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while building tauri application");
}
