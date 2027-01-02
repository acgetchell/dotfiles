//! Collect [`Step`] values from a [`Chain`].
//! `chain/model.rs` owns sampling, `chain/step.rs` defines each result,
//! `chain/step_serde.rs` handles optional encoding and `energy.rs` computes energy reports.
#![deny(rustdoc::broken_intra_doc_links)]

mod chain {
    mod model;
    mod step;
    #[cfg(feature = "serde")]
    mod step_serde;

    pub use model::Chain;
    pub use step::Step;
}
mod energy;

pub use chain::{Chain, Step};
