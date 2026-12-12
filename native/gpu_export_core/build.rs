//! Embed Windows Explorer / Task Manager branding in the production worker.
//! No additional Cargo dependencies or lockfile changes are required.
use std::{env, fs, path::{Path, PathBuf}, process::Command};

const BIN: &str = "MusicMotionRenderEngine";

fn sdk_version(path: &Path) -> Vec<u32> {
    path.file_name().and_then(|s| s.to_str()).unwrap_or("")
        .split('.').filter_map(|s| s.parse().ok()).collect()
}

fn resource_compiler() -> PathBuf {
    let host = env::var("HOST").expect("Cargo HOST");
    let arch = if host.starts_with("aarch64") { "arm64" }
        else if host.starts_with("i686") { "x86" } else { "x64" };
    if let Some(path) = env::var_os("PATH") {
        for dir in env::split_paths(&path) {
            let candidate = dir.join("rc.exe");
            if candidate.is_file() { return candidate; }
        }
    }
    for key in ["WindowsSdkVerBinPath", "WindowsSdkBinPath"] {
        if let Some(path) = env::var_os(key) {
            let candidate = PathBuf::from(path).join(arch).join("rc.exe");
            if candidate.is_file() { return candidate; }
        }
    }
    for key in ["ProgramFiles(x86)", "ProgramFiles"] {
        if let Some(path) = env::var_os(key) {
            let bin = PathBuf::from(path).join("Windows Kits").join("10").join("bin");
            let mut versions: Vec<_> = fs::read_dir(&bin).into_iter().flatten()
                .filter_map(Result::ok).map(|e| e.path()).collect();
            versions.sort_by_key(|p| sdk_version(p));
            for version in versions.into_iter().rev() {
                let candidate = version.join(arch).join("rc.exe");
                if candidate.is_file() { return candidate; }
            }
            let candidate = bin.join(arch).join("rc.exe");
            if candidate.is_file() { return candidate; }
        }
    }
    panic!("Windows SDK resource compiler (rc.exe) not found. Install the Windows SDK with the MSVC C++ build tools.");
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=resources/render_engine.ico");
    for key in ["PATH", "WindowsSdkVerBinPath", "WindowsSdkBinPath", "ProgramFiles(x86)", "ProgramFiles"] {
        println!("cargo:rerun-if-env-changed={key}");
    }
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }
    assert_eq!(env::var("CARGO_CFG_TARGET_ENV").as_deref(), Ok("msvc"),
        "Music Motion Render Engine requires the Windows MSVC toolchain");
    let root = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").expect("Cargo manifest dir"));
    let out = PathBuf::from(env::var_os("OUT_DIR").expect("Cargo output dir"));
    let icon = root.join("resources").join("render_engine.ico");
    let rc = out.join("render_engine.rc");
    let res = out.join("render_engine.res");
    // RC string literals require escaped Windows path separators.
    let icon_path = icon.to_str().expect("Unicode icon path").replace('\\', "\\\\");
    let major = env::var("CARGO_PKG_VERSION_MAJOR").expect("Cargo major version");
    let minor = env::var("CARGO_PKG_VERSION_MINOR").expect("Cargo minor version");
    let patch = env::var("CARGO_PKG_VERSION_PATCH").expect("Cargo patch version");
    let version = format!("{major}.{minor}.{patch}.0");
    let resource = format!(r#"
LANGUAGE 0x09, 0x01
1 ICON "{icon_path}"
1 VERSIONINFO
 FILEVERSION {major},{minor},{patch},0
 PRODUCTVERSION {major},{minor},{patch},0
 FILEFLAGSMASK 0x3f
 FILEFLAGS 0
 FILEOS 0x40004
 FILETYPE 0x1
 FILESUBTYPE 0
BEGIN
 BLOCK "StringFileInfo"
 BEGIN
  BLOCK "040904B0"
  BEGIN
   VALUE "CompanyName", "Music Motion Studio\0"
   VALUE "FileDescription", "Music Motion Render Engine\0"
   VALUE "FileVersion", "{version}\0"
   VALUE "InternalName", "MusicMotionRenderEngine\0"
   VALUE "OriginalFilename", "MusicMotionRenderEngine.exe\0"
   VALUE "ProductName", "Music Motion Studio\0"
   VALUE "ProductVersion", "{version}\0"
   VALUE "Comments", "GPU Rendering & Video Export Engine\0"
  END
 END
 BLOCK "VarFileInfo"
 BEGIN
  VALUE "Translation", 0x0409, 1200
 END
END
"#);
    // The script is ASCII except for a possible checkout path. UTF-16LE with
    // a BOM allows rc.exe to read Unicode paths independently of the code page.
    let mut encoded = vec![0xff, 0xfe];
    for unit in resource.encode_utf16() {
        encoded.extend_from_slice(&unit.to_le_bytes());
    }
    fs::write(&rc, encoded).expect("write Windows resource script");
    let status = Command::new(resource_compiler())
        .current_dir(&root)
        .arg("/nologo").arg("/fo").arg(&res).arg(&rc)
        .status().expect("run Windows resource compiler");
    assert!(status.success(), "Windows resource compilation failed: {status}");
    // Do not brand the diagnostic probe binaries or library.
    println!("cargo:rustc-link-arg-bin={BIN}={}", res.display());
}
