// Tauri v2 shell plan. This file was not compiled here.
// The Python engine is intended as an external sidecar, not as an in-process order route.
fn main() {
    tauri::Builder::default()
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
