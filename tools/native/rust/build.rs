use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;

fn compile_libsais_msvc(src: &Path, include_dir: &Path, out_dir: &Path) {
    let obj = out_dir.join("libsais.obj");
    let lib = out_dir.join("blc_libsais.lib");

    println!("cargo:rerun-if-env-changed=VSCMD_ARG_TGT_ARCH");
    let target_arch = env::var("CARGO_CFG_TARGET_ARCH").expect("CARGO_CFG_TARGET_ARCH");
    let (arch, vcvars_name) = match target_arch.as_str() {
        "x86_64" => ("x64", "vcvars64.bat"),
        "aarch64" => ("arm64", "vcvarsamd64_arm64.bat"),
        "x86" => ("x86", "vcvars32.bat"),
        other => panic!("unsupported MSVC target: {other}"),
    };
    // 仅在开发者环境与 Cargo 目标一致且两种工具均可用时直接编译。
    let matches_target =
        env::var("VSCMD_ARG_TGT_ARCH").is_ok_and(|value| value.eq_ignore_ascii_case(arch));
    if matches_target
        && ["cl.exe", "lib.exe"].iter().all(|exe| {
            Command::new(exe)
                .arg("/?")
                .output()
                .is_ok_and(|o| o.status.success())
        })
    {
        let status = Command::new("cl.exe")
            .args(["/nologo", "/c", "/O2", "/MD", "/utf-8"])
            .arg(format!("/I{}", include_dir.display()))
            .arg(src)
            .arg(format!("/Fo{}", obj.display()))
            .status()
            .expect("failed to invoke cl.exe for libsais.c");
        assert!(status.success(), "cl.exe failed compiling libsais.c");

        let ar_status = Command::new("lib.exe")
            .args(["/nologo", "/Brepro"])
            .arg(format!("/OUT:{}", lib.display()))
            .arg(&obj)
            .status()
            .expect("failed to invoke lib.exe for blc_libsais.lib");
        assert!(
            ar_status.success(),
            "lib.exe failed archiving blc_libsais.lib"
        );
        return;
    }

    let program_files_x86 =
        env::var("ProgramFiles(x86)").unwrap_or_else(|_| r"C:\Program Files (x86)".to_owned());
    let vswhere = PathBuf::from(program_files_x86)
        .join("Microsoft Visual Studio")
        .join("Installer")
        .join("vswhere.exe");
    let output = Command::new(&vswhere)
        .args([
            "-utf8",
            "-latest",
            "-products",
            "*",
            "-requires",
            if arch == "arm64" {
                "Microsoft.VisualStudio.Component.VC.Tools.ARM64"
            } else {
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64"
            },
            "-property",
            "installationPath",
        ])
        .output()
        .unwrap_or_else(|err| panic!("failed to run vswhere.exe ({}): {err}", vswhere.display()));
    assert!(
        output.status.success(),
        "vswhere.exe returned non-zero status"
    );
    let install_root = String::from_utf8(output.stdout)
        .expect("vswhere output was not valid UTF-8")
        .lines()
        .next()
        .unwrap_or("")
        .trim()
        .to_owned();
    assert!(
        !install_root.is_empty(),
        "Visual Studio C++ Build Tools installation not found"
    );

    let build = PathBuf::from(&install_root)
        .join("VC")
        .join("Auxiliary")
        .join("Build");
    let native_arm = build.join("vcvarsarm64.bat");
    let vcvars = if cfg!(target_arch = "aarch64") && arch == "arm64" && native_arm.is_file() {
        native_arm
    } else {
        build.join(vcvars_name)
    };
    assert!(
        vcvars.is_file(),
        "MSVC environment script missing: {}",
        vcvars.display()
    );

    let batch = out_dir.join("compile_libsais.cmd");
    // 批处理只保留 ASCII，路径通过 Windows 宽字符环境传递，避免活动代码页损坏文件名。
    let script = concat!(
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\n",
        "call \"%BLC_VCVARS%\" >nul || exit /b 1\r\n",
        "cl.exe /nologo /c /O2 /MD /utf-8 /I\"%BLC_INC%\" \"%BLC_SRC%\" /Fo\"%BLC_OBJ%\" || exit /b 1\r\n",
        "lib.exe /nologo /Brepro /OUT:\"%BLC_LIB%\" \"%BLC_OBJ%\" || exit /b 1\r\n",
    );
    std::fs::write(&batch, script).expect("failed to write compile_libsais.cmd");

    // cmd 在 UNC 工作目录可能退回系统目录。用带引号的绝对路径直接执行，
    // 避免 CALL 再次展开构建目录中形如 %NAME% 的字面量。
    let mut batch_command = std::ffi::OsString::from("\"");
    batch_command.push(std::path::absolute(&batch).expect("missing MSVC build directory"));
    batch_command.push("\"");
    let status = Command::new("cmd.exe")
        .current_dir(&build)
        .env("BLC_BATCH", batch_command)
        .env("BLC_VCVARS", vcvars)
        .env("BLC_INC", include_dir)
        .env("BLC_SRC", src)
        .env("BLC_OBJ", obj)
        .env("BLC_LIB", lib)
        .args(["/d", "/v:off", "/c", "%BLC_BATCH%"])
        .status()
        .expect("failed to run cmd.exe for MSVC libsais build");
    assert!(status.success(), "MSVC compilation of libsais.c failed");
}

