//! Read [`Row`] values and count accepted records.
//! `records/row.rs` parses records, `records/row/preview.rs` presents them
//! and `summary.rs` reports the count.
#![deny(rustdoc::broken_intra_doc_links)]

mod records {
    mod row;
    pub use row::{Row, read};
}
mod summary;

pub use records::{Row, read};
pub use summary::count;
