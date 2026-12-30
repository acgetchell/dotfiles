# Test the operation and its diagnostics

These integration tests use `tracing` 0.1, `tracing-subscriber` 0.3
with its registry, and `thiserror` 2 for the example error. Use a build that
retains TRACE. Adapt the operation and record the actual field types in your
crate. A test-only [layer](https://docs.rs/tracing-subscriber/latest/tracing_subscriber/layer/trait.Layer.html)
captures events without parsing timestamps, ANSI output or error prose.
The visitor below collects unsigned numbers only. To test redaction, also
check the event's field names and capture string and debug values using
synthetic sensitive inputs.

## Give each run a fresh subscriber

```rust
use std::collections::BTreeMap;
use std::error::Error;
use std::num::TryFromIntError;
use std::sync::{Arc, Mutex};

use tracing::field::{Field, Visit};
use tracing::{Event, Level, Subscriber, debug, event_enabled, trace};
use tracing_subscriber::Layer;
use tracing_subscriber::filter::{LevelFilter, Targets};
use tracing_subscriber::layer::{Context, SubscriberExt};

const TARGET: &str = "example::update";

#[derive(Default)]
struct Numbers(BTreeMap<&'static str, u64>);

impl Visit for Numbers {
    fn record_u64(&mut self, field: &Field, value: u64) {
        self.0.insert(field.name(), value);
    }

    fn record_debug(&mut self, _: &Field, _: &dyn std::fmt::Debug) {}
}

type Record = (&'static str, Level, BTreeMap<&'static str, u64>);

#[derive(Clone, Default)]
struct Capture(Arc<Mutex<Vec<Record>>>);

impl<S: Subscriber> Layer<S> for Capture {
    fn on_event(&self, event: &Event<'_>, _: Context<'_, S>) {
        let meta = event.metadata();
        let mut fields = Numbers::default();
        event.record(&mut fields);
        let record = (meta.target(), *meta.level(), fields.0);
        self.0.lock().unwrap().push(record);
    }
}

fn capture<T>(level: LevelFilter, run: impl FnOnce() -> T) -> (T, Vec<Record>) {
    let sink = Capture::default();
    let subscriber = tracing_subscriber::registry()
        .with(Targets::new().with_target(TARGET, level))
        .with(sink.clone());
    let result = tracing::subscriber::with_default(subscriber, run);
    let records = std::mem::take(&mut *sink.0.lock().unwrap());
    (result, records)
}
```

## Compare against independent expectations

Keep these blocks together in one test module. The input callback counts
real reads. A separate callback stands in for expensive sampling. The
rejected update preserves the old value, offending total and source.

This example uses a subscriber-only pipeline to demonstrate a matching
guard for preparation outside the macro. For a single field that must also
reach `log` consumers, put the expression directly in the event as in the
[facet example](delaunay.md#replace-a-boolean-with-a-target).

```rust
#[derive(Debug, thiserror::Error)]
#[error("total {total} exceeds byte capacity")]
struct Overflow {
    total: u16,
    source: TryFromIntError,
}

fn update(
    value: &mut u8,
    mut read_delta: impl FnMut() -> u8,
    sample: impl FnOnce() -> u64,
) -> Result<u8, Overflow> {
    let total = u16::from(*value) + u16::from(read_delta());
    debug!(target: TARGET, total);
    if event_enabled!(target: TARGET, Level::TRACE, sample) {
        let sample = sample();
        trace!(target: TARGET, sample);
    }
    *value = u8::try_from(total).map_err(|source| Overflow { total, source })?;
    Ok(*value)
}

#[test]
fn verbosity_preserves_the_update() {
    for delta in [1, 2] {
        for level in [LevelFilter::OFF, LevelFilter::DEBUG, LevelFilter::TRACE] {
            let (mut value, mut reads, mut samples) = (254, 0, 0);
            let read = || {
                reads += 1;
                delta
            };
            let sample = || {
                samples += 1;
                42
            };
            let (result, records) = capture(level, || update(&mut value, read, sample));

            assert_eq!(reads, 1);
            if delta == 1 {
                assert_eq!((result.unwrap(), value), (255, 255));
            } else {
                let error = result.unwrap_err();
                assert_eq!((error.total, value), (256, 254));
                assert!(error.source().unwrap().is::<TryFromIntError>());
            }

            let mut expected = Vec::new();
            if level >= LevelFilter::DEBUG {
                let total = if delta == 1 { 255 } else { 256 };
                expected.push((TARGET, Level::DEBUG, BTreeMap::from([("total", total)])));
            }
            if level == LevelFilter::TRACE {
                expected.push((TARGET, Level::TRACE, BTreeMap::from([("sample", 42)])));
            }
            assert_eq!(records, expected);
            assert_eq!(samples, usize::from(level == LevelFilter::TRACE));
        }
    }
}
```

For real failures, match the variant, witness and relevant causes, including
downcast data. An OFF subscriber still installs a dispatcher. Run the
[fresh-process fallback test](log-compatibility.md) separately when needed.
Check a different target at TRACE and instrument any expensive preparation
**before** the event macro. Counting emitted events alone misses eager work.

## Check restoration and overlapping callers

```rust
fn mark(id: u64) {
    debug!(target: TARGET, id);
}

fn ids(events: &[Record]) -> Vec<u64> {
    events.iter().map(|(_, _, fields)| fields["id"]).collect()
}

#[test]
fn nested_and_unwinding_scopes_restore_the_parent() {
    let (_, outer) = capture(LevelFilter::DEBUG, || {
        mark(1);
        let (_, inner) = capture(LevelFilter::DEBUG, || mark(2));
        assert_eq!(ids(&inner), [2]);
        mark(3);
        let panic = std::panic::catch_unwind(|| {
            capture(LevelFilter::OFF, || {
                mark(4);
                panic!("exercise scope exit");
            })
        });
        let payload = panic.unwrap_err();
        assert_eq!(payload.downcast_ref::<&str>(), Some(&"exercise scope exit"));
        mark(5);
    });
    assert_eq!(ids(&outer), [1, 3, 5]);
}

#[test]
fn overlapping_callers_see_only_their_own_events() {
    use std::sync::mpsc::{Receiver, Sender, channel};
    use std::time::Duration;

    let run = |level, id: u8, send: Sender<()>, receive: Receiver<()>| {
        let rendezvous = || {
            send.send(()).unwrap();
            receive.recv_timeout(Duration::from_secs(5)).unwrap();
        };
        let (mut value, mut reads, mut samples) = (0, 0, 0);
        let read = || {
            reads += 1;
            id
        };
        let sample = || {
            samples += 1;
            u64::from(id)
        };
        let (result, events) = capture(level, || {
            rendezvous();
            let outcome = update(&mut value, read, sample);
            rendezvous();
            outcome
        });
        assert_eq!((result.unwrap(), value, reads), (id, id, 1));
        (samples, events)
    };

    let pair = |left, right| {
        let (a_tx, a_rx) = channel();
        let (b_tx, b_rx) = channel();
        std::thread::scope(|scope| {
            let a = scope.spawn(move || run(left, 10, a_tx, b_rx));
            let b = scope.spawn(move || run(right, 20, b_tx, a_rx));
            (a.join().unwrap(), b.join().unwrap())
        })
    };

    let debug = |id| (TARGET, Level::DEBUG, BTreeMap::from([("total", id)]));
    let trace = |id| (TARGET, Level::TRACE, BTreeMap::from([("sample", id)]));
    let (a, b) = pair(LevelFilter::DEBUG, LevelFilter::DEBUG);
    assert_eq!(a, (0, vec![debug(10)]));
    assert_eq!(b, (0, vec![debug(20)]));
    let (quiet, verbose) = pair(LevelFilter::OFF, LevelFilter::TRACE);
    assert_eq!(quiet, (0, vec![]));
    assert_eq!(verbose, (1, vec![debug(20), trace(20)]));
    let (verbose, quiet) = pair(LevelFilter::TRACE, LevelFilter::OFF);
    assert_eq!(verbose, (1, vec![debug(10), trace(10)]));
    assert_eq!(quiet, (0, vec![]));
}
```

Both subscribers are active before either update starts and remain active
until both updates finish. Each worker owns its sender. A panic drops it
and disconnects the peer, and each receive also has a deadline.

Exercise the project's own scope guards and budgets in place of the markers.
Assert restoration after an early error and, for unwinding builds, catch
the intentional panic **outside** the inner scope. Give each caller a
distinct ID and one eligible sample. Verify both allocations, counts and
reset on the next operation. Join workers before draining the sink.

[`with_default`](https://docs.rs/tracing/latest/tracing/subscriber/fn.with_default.html)
covers the current thread during the closure. For participating worker threads,
propagate the [dispatcher](https://docs.rs/tracing/latest/tracing/dispatcher/)
explicitly.

## Check who drops a cancelled future

Creating a future under `with_default` misses later polls.
[`WithSubscriber` sets the dispatcher during polling](https://docs.rs/tracing/0.1.45/src/tracing/instrument.rs.html#388-398).
If the executor drops a pending future between polls, a destructor can
emit through the executor's ambient subscriber. [Entering the span on drop](https://docs.rs/tracing/0.1.45/src/tracing/instrument.rs.html#274-287)
alone does not select the dispatcher. Create the span under its intended
dispatcher and avoid holding a thread guard or entered span across `.await`.

If you own the future, use `dispatcher::with_default(&dispatch, || drop(task))`
for cancellation. Dropping a borrowed pin or a join handle need not destroy
the future. When the executor owns it, give the executor a wrapper that
also scopes destruction. This test uses a pinned box so the wrapper can
take ownership of the allocation without moving the pinned future.

```rust
use std::future::{Future, pending};
use std::pin::Pin;
use std::task::{Context as TaskContext, Poll, Waker};

use tracing::instrument::{WithDispatch, WithSubscriber};
use tracing::{Dispatch, Instrument, dispatcher};

struct ScopedTask<F>(Option<Pin<Box<WithDispatch<F>>>>);

impl<F: Future> Future for ScopedTask<F> {
    type Output = F::Output;

    fn poll(self: Pin<&mut Self>, cx: &mut TaskContext<'_>) -> Poll<Self::Output> {
        let task = self.get_mut().0.as_mut().expect("task present until drop");
        task.as_mut().poll(cx)
    }
}

impl<F> Drop for ScopedTask<F> {
    fn drop(&mut self) {
        if let Some(task) = self.0.take() {
            let dispatch = task.dispatcher().clone();
            dispatcher::with_default(&dispatch, || drop(task));
        }
    }
}

#[test]
fn cancellation_keeps_cleanup_with_the_task() {
    struct Cleanup;

    impl Drop for Cleanup {
        fn drop(&mut self) {
            mark(2);
        }
    }

    let sink = Capture::default();
    let (_, ambient) = capture(LevelFilter::DEBUG, || {
        let dispatch = Dispatch::new(tracing_subscriber::registry().with(sink.clone()));
        let span = dispatcher::with_default(
            &dispatch,
            || tracing::debug_span!(target: TARGET, "operation"),
        );
        let work = async {
            let _cleanup = Cleanup;
            mark(1);
            pending::<()>().await;
        };
        let task = work.instrument(span).with_subscriber(dispatch);
        let mut task = ScopedTask(Some(Box::pin(task)));
        let mut cx = TaskContext::from_waker(Waker::noop());
        assert!(Pin::new(&mut task).poll(&mut cx).is_pending());
        drop(task);
        mark(3);
    });
    assert_eq!(ids(&sink.0.lock().unwrap()), [1, 2]);
    assert_eq!(ids(&ambient), [3]);
}
```

Remove the wrapper's `Drop` implementation as a negative control. The task
then sees only marker 1 and the ambient subscriber receives markers 2 and 3.
In the project's executor, interleave two tasks, cancel one and wait for
cleanup. Check the cancelled task, survivor and next task separately.

## Isolate legacy switches

Launch a fresh helper process per unset, enabled, disabled and malformed
value supported by the old parser. Build a new [`Command`](https://doc.rust-lang.org/std/process/struct.Command.html#method.env_remove)
for each case. Use `.env_remove(key)` for absence and `.env(key, value)`
for presence. Control inherited filters and related flags on the child
only. Never call `set_var` or `remove_var` in the test runner.

Have the child execute the exact fixture and return a machine-readable
summary of outcome, source, state and counts separately from diagnostics.
Check exit status, a case marker and the full summary so a skipped probe
cannot pass. Fresh processes reset cached reads. Repeat operations inside a
child to expose exhausted one-shots and stale per-call counters.
