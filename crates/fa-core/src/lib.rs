//! Core types shared by the collector and the backtester.
//!
//! Deliberately small: instruments + cost model + parsers for the two free TAIFEX data
//! sources (tick archives, MIS book snapshots). Market-agnostic pieces (CostModel, Trade)
//! carry a `Product` so CME/US products can be added without touching the engine.

pub mod cost;
pub mod instrument;
pub mod md;
pub mod mis;
pub mod taifex;

pub use cost::{CostModel, CostScenario};
pub use instrument::Product;
pub use taifex::Trade;
