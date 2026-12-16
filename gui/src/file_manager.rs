use std::path::Path;
use std::process::Command;

pub fn reveal(path: &Path) {
    let mut command = if cfg!(target_os = "macos") {
        let mut open = Command::new("open");
        open.arg("-R").arg(path);
        open
    } else if cfg!(target_os = "windows") {
        let mut explorer = Command::new("explorer");
        explorer.arg(format!("/select,{}", path.display()));
        explorer
    } else {
        let mut xdg_open = Command::new("xdg-open");
        xdg_open.arg(path.parent().unwrap_or(path));
        xdg_open
    };
    let _ = command.spawn();
}
