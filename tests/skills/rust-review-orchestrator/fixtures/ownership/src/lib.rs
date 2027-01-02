//! Collect [`Step`] values from a [`Chain`].
//! `chain.rs` owns both types, `chain/step_serde.rs` handles optional encoding
//! and `energy.rs` computes energy reports.
#![deny(rustdoc::broken_intra_doc_links)]

mod chain;
mod energy;

pub use chain::{Chain, Step};
