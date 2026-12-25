//! Pure template catalog, metadata, validation, and single-pass rendering.
//! Application of templates to domain objects lives in `prompt`, `service`, and `delivery`.
pub mod catalog;
pub mod engine;

pub use catalog::{Catalog, MESSAGE_SPLIT, TemplateGroup, TemplateSpec, VarSpec, renamed_key_hint};
pub use engine::{FieldValue, OMIT_EMPTY_JSON, OutboundPart, Templates, expand_known_tokens};
