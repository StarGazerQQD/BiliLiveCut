fn main() {
    pyo3_build_config::add_extension_module_link_args();
    if std::env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc") {
        // 用内容摘要取代 PE 链接时间，使同一快照的独立编译结果可复现。
        println!("cargo:rustc-cdylib-link-arg=/Brepro");
    }
}