fn compile_libsais_unix(src: &Path, include_dir: &Path, out_dir: &Path, repo_root: &Path) {
    let obj = out_dir.join("libsais.o");
    let lib = out_dir.join("libblc_libsais.a");
    let cc = env::var("CC")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "cc".to_owned());
    let ar = env::var("AR")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "ar".to_owned());

    let status = Command::new(&cc)
        .args(["-O3", "-fPIC", "-std=c11"])
        .arg(format!(
            "-ffile-prefix-map={}={}",
            repo_root.display(),
            "/blc-source"
        ))
        .arg("-I")
        .arg(include_dir)
        .arg("-c")
        .arg(src)
        .arg("-o")
        .arg(&obj)
        .status()
        .unwrap_or_else(|err| panic!("failed to invoke C compiler '{cc}': {err}"));
    assert!(
        status.success(),
        "C compiler '{cc}' failed compiling libsais.c"
    );

    let _ = std::fs::remove_file(&lib);
    let ar_status = Command::new(&ar)
        .args(["crs"])
        .arg(&lib)
        .arg(&obj)
        .status()
        .unwrap_or_else(|err| panic!("failed to invoke archiver '{ar}': {err}"));
    assert!(
        ar_status.success(),
        "archiver '{ar}' failed creating libblc_libsais.a"
    );
}

fn main() {
    pyo3_build_config::add_extension_module_link_args();

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let repo_root = manifest_dir
        .parent()
        .and_then(Path::parent)
        .and_then(Path::parent)
        .unwrap_or(&manifest_dir);
    let vendor_dir = manifest_dir.join("../repeat/vendor/libsais");
    let libsais_src = vendor_dir.join("src/libsais.c");
    let libsais_inc = vendor_dir.join("include");
    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR"));

    println!("cargo:rerun-if-changed={}", libsais_src.display());
    println!(
        "cargo:rerun-if-changed={}",
        libsais_inc.join("libsais.h").display()
    );

    if env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc") {
        // 用内容摘要取代 PE 链接时间，使同一快照的独立编译结果可复现。
        println!("cargo:rustc-cdylib-link-arg=/Brepro");
        compile_libsais_msvc(&libsais_src, &libsais_inc, &out_dir);
    } else {
        compile_libsais_unix(&libsais_src, &libsais_inc, &out_dir, repo_root);
    }

    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=blc_libsais");
}
