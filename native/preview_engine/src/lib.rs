//! Live-preview presentation engine.
//!
//! Qt still rasterizes Canvas sources on the GUI thread, so preview and export
//! keep one drawing implementation. Everything after that (texture upload,
//! composition, scaling and waiting for vertical sync) runs on one Rust thread
//! that never takes the Python GIL.

use pyo3::prelude::*;

#[cfg(windows)]
mod gpu;
#[cfg(windows)]
mod python;
#[cfg(windows)]
mod state;

#[pymodule]
fn music_motion_preview_engine(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("__version__", env!("CARGO_PKG_VERSION"))?;
    #[cfg(windows)]
    module.add_class::<python::PreviewEngine>()?;
    Ok(())
}
