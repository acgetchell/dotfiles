#[cfg(feature = "serde")]
mod step_serde;

pub struct Chain(pub Vec<i16>);

#[derive(Debug, PartialEq)]
pub struct Step {
    pub index: usize,
    pub value: i16,
}

impl Chain {
    pub fn steps(&self) -> Vec<Step> {
        self.0
            .chunks_exact(4)
            .enumerate()
            .map(|(block, values)| Step {
                index: 4 * block + 1,
                value: values[1],
            })
            .collect()
    }
}
