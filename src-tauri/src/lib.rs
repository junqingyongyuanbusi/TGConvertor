use std::fs;
use tauri::ipc::{InvokeBody, Request};
use tauri_plugin_dialog::{DialogExt, FilePath};
use tauri::Manager;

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
    let (tx, rx) = std::sync::mpsc::channel();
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

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![save_download])
        .run(tauri::generate_context!())
        .expect("error while building tauri application");
}
