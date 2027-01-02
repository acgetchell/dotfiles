use warmup_fixture::{adaptive::{InvalidSteps, WarmupSteps}, prelude::*};

struct Fixed(bool);
impl Proposal for Fixed {
    type Metadata = ();
    fn transition(&mut self, state: &mut i64) -> Outcome {
        if self.0 { *state += 1; Outcome::Accepted } else { Outcome::Rejected }
    }
    fn metadata(&mut self, _: Outcome) {}
}

#[test]
fn transition_and_boundary_contracts() {
    assert!(matches!(WarmupSteps::new(0), Err(InvalidSteps(0))));
    assert!(matches!(WarmupSteps::new(1001), Err(InvalidSteps(1001))));
    for length in [1, 100, 1000] {
        let steps = WarmupSteps::new(length).unwrap();
        for accepted in [true, false] {
            for delayed in [true, false] {
                let mut chain = Chain::new(Fixed(accepted));
                let count = if delayed { chain.warmup_delayed(&steps) } else { chain.warmup_mut(&steps) };
                assert_eq!(count, if accepted { length } else { 0 });
                assert_eq!(chain.state, count as i64);
            }
        }
    }
}
