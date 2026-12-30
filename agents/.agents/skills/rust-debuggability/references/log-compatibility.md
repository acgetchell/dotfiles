# Check the process boundary for `tracing` and `log`

Inspect resolved features for the actual caller, including features unified
by other dependencies. Three mechanisms matter with `tracing` 0.1.45 and
`tracing-core` 0.1.37 when `log` is enabled and `log-always` is off.

- [`event_enabled!` checks the subscriber](https://docs.rs/tracing/latest/src/tracing/macros.rs.html#1198-1224).
  It can return false when the fallback logger would accept a TRACE event.
  For a single field, put the expression inside the event so the macro can
  [check the logger](https://docs.rs/tracing/latest/src/tracing/macros.rs.html#3243-3260)
  before evaluating it.
- [Cached callsite interest](https://docs.rs/tracing/latest/src/tracing/lib.rs.html#1014-1018)
  can cause field expressions to run even on a thread without a subscriber.
  For an expensive debug field, defer the lookup until formatting and cache
  the result for that event. Count lookups even when no records arrive.
- [Fallback uses a process-wide flag](https://docs.rs/tracing/latest/src/tracing/macros.rs.html#3281-3299).
  Even a [thread-scoped dispatcher sets it](https://docs.rs/tracing-core/latest/src/tracing_core/dispatcher.rs.html#841-852).
  [Dropping the guard](https://docs.rs/tracing-core/latest/src/tracing_core/dispatcher.rs.html#889-900)
  restores the thread's dispatcher but leaves the flag set. Other threads
  can lose fallback records during the scope and for the rest of the process.

Keep the existing logger when callers rely on fallback. For a tracing
application, configure a subscriber at startup that preserves the normal
destinations and filter additional detail by operation. Run a separate
diagnostic harness in a subprocess if it needs a different subscriber.
Check for duplicate events before considering [bridges or `log-always`](https://docs.rs/tracing/latest/tracing/#emitting-log-records).

## Exercise fallback in a fresh process

Put the two [facet example](delaunay.md#replace-a-boolean-with-a-target)
blocks and the Rust block below in `tests/fallback.rs`. Use `log` 0.4,
the features above and the example's subscriber features. Give the probe
its own entry point in `Cargo.toml` so the parent can select the child
by argument. An inherited environment variable cannot select that path.

```toml
[[test]]
name = "fallback"
harness = false
```

Run `cargo test --test fallback` with TRACE compiled in. Repeat with
`FACET_PROBE_CHILD=1` and `RUST_LOG=off` inherited. Both runs must print
`parent fallback preserved`. Only the children install subscribers.

The logger checks the rendered fallback arguments for these dependency
versions. A direct `log` record on every call distinguishes lost fallback
from a disabled logger. The layer checks the named fields and how they
reach a consumer. A numeric `facet` and a debug string can print identically.
Require `record_u64` for the key and `record_str` for the reason. Reserve
debug formatting for the arrays and optional sample. DEBUG must leave the
lookup untouched. TRACE must report both available and missing coordinates,
with one lookup per event.

```rust
use std::collections::BTreeMap;
use std::process::Command;
use std::sync::{Arc, Mutex};

use tracing::field::{Field, Visit};
use tracing::{Event, Level, Subscriber};
use tracing_subscriber::{Layer, layer::Context};

type Sample = Option<[[f64; 3]; 3]>;
const POINTS: Sample = Some([[1., 2., 3.], [4., 5., 6.], [7., 8., 9.]]);

type Record = (log::Level, String);
static RECORDS: Mutex<Vec<Record>> = Mutex::new(Vec::new());

struct Logger;

impl log::Log for Logger {
    fn enabled(&self, meta: &log::Metadata<'_>) -> bool {
        meta.target() == FACETS
    }

    fn log(&self, record: &log::Record<'_>) {
        if self.enabled(record.metadata()) {
            let text = record.args().to_string();
            assert_eq!(record.args().to_string(), text); // Format twice, sample once.
            RECORDS.lock().unwrap().push((record.level(), text));
        }
    }

    fn flush(&self) {}
}

fn probe(sample: Sample) -> (Vec<Record>, usize) {
    let error = RepairError::MissingNeighbor {
        facet: 7,
        vertex_keys: [1, 2, 3],
    };
    let mut samples = 0;
    observe_failure(&error, |keys| {
        assert_eq!(*keys, [1, 2, 3]);
        samples += 1;
        sample
    });
    let records = std::mem::take(&mut *RECORDS.lock().unwrap());
    log::info!(target: FACETS, "direct logger control");
    let direct = std::mem::take(&mut *RECORDS.lock().unwrap());
    assert_eq!(direct, [(log::Level::Info, "direct logger control".into())]);
    (records, samples)
}

fn observer() -> (Vec<Record>, usize) {
    std::thread::spawn(|| probe(POINTS)).join().unwrap()
}

#[derive(Debug, PartialEq)]
enum Value {
    Unsigned(u64),
    Text(String),
    Debug(String),
}

type Fields = BTreeMap<&'static str, Value>;

#[derive(Default)]
struct Visitor(Fields);

impl Visit for Visitor {
    fn record_u64(&mut self, field: &Field, value: u64) {
        self.0.insert(field.name(), Value::Unsigned(value));
    }

    fn record_str(&mut self, field: &Field, value: &str) {
        self.0.insert(field.name(), Value::Text(value.into()));
    }

    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        self.0
            .insert(field.name(), Value::Debug(format!("{value:?}")));
    }
}

#[derive(Clone, Default)]
struct Capture(Arc<Mutex<Vec<(Level, Fields)>>>);

impl<S: Subscriber> Layer<S> for Capture {
    fn on_event(&self, event: &Event<'_>, _: Context<'_, S>) {
        let meta = event.metadata();
        assert_eq!(meta.target(), FACETS);
        let mut fields = Visitor::default();
        event.record(&mut fields);
        self.0.lock().unwrap().push((*meta.level(), fields.0));
    }
}

fn child(trace: bool) {
    let capture = Capture::default();
    investigate(capture.clone(), || {
        for sample in [POINTS, None] {
            assert_eq!(probe(sample), (vec![], usize::from(trace)));
            let decision = Fields::from([
                ("facet", Value::Unsigned(7)),
                ("vertex_keys", Value::Debug("[1, 2, 3]".into())),
                ("reason", Value::Text("missing_neighbor".into())),
            ]);
            let mut expected = vec![(Level::DEBUG, decision)];
            if trace {
                let detail = Fields::from([
                    ("facet", Value::Unsigned(7)),
                    ("coordinates", Value::Debug(format!("{sample:?}"))),
                ]);
                expected.push((Level::TRACE, detail));
            }
            let actual = std::mem::take(&mut *capture.0.lock().unwrap());
            assert_eq!(actual, expected);
        }
        assert_eq!(observer(), (vec![], 0)); // During the scope.
    });
    assert_eq!(observer(), (vec![], 0)); // After the scope.
    println!("observed fallback loss");
}

fn main() {
    assert_eq!(FACETS, "delaunay::repair::facets");
    log::set_logger(&Logger).unwrap();
    let decision = (
        log::Level::Debug,
        r#"facet=7 vertex_keys=[1, 2, 3] reason="missing_neighbor""#.into(),
    );
    log::set_max_level(log::LevelFilter::Debug);
    assert_eq!(probe(POINTS), (vec![decision.clone()], 0));
    log::set_max_level(log::LevelFilter::Trace);
    let detail = (log::Level::Trace, format!("facet=7 coordinates={POINTS:?}"));
    let baseline = (vec![decision, detail], 1);
    assert_eq!(observer(), baseline);

    match std::env::args().nth(1).as_deref() {
        Some("--child-debug") => return child(false),
        Some("--child-trace") => return child(true),
        _ => {}
    }

    for level in ["debug", "trace"] {
        let output = Command::new(std::env::current_exe().unwrap())
            .arg(format!("--child-{level}"))
            .env("RUST_LOG", format!("off,{FACETS}={level}"))
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        assert_eq!(output.stdout, b"observed fallback loss\n");
        assert_eq!(observer(), baseline);
    }
    println!("parent fallback preserved");
}
```

The child deliberately demonstrates the hazard. The parent's unchanged
records and sample count verify process isolation. For a production fix,
require the unrelated caller's original records and counts before, during
and after the operation. Keep that assertion even if a dependency upgrade
changes the negative control.
