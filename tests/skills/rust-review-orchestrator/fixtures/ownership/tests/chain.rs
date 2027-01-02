#[path = "chain/support.rs"]
mod support;

use chain_fixture::{Chain, Step};

#[test]
fn complete_blocks() {
    let samples = [9, -2, 7, 6, 5, 3, 1, 0, 4, -8, 2];
    for len in 0..=samples.len() {
        let input = &samples[..len];
        let chain = Chain(input.to_vec());
        let expected: Vec<Step> = support::expected_steps(input);
        let energy: Vec<_> = expected
            .iter()
            .map(|step| {
                let value = i32::from(step.value);
                (step.index, value * value)
            })
            .collect();
        assert_eq!(chain.steps(), expected, "length {len}");
        assert_eq!(chain.energy(), energy, "length {len}");
    }
}

#[cfg(feature = "serde")]
#[test]
fn signed_encoding() {
    let step = Step {
        index: 1,
        value: -2,
    };
    assert_eq!(step.encoded_value(), [254, 255]);
}
