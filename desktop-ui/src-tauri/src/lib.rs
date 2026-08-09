use std::fs::{self, OpenOptions};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::str::FromStr;
use std::sync::Mutex;
use std::time::Duration;
use tauri::{Manager, RunEvent};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

const DEFAULT_APP_SERVER_PORT: u16 = 18766;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

struct AppServerState(Mutex<Option<Child>>);

fn app_server_port() -> u16 {
    std::env::var("AGENT_WORKFLOW_APP_SERVER_PORT")
        .ok()
        .and_then(|value| value.parse::<u16>().ok())
        .unwrap_or(DEFAULT_APP_SERVER_PORT)
}

fn server_is_ready(port: u16) -> bool {
    let address = SocketAddr::from_str(&format!("127.0.0.1:{port}"))
        .expect("valid desktop App Server address");
    TcpStream::connect_timeout(&address, Duration::from_millis(150)).is_ok()
}

fn sidecar_candidates(app: &tauri::App) -> Vec<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(path) = std::env::var("AGENT_WORKFLOW_APP_SERVER") {
        candidates.push(PathBuf::from(path));
    }
    if let Ok(resources) = app.path().resource_dir() {
        candidates.push(
            resources
                .join("binaries")
                .join("agent-workflow-app-server")
                .join("agent-workflow-app-server.exe"),
        );
        candidates.push(
            resources
                .join("binaries")
                .join("agent-workflow-app-server.exe"),
        );
        candidates.push(resources.join("agent-workflow-app-server.exe"));
    }
    candidates.push(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("binaries")
            .join("agent-workflow-app-server")
            .join("agent-workflow-app-server.exe"),
    );
    candidates.push(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("binaries")
            .join("agent-workflow-app-server.exe"),
    );
    candidates.push(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("..")
            .join("..")
            .join(".venv")
            .join("Scripts")
            .join("agent-workflow.exe"),
    );
    candidates
}

fn start_app_server(app: &tauri::App) -> Result<Option<Child>, String> {
    let port = app_server_port();
    if server_is_ready(port) {
        return Ok(None);
    }
    let executable = sidecar_candidates(app)
        .into_iter()
        .find(|path| path.is_file())
        .ok_or_else(|| "Agent Workflow App Server sidecar is missing".to_string())?;
    let run_root = std::env::var_os("AGENT_WORKFLOW_RUN_ROOT")
        .map(PathBuf::from)
        .unwrap_or(
            app.path()
                .app_local_data_dir()
                .map_err(|error| error.to_string())?
                .join("run-root"),
        );
    let log_root = run_root.join("_desktop").join("logs");
    fs::create_dir_all(&log_root).map_err(|error| error.to_string())?;
    let stdout = OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_root.join("app-server.stdout.log"))
        .map_err(|error| error.to_string())?;
    let stderr = OpenOptions::new()
        .create(true)
        .append(true)
        .open(log_root.join("app-server.stderr.log"))
        .map_err(|error| error.to_string())?;
    let mut command = Command::new(executable);
    command
        .args([
            "desktop-app-server",
            "--run-root",
            run_root
                .to_str()
                .ok_or_else(|| "App Server run root is not valid UTF-8".to_string())?,
            "--host",
            "127.0.0.1",
            "--port",
            &port.to_string(),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::from(stderr));
    #[cfg(windows)]
    command.creation_flags(CREATE_NO_WINDOW);
    let mut child = command.spawn().map_err(|error| error.to_string())?;
    for _ in 0..80 {
        if server_is_ready(port) {
            return Ok(Some(child));
        }
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!("App Server exited during startup: {status}"));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let _ = child.kill();
    let _ = child.wait();
    Err("App Server did not become ready within 8 seconds".to_string())
}

fn stop_app_server(state: &AppServerState) {
    let Ok(mut guard) = state.0.lock() else {
        return;
    };
    let Some(mut child) = guard.take() else {
        return;
    };
    #[cfg(windows)]
    {
        let mut command = Command::new("taskkill");
        command
            .args(["/PID", &child.id().to_string(), "/T", "/F"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW);
        let _ = command.status();
    }
    if child.try_wait().ok().flatten().is_none() {
        let _ = child.kill();
    }
    let _ = child.wait();
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .setup(|app| {
            if std::env::var("AGENT_WORKFLOW_HEADLESS_SMOKE").as_deref() == Ok("1") {
                if let Some(window) = app.get_webview_window("main") {
                    window.hide()?;
                }
            }
            let child = start_app_server(app).map_err(std::io::Error::other)?;
            app.manage(AppServerState(Mutex::new(child)));
            if let Ok(milliseconds) =
                std::env::var("AGENT_WORKFLOW_HEADLESS_SMOKE_EXIT_AFTER_MS")
            {
                if let Ok(milliseconds) = milliseconds.parse::<u64>() {
                    let handle = app.handle().clone();
                    std::thread::spawn(move || {
                        std::thread::sleep(Duration::from_millis(milliseconds));
                        handle.exit(0);
                    });
                }
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Agent Workflow Desktop");
    app.run(|handle, event| {
        if matches!(event, RunEvent::Exit | RunEvent::ExitRequested { .. }) {
            stop_app_server(&handle.state::<AppServerState>());
        }
    });
}
