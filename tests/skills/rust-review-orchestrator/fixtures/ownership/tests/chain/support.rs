use chain_fixture::Step;

pub fn expected_steps(input: &[i16]) -> Vec<Step> {
    input
        .iter()
        .enumerate()
        .filter(|(i, _)| i % 4 == 1 && input.len() - i >= 3)
        .map(|(index, &value)| Step { index, value })
        .collect()
}
